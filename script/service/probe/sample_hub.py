"""跨阶段样本共享 + 样本 URL 全局去重 + IO/CPU 并发分离。

背景：
- CMS/T4/Video/4K/Parse 各自抓播放页、各自 ffprobe，同一条媒体地址在多个站点/多个阶段
  被重复测量；同一条播放页被重复嗅探。站点越多、共用 CDN 越多，浪费越大。
- 全局只保留一份结论：同一 URL 的嗅探结果、只有速度结论、4K 元数据结论都记在本 Hub，
  同一进程内（video 与 4k 并行时也是同一进程）直接复用，准确率口径不变（同样的
  headers / 超时 / 判定函数），只是不再重复发请求、不再重复起 ffprobe。

并发分离：
- `measure_speed` / `media_meta` 走 CPU 槽位（ffprobe 子进程）；
- `sniff` / `fetch_json` 走 IO 槽位（HTTP 等待）。
  两个槽位互相独立，避免慢页面把 ffprobe 队列堵死，也避免 ffprobe 打满后 HTTP 拿不到并发。

开关：`[probe] sample_share`（默认 true）、`[probe] sample_share_ttl_minutes`（默认 720，
一次运行内有效，主要防止同一轮内重复；跨轮缓存仍由 probe_cache 负责）。
"""

from __future__ import annotations

import copy
import hashlib
import json
import threading
import time
from contextlib import contextmanager
from typing import Any, Dict, Optional

import requests

from script.utils.log_helper import log_info
from script.utils.url_safety import normalize_url
from script.service.probe import ffprobe_helper


def _key(*parts: str) -> str:
    raw = "\x1f".join(str(p or "") for p in parts)
    return hashlib.sha1(raw.encode("utf-8", "ignore")).hexdigest()


def _headers_key(headers: Optional[dict]) -> str:
    if not headers:
        return ""
    try:
        return json.dumps({str(k).lower(): str(v) for k, v in headers.items()},
                          ensure_ascii=False, sort_keys=True)
    except Exception:  # noqa: BLE001
        return ""


class _Slot:
    """简单的并发槽位：0 或未配置时不做限制。"""

    def __init__(self) -> None:
        self._sem: Optional[threading.BoundedSemaphore] = None
        self._limit = 0
        self._lock = threading.Lock()

    def configure(self, limit: int) -> None:
        with self._lock:
            self._limit = max(0, int(limit or 0))
            self._sem = threading.BoundedSemaphore(self._limit) if self._limit else None

    @contextmanager
    def slot(self):
        sem = self._sem
        if sem is None:
            yield
            return
        sem.acquire()
        try:
            yield
        finally:
            sem.release()


IO_SLOT = _Slot()
CPU_SLOT = _Slot()


