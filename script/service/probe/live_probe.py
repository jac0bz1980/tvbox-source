"""
LiveProbe：独立直播源可用性探测探针
职责：对 LiveItem 做 HTTP 连通探测，结果写入 additional["live_status"] /
["live_alive"]，并按状态决定是否保留

状态语义：
    ok          远端 2xx/3xx，可直接访问
    local_proxy 本地/私网代理地址，离线探测机无法验证，但客户端可能仍可用，保留
    blocked     401/403/405/429，可能是防盗链/地区限制，保留降级不判死
    dead        DNS/超时/拒绝连接/4xx/5xx，剔除
    invalid     空值、占位符、非 http(s)，剔除但计数，不再逐条 WARN

性能约定：并发探测 + 不重试 + (connect, read) 双超时 + 同 URL 本轮只测一次。
"""
import threading
import time
from typing import Any, Dict, List
from concurrent.futures import ThreadPoolExecutor

from script.service.probe.base_probe import BaseProbe
from script.model.live_model import LiveItem
from script.utils.http_client import create_http_session
from script.utils.log_helper import log_debug, log_info
from script.utils.url_safety import (
    extract_inner_url,
    is_private_host,
    normalize_url,
)

_KEEP_STATUSES = ("ok", "local_proxy", "blocked")


