"""
script/service/probe/download_helper.py

统一下载器：按 host 限流 + 退避重试 + 404 记忆 + 可选镜像前缀。

背景：
- GitHub raw（raw.githubusercontent.com）对每客户端有并发连接上限，并发一高直接返回
  503 "Backend.max_conn reached"，属于**限流**而不是文件真的不可用。原来的裸 requests.get
  会把这类站点误判成 file_download_fail，白丢源，还把完整 traceback 刷进日志。
- 404 是上游文件真的没了，重试没有意义，还会每轮重复制造无效请求，这里记忆 7 天。

对外：
    configure(proxy_prefix, raw_host_limit)   全局配置（镜像前缀 / raw 并发上限）
    fetch_bytes(url, timeout, retries)        -> (content|None, status, msg)
    is_known_404(url) / mark_404(url)         404 记忆（落盘复用）
    stats_line()                              本轮统计，便于日志汇总
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import threading
import time
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urlparse

import requests

from script.utils.log_helper import log_info, log_warn

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "../../../"))
STATE_DIR = os.path.join(BASE_DIR, "output", "spider", "download_cache")
NOT_FOUND_FILE = os.path.join(STATE_DIR, "not_found.json")

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"

# 每个 host 的并发上限：raw 最紧（GitHub 每 IP 连接数限制），其余给宽松一点
DEFAULT_HOST_LIMIT = 4
HOST_LIMITS: Dict[str, int] = {
    "raw.githubusercontent.com": 2,
    "codeload.github.com": 2,
    "github.com": 3,
    "gitee.com": 3,
    "gitcode.com": 3,
    "gh-proxy.com": 2,
}

RETRY_STATUS = {408, 425, 429, 500, 502, 503, 504}
RETRY_BACKOFF = (1.0, 3.0)      # 第 1 次重试等 1s，第 2 次等 3s（外加随机抖动）
NOT_FOUND_TTL = 7 * 86400

_sem_lock = threading.Lock()
_sem_map: Dict[str, threading.Semaphore] = {}
_url_lock_map: Dict[str, threading.Lock] = {}

_404_lock = threading.Lock()
_404_map: Dict[str, float] = {}
_404_loaded = False

_proxy_prefix = ""
_stats_lock = threading.Lock()
_stats: Dict[str, int] = {"req": 0, "retry": 0, "fail": 0, "not_found": 0, "skip_404": 0}


# ---------------------------------------------------------------- 全局配置

def configure(proxy_prefix: str = "", raw_host_limit: int = 0) -> None:
    """配置镜像前缀（如 https://gh-proxy.com/）与 raw 的并发上限。

    proxy_prefix 只在首次失败（5xx / 连接异常）后用于重试，正常请求仍走原地址。
    """
    global _proxy_prefix
    with _sem_lock:
        _proxy_prefix = (proxy_prefix or "").strip()
        if raw_host_limit and raw_host_limit > 0:
            HOST_LIMITS["raw.githubusercontent.com"] = int(raw_host_limit)
    if _proxy_prefix:
        log_info(f"[download] 已启用镜像前缀：{_proxy_prefix}（仅在失败重试时使用）")


def stats_line() -> str:
    with _stats_lock:
        s = dict(_stats)
    return (f"请求={s['req']} 重试={s['retry']} 失败={s['fail']} "
            f"404={s['not_found']} 跳过已知404={s['skip_404']}")


def reset_stats() -> None:
    with _stats_lock:
        for k in _stats:
            _stats[k] = 0


def _bump(key: str) -> None:
    with _stats_lock:
        _stats[key] = _stats.get(key, 0) + 1


def _session():
    """线程本地复用 session（keep-alive）：一轮里同一 host 会被下载几十次，握手不该重复。"""
    try:
        from script.utils.http_client import get_thread_session
        return get_thread_session(pool_size=12)
    except Exception:  # noqa: BLE001
        return requests


# ---------------------------------------------------------------- 并发控制

def _semaphore(host: str) -> threading.Semaphore:
    with _sem_lock:
        sem = _sem_map.get(host)
        if sem is None:
            sem = threading.Semaphore(HOST_LIMITS.get(host, DEFAULT_HOST_LIMIT))
            _sem_map[host] = sem
        return sem


def _url_lock(url: str) -> threading.Lock:
    with _sem_lock:
        lk = _url_lock_map.get(url)
        if lk is None:
            lk = threading.Lock()
            _url_lock_map[url] = lk
        return lk


# ---------------------------------------------------------------- 404 记忆

def _load_404() -> None:
    global _404_loaded
    if _404_loaded:
        return
    _404_loaded = True
    try:
        if os.path.isfile(NOT_FOUND_FILE):
            with open(NOT_FOUND_FILE, "r", encoding="utf-8") as f:
                raw = json.load(f)
            now = time.time()
            for url, ts in (raw or {}).items():
                if isinstance(ts, (int, float)) and now - ts < NOT_FOUND_TTL:
                    _404_map[url] = float(ts)
    except Exception as e:  # noqa: BLE001
        log_warn(f"[download] 读取 404 缓存失败，忽略: {e}")


def _save_404() -> None:
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        tmp = NOT_FOUND_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_404_map, f, ensure_ascii=False, indent=1)
        os.replace(tmp, NOT_FOUND_FILE)
    except Exception as e:  # noqa: BLE001
        log_warn(f"[download] 写入 404 缓存失败，忽略: {e}")


def is_known_404(url: str) -> bool:
    with _404_lock:
        _load_404()
        ts = _404_map.get(url)
        if not ts:
            return False
        if time.time() - ts > NOT_FOUND_TTL:
            _404_map.pop(url, None)
            return False
        return True


def mark_404(url: str) -> None:
    with _404_lock:
        _load_404()
        if url in _404_map:
            return
        _404_map[url] = time.time()
        _save_404()
    _bump("not_found")


# ---------------------------------------------------------------- 下载

def _apply_proxy(url: str) -> str:
    if not _proxy_prefix:
        return url
    if url.startswith(_proxy_prefix):
        return url
    return _proxy_prefix + url


def fetch_bytes(
    url: str,
    timeout: float = 15.0,
    retries: int = 2,
    headers: Optional[Dict[str, str]] = None,
    skip_known_404: bool = True,
) -> Tuple[Optional[bytes], int, str]:
    """下载并返回 (内容 | None, HTTP 状态码, 说明)。

    - 同 URL 串行（避免同轮内多个站点重复拉同一脚本）
    - 同 host 限流（默认 raw=2，其余 4）
    - 5xx/429/超时 → 退避重试；配了镜像前缀时，重试改走镜像
    - 404 → 记入 404 记忆并直接返回，不再重试
    """
    if skip_known_404 and is_known_404(url):
        _bump("skip_404")
        return None, 404, "跳过：上轮已确认 404（缓存 7 天）"

    host = (urlparse(url).hostname or "").lower()
    hdr = {"User-Agent": UA}
    if headers:
        hdr.update(headers)

    last_status = 0
    last_msg = "unknown"
    with _url_lock(url):
        with _semaphore(host):
            for attempt in range(retries + 1):
                target = url if attempt == 0 else _apply_proxy(url)
                try:
                    _bump("req")
                    resp = _session().get(target, timeout=timeout, headers=hdr)
                    last_status = resp.status_code
                    if resp.status_code == 404:
                        mark_404(url)
                        return None, 404, f"404 文件不存在: {url}"
                    if 200 <= resp.status_code < 300:
                        data = resp.content
                        if not data:
                            last_msg = "下载内容为空"
                            break
                        return data, resp.status_code, f"ok({len(data)} B)"
                    if resp.status_code not in RETRY_STATUS:
                        return None, resp.status_code, f"HTTP {resp.status_code}: {resp.reason}"
                    last_msg = f"HTTP {resp.status_code}: {resp.reason}"
                except requests.exceptions.RequestException as e:
                    last_status = -1
                    last_msg = f"{type(e).__name__}: {e}"
                if attempt < retries:
                    _bump("retry")
                    delay = RETRY_BACKOFF[min(attempt, len(RETRY_BACKOFF) - 1)] + random.uniform(0, 0.4)
                    time.sleep(delay)

    _bump("fail")
    return None, last_status, last_msg


def url_fingerprint(url: str) -> str:
    """URL 指纹，用于生成稳定的 cache 文件名（同 URL 稳定，跨轮可复用）。"""
    return hashlib.sha1(url.encode("utf-8")).hexdigest()[:10]


def is_fresh(path: str, ttl_seconds: float) -> bool:
    """文件存在、非空、且修改时间在 TTL 内。"""
    try:
        return os.path.isfile(path) and os.path.getsize(path) > 0 \
            and (time.time() - os.path.getmtime(path)) < ttl_seconds
    except OSError:
        return False