class SampleHub:
    """一次运行内的样本共享中心（进程级单例）。"""

    def __init__(self, enabled: bool = True, ttl_minutes: float = 720.0) -> None:
        self.enabled = bool(enabled)
        self.ttl = max(60.0, float(ttl_minutes or 720.0) * 60.0)
        self._lock = threading.Lock()
        self._sniff: Dict[str, tuple] = {}
        self._speed: Dict[str, tuple] = {}
        self._meta: Dict[str, tuple] = {}
        self._json: Dict[str, tuple] = {}
        self.stats = {
            "sniff_hit": 0, "sniff_miss": 0,
            "speed_hit": 0, "speed_miss": 0,
            "meta_hit": 0, "meta_miss": 0,
            "json_hit": 0, "json_miss": 0,
        }

    # ---------------- 通用 ----------------
    def _get(self, store: dict, key: str):
        if not self.enabled:
            return None
        with self._lock:
            hit = store.get(key)
        if not hit:
            return None
        value, ts = hit
        if time.monotonic() - ts > self.ttl:
            with self._lock:
                if store.get(key) is hit:
                    store.pop(key, None)
            return None
        return value

    def _put(self, store: dict, key: str, value: Any) -> None:
        if not self.enabled:
            return
        with self._lock:
            if len(store) > 20000:      # 防御：极端源量下不无限涨
                store.clear()
            store[key] = (value, time.monotonic())

    def configure_concurrency(self, io_limit: int = 0, cpu_limit: int = 0) -> None:
        IO_SLOT.configure(io_limit)
        CPU_SLOT.configure(cpu_limit)

    # ---------------- 播放页嗅探 ----------------
    def sniff(self, page_url: str, timeout: float, referer: str = "",
              stats: Optional[dict] = None, browser_sniffer=None,
              browser_timeout: float = 10.0) -> str:
        """跨站点/跨阶段共享页面嗅探结果；同一播放页只抓一次。"""
        url = normalize_url(page_url)
        if not url:
            return ""
        key = _key("sniff", url, referer)
        hit = self._get(self._sniff, key)
        if hit is not None:
            self.stats["sniff_hit"] += 1
            got, cached_stats = hit
            if isinstance(stats, dict):
                stats["cache_hit"] = 1
                stats["pages"] = int(stats.get("pages") or 0) + int(cached_stats.get("pages") or 0)
            return got
        if not self.enabled:
            from script.service.probe.video_probe import sniff_media_url
            return sniff_media_url(url, timeout, referer=referer, stats=stats,
                                   browser_sniffer=browser_sniffer,
                                   browser_timeout=browser_timeout)
        self.stats["sniff_miss"] += 1
        local_stats: dict = {}
        from script.service.probe.video_probe import sniff_media_url
        with IO_SLOT.slot():
            got = sniff_media_url(url, timeout, referer=referer, stats=local_stats,
                                  browser_sniffer=browser_sniffer,
                                  browser_timeout=browser_timeout)
        if isinstance(stats, dict):
            stats.update(local_stats)
        # 只有拿到结果或明确"抓过但没命中"才缓存；异常空结果也缓存，避免同轮反复打同一页
        self._put(self._sniff, key, (got or "", dict(local_stats)))
        return got

    # ---------------- 视频测速 ----------------
    def measure_speed(self, url: str, headers: Optional[dict] = None,
                      timeout_total: float = 20.0, window_seconds: float = 8.0,
                      min_samples: int = 6):
        """同一媒体 URL（含等价 headers）本轮只跑一次 ffprobe，其余站点直接拿结果。"""
        norm = normalize_url(url)
        if not norm:
            return ffprobe_helper.ffprobe_measure_speed(
                url, timeout_total=timeout_total, window_seconds=window_seconds,
                min_samples=min_samples, headers=headers)
        key = _key("speed", norm, _headers_key(headers),
                   f"{float(window_seconds):.1f}", str(int(min_samples)),
                   f"{float(timeout_total):.1f}")
        hit = self._get(self._speed, key)
        if hit is not None:
            self.stats["speed_hit"] += 1
            return copy.deepcopy(hit)
        self.stats["speed_miss"] += 1
        with CPU_SLOT.slot():
            res = ffprobe_helper.ffprobe_measure_speed(
                norm, timeout_total=timeout_total, window_seconds=window_seconds,
                min_samples=min_samples, headers=headers)
        try:
            self._put(self._speed, key, copy.deepcopy(res))
        except Exception:  # noqa: BLE001
            self._put(self._speed, key, res)
        return res

    # ---------------- 4K 元数据（media_open） ----------------
    def media_meta(self, url: str, timeout: float = 12.0,
                   probe_seconds: float = 3.0, headers: Optional[dict] = None) -> dict:
        norm = normalize_url(url)
        if not norm:
            return ffprobe_helper.media_open(url, timeout=timeout, probe_seconds=probe_seconds,
                                             headers=headers)
        key = _key("meta", norm, _headers_key(headers),
                   f"{float(timeout):.1f}", f"{float(probe_seconds):.1f}")
        hit = self._get(self._meta, key)
        if hit is not None:
            self.stats["meta_hit"] += 1
            return dict(hit)
        self.stats["meta_miss"] += 1
        with CPU_SLOT.slot():
            res = ffprobe_helper.media_open(norm, timeout=timeout,
                                            probe_seconds=probe_seconds, headers=headers)
        self._put(self._meta, key, dict(res))
        return res

    # ---------------- CMS/T4 小接口 JSON ----------------
    def fetch_json(self, api: str, query: str, timeout: float) -> dict:
        """search/detail 这类小接口的跨站点共享：同一 api+query 本轮只请求一次。"""
        url = api + (("&" if "?" in api else "?") + query if query else "")
        norm = normalize_url(url)
        if not norm:
            return {}
        key = _key("json", norm, f"{float(timeout):.1f}")
        hit = self._get(self._json, key)
        if hit is not None:
            self.stats["json_hit"] += 1
            return copy.deepcopy(hit)
        self.stats["json_miss"] += 1
        doc: dict = {}
        try:
            from script.utils.http_client import get_thread_session
            session = get_thread_session()
        except Exception:  # noqa: BLE001
            session = requests.Session()
        try:
            with IO_SLOT.slot():
                resp = session.get(norm, timeout=(3.5, timeout), verify=False,
                                   allow_redirects=True)
                if resp.status_code == 200:
                    import json as _json
                    text = (resp.text or "").strip()
                    if text.startswith(("{", "[")):
                        try:
                            loaded = _json.loads(text)
                            if isinstance(loaded, dict):
                                doc = loaded
                        except Exception:  # noqa: BLE001
                            doc = {}
        except Exception:  # noqa: BLE001
            doc = {}
        self._put(self._json, key, doc)
        return doc

    # ---------------- 通用记忆（供各探针复用昂贵调用） ----------------
    def memo(self, namespace: str, key: str, producer, store: str = "json"):
        """按 namespace 记忆一次昂贵调用结果（同一进程内线程安全）。

        producer 只会在未命中时执行一次；并发同 key 未命中时可能重复执行，
        这是可接受的重复请求成本，换取不引入跨线程锁等待。
        """
        name = f"{namespace}:{key}"
        target = getattr(self, f"_{store}", self._json)
        hit = self._get(target, name)
        if hit is not None:
            self.stats["json_hit"] += 1
            return copy.deepcopy(hit)
        self.stats["json_miss"] += 1
        value = producer()
        try:
            self._put(target, name, copy.deepcopy(value))
        except Exception:  # noqa: BLE001
            self._put(target, name, value)
        return value

    # ---------------- 统计 ----------------
    def summary(self) -> str:
        s = self.stats
        total = sum(s.values())
        hit = s["sniff_hit"] + s["speed_hit"] + s["meta_hit"] + s["json_hit"]
        rate = (hit * 100.0 / total) if total else 0.0
        return (f"样本共享：嗅探 {s['sniff_hit']}/{s['sniff_hit'] + s['sniff_miss']}、"
                f"测速 {s['speed_hit']}/{s['speed_hit'] + s['speed_miss']}、"
                f"4K元数据 {s['meta_hit']}/{s['meta_hit'] + s['meta_miss']}、"
                f"接口 {s['json_hit']}/{s['json_hit'] + s['json_miss']}，"
                f"总命中率={rate:.1f}%")


_HUB: Optional[SampleHub] = None
_HUB_LOCK = threading.Lock()


def get_hub(enabled: bool = True, ttl_minutes: float = 720.0) -> SampleHub:
    global _HUB
    with _HUB_LOCK:
        if _HUB is None:
            _HUB = SampleHub(enabled=enabled, ttl_minutes=ttl_minutes)
        else:
            _HUB.enabled = bool(enabled)
            _HUB.ttl = max(60.0, float(ttl_minutes or 720.0) * 60.0)
        return _HUB


def reset_hub() -> None:
    """单测/跨轮清理用。"""
    global _HUB
    with _HUB_LOCK:
        _HUB = None