class LiveProbe(BaseProbe):
    def __init__(self, live_check_timeout: int = 5, workers: int = 12):
        self.live_check_timeout = max(1, int(live_check_timeout))
        self.connect_timeout = min(4, self.live_check_timeout)
        self.workers = max(1, int(workers))
        self.session = create_http_session(retries=0, pool_size=max(10, self.workers * 2))
        self._cache: Dict[str, Dict[str, Any]] = {}
        self._cache_lock = threading.Lock()
        self._url_locks: Dict[str, threading.Lock] = {}

    def _url_lock(self, url: str) -> threading.Lock:
        with self._cache_lock:
            lk = self._url_locks.get(url)
            if lk is None:
                lk = threading.Lock()
                self._url_locks[url] = lk
            return lk

    @staticmethod
    def _invalid_result(reason: str) -> Dict[str, Any]:
        return {
            "status": "invalid", "alive": False, "reason": reason,
            "http_status": 0, "latency": 0.0, "probe_url": "",
        }

    def _local_result(self, reason: str, probe_url: str = "",
                      inner_url: str = "") -> Dict[str, Any]:
        return {
            "status": "local_proxy", "alive": True, "reason": reason,
            "http_status": 0, "latency": 0.0, "probe_url": probe_url,
            "inner_url": inner_url,
        }

    def _check_url(self, raw_url: str) -> Dict[str, Any]:
        """返回状态字典；缓存以归一化后的 URL 为 key。"""
        normalized = normalize_url(raw_url)
        if not normalized:
            return self._invalid_result("empty_or_placeholder")
        with self._cache_lock:
            hit = self._cache.get(normalized)
        if hit is not None:
            return hit
        # 同 URL 并发去重：重复 URL 只发一次请求
        with self._url_lock(normalized):
            with self._cache_lock:
                hit = self._cache.get(normalized)
            if hit is not None:
                return hit

            result: Dict[str, Any]
            local_url = is_private_host(normalized, resolve_dns=True)
            inner = extract_inner_url(normalized)
            probe_url = normalized
            if local_url:
                # 本地代理：只验证它的内层公网 URL；不请求 127.0.0.1 等本地端口。
                if inner and not is_private_host(inner, resolve_dns=True):
                    probe_url = inner
                    local_reason = "local_proxy_inner_probe"
                else:
                    result = self._local_result("local_or_private_host", inner_url=inner)
                    with self._cache_lock:
                        self._cache[normalized] = result
                    return result
            else:
                local_reason = ""

            t0 = time.perf_counter()
            try:
                resp = self.session.get(
                    probe_url,
                    timeout=(self.connect_timeout, self.live_check_timeout),
                    stream=True,
                    allow_redirects=True,
                    verify=False,   # 证书异常是常见现象，不该判死
                )
                try:
                    code = int(resp.status_code)
                finally:
                    resp.close()
                latency = round(time.perf_counter() - t0, 3)
                if 200 <= code < 400:
                    result = {
                        "status": "ok", "alive": True, "reason": "http_ok",
                        "http_status": code, "latency": latency, "probe_url": probe_url,
                        "inner_url": inner,
                    }
                elif code in (401, 403, 405, 429):
                    result = {
                        "status": "blocked", "alive": False, "reason": f"http_{code}",
                        "http_status": code, "latency": latency, "probe_url": probe_url,
                        "inner_url": inner,
                    }
                else:
                    result = {
                        "status": "dead", "alive": False, "reason": f"http_{code}",
                        "http_status": code, "latency": latency, "probe_url": probe_url,
                        "inner_url": inner,
                    }
            except Exception as exc:  # noqa: BLE001
                if local_reason:
                    # 本地代理的内层暂时失败，不代表本地代理配置本身不可用，保留给客户端判断
                    result = self._local_result(
                        f"local_proxy_inner_fail:{type(exc).__name__}",
                        probe_url=probe_url, inner_url=inner,
                    )
                else:
                    result = {
                        "status": "dead", "alive": False,
                        "reason": f"{type(exc).__name__}: {str(exc)[:100]}",
                        "http_status": 0, "latency": 0.0, "probe_url": probe_url,
                        "inner_url": inner,
                    }
            with self._cache_lock:
                if local_url:
                    # 本地/私网代理本身不判死：内层探测结果只作为 reason 记录，客户端仍可能可用
                    result.update({
                        "status": "local_proxy",
                        "alive": True,
                        "reason": f"local_proxy:{result.get('reason')}",
                    })
                self._cache[normalized] = result
            return result

    def _probe_single_live(self, live: LiveItem) -> LiveItem:
        """探测单个 LiveItem 直播源，结果写入 additional 状态字段。"""
        if live.additional is None:
            live.additional = {}
        raw_url = live.url
        if not raw_url or not isinstance(raw_url, str):
            live.additional.update({
                "live_alive": False, "live_status": "invalid",
                "live_reason": "empty_url", "live_http_status": 0,
                "live_latency": 0.0,
            })
            log_debug(f"live url为空 name={getattr(live, 'name', '')}")
            return live

        result = self._check_url(raw_url)
        status = str(result.get("status") or "invalid")
        live.additional.update({
            "live_alive": bool(result.get("alive", False)),
            "live_status": status,
            "live_reason": str(result.get("reason") or "")[:160],
            "live_http_status": int(result.get("http_status") or 0),
            "live_latency": float(result.get("latency") or 0.0),
            "live_probe_url": str(result.get("probe_url") or "")[:240],
        })
        inner = str(result.get("inner_url") or "")
        if inner:
            live.additional["live_inner_url"] = inner[:240]
        normalized = normalize_url(raw_url)
        # 修正重复 scheme / 转义斜杠等脏地址；本地代理归一化后仍保留原始 query
        if normalized:
            live.url = normalized

        if status in ("dead", "invalid"):
            log_debug(f"live 剔除 name={getattr(live, 'name', '')} status={status} "
                      f"reason={live.additional.get('live_reason')} url={raw_url[:160]}")
        return live

    def run(self, item_list: List[LiveItem]) -> List[LiveItem]:
        total = len(item_list)
        out_list: List[LiveItem] = []
        if not total:
            log_info("live 探测完成：输入=0 存活=0")
            return out_list

        done = 0
        lock = threading.Lock()
        stats: Dict[str, int] = {}
        t0 = time.perf_counter()

        def _work(live: LiveItem) -> LiveItem:
            nonlocal done
            item = self._probe_single_live(live)
            status = item.additional.get("live_status", "invalid")
            with lock:
                stats[status] = stats.get(status, 0) + 1
                done += 1
                if done % 20 == 0 or done == total:
                    log_info(f"[LiveProbe] 进度 {done}/{total} 状态={dict(stats)}")
            return item

        log_info(f"[LiveProbe] 开始探测直播源：共 {total} 条（去重 URL={len({x.url for x in item_list if x.url})}），"
                 f"并发={self.workers}，连接超时={self.connect_timeout}s，读超时={self.live_check_timeout}s，不重试")
        with ThreadPoolExecutor(max_workers=self.workers) as ex:
            for item in ex.map(_work, item_list):
                if item.additional.get("live_status") in _KEEP_STATUSES:
                    out_list.append(item)

        log_info(f"live 探测完成：输入={total} 保留={len(out_list)} "
                 f"可用={stats.get('ok', 0)} 本地代理={stats.get('local_proxy', 0)} "
                 f"被拒={stats.get('blocked', 0)} 失效={stats.get('dead', 0)} "
                 f"非法={stats.get('invalid', 0)} 耗时={time.perf_counter() - t0:.1f}s")
        return out_list
