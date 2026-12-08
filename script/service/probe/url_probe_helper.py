"""
UrlProber：批量 URL 可达性 + 延迟探测（纯 HTTP，无重试、无下载）

设计目标（UrlProbe / 其它「只查链接活不活」的场景共用）：
1. **测真实地址**：直接 GET 目标 URL（`Range: bytes=0-0` 只取响应头），不再退化成
   `scheme://host/` 根路径 —— 根路径 200 但文件 404 的情况不会再被误判为可用。
2. **不重试**：探测要的是"现在活不活"，死链重试 3 次只会把 3s 拖成 10s。
3. **双超时**：连接段 `min(4, timeout)` 快速失败，读段 `timeout`。
4. **不改可用判据**：2xx/3xx = 可用；404/410 = 明确不存在（不可用）；
   403/405/501 常见于"拒绝 HEAD/拒绝 Range"，补一次普通 GET 复核后再判。
5. **同 URL 并发去重 + 结果缓存**：同一 jar/ext 被上百个站点引用时只发一次请求。
6. **批量并行**：`probe_many()` 用线程池，按 URL 维度并行，而不是按站点串行。
"""
import json
import os
import threading
import time
from typing import Dict, Iterable, List, Optional, Tuple
from concurrent.futures import ThreadPoolExecutor

from script.utils.http_client import create_http_session

FAIL_LAT = 999.0
Result = Tuple[bool, float, str]   # (ok, latency_seconds, reason)

# URL 级结果缓存：连续多轮运行时，同一个 jar/ext/CSP 主链不该每轮都重新请求。
# ok 复用 24h；硬失败（404/410/dns/refused）复用 12h；超时类失败不落盘（下轮重测）。
URL_CACHE_PATH = "output/cache/url_cache.jsonl"
URL_CACHE_TTL_OK = 24 * 3600
URL_CACHE_TTL_FAIL = 12 * 3600


def classify_error(err: str) -> str:
    low = err.lower()
    if "nameresolution" in low or "name or service not known" in low or "getaddrinfo" in low:
        return "dns"
    if "ssl" in low or "certificate" in low:
        return "ssl"
    if "timed out" in low or "timeout" in low:
        return "timeout"
    if "connection refused" in low or "newconnectionerror" in low:
        return "refused"
    return "other"


class UrlProber:
    """线程安全的 URL 探测器；一个实例可跨多轮 run 复用（带缓存）。"""

    def __init__(self, timeout: int = 5, workers: int = 16, cache_path: str = ""):
        self.timeout = max(1, int(timeout))
        self.connect_timeout = min(4, self.timeout)
        self.workers = max(1, int(workers))
        self.session = create_http_session(retries=0, pool_size=max(10, self.workers * 2))
        self._cache: Dict[str, Result] = {}
        self._cache_lock = threading.Lock()
        self._url_locks: Dict[str, threading.Lock] = {}
        self.stats: Dict[str, int] = {}
        self.cache_path = cache_path or ""
        self._dirty: Dict[str, Tuple[Result, float]] = {}
        if self.cache_path:
            self._load_cache()

    # ---------------- 持久化缓存 ----------------
    def _load_cache(self) -> None:
        """加载跨轮 URL 结果缓存；超时类失败不进来，避免把"当时卡住"永久化。"""
        if not self.cache_path or not os.path.exists(self.cache_path):
            return
        now = time.time()
        keep: Dict[str, Result] = {}
        try:
            with open(self.cache_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except Exception:  # noqa: BLE001
                        continue
                    url = str(rec.get("url") or "")
                    if not url:
                        continue
                    ts = float(rec.get("ts") or 0)
                    ok = bool(rec.get("ok"))
                    ttl = URL_CACHE_TTL_OK if ok else URL_CACHE_TTL_FAIL
                    if now - ts > ttl:
                        continue
                    keep[url] = (ok, float(rec.get("lat") or FAIL_LAT), str(rec.get("reason") or ""))
        except Exception:  # noqa: BLE001
            return
        with self._cache_lock:
            self._cache.update(keep)
        if keep:
            self._count("disk_cache")

    def _flush_cache(self) -> None:
        """把本轮新探测结果追加到磁盘（去掉已过期行超过上限时整体重写）。"""
        if not self.cache_path:
            return
        with self._cache_lock:
            dirty = dict(self._dirty)
            self._dirty.clear()
        if not dirty:
            return
        try:
            os.makedirs(os.path.dirname(self.cache_path) or ".", exist_ok=True)
            with open(self.cache_path, "a", encoding="utf-8") as f:
                for url, (res, ts) in dirty.items():
                    ok, lat, reason = res
                    f.write(json.dumps({"url": url, "ok": ok, "lat": lat,
                                        "reason": reason, "ts": ts}, ensure_ascii=False) + "\n")
            self._compact_if_needed()
        except Exception:  # noqa: BLE001
            pass

    def _compact_if_needed(self) -> None:
        try:
            size = os.path.getsize(self.cache_path)
        except Exception:  # noqa: BLE001
            return
        if size < 2 * 1024 * 1024:
            return
        now = time.time()
        keep: Dict[str, Dict] = {}
        try:
            with open(self.cache_path, "r", encoding="utf-8") as f:
                for line in f:
                    try:
                        rec = json.loads(line)
                    except Exception:  # noqa: BLE001
                        continue
                    url = str(rec.get("url") or "")
                    if not url:
                        continue
                    ttl = URL_CACHE_TTL_OK if rec.get("ok") else URL_CACHE_TTL_FAIL
                    if now - float(rec.get("ts") or 0) <= ttl:
                        keep[url] = rec
            tmp = self.cache_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                for rec in keep.values():
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            os.replace(tmp, self.cache_path)
        except Exception:  # noqa: BLE001
            pass

    # ---------------- 内部 ----------------
    def _url_lock(self, url: str) -> threading.Lock:
        with self._cache_lock:
            lk = self._url_locks.get(url)
            if lk is None:
                lk = threading.Lock()
                self._url_locks[url] = lk
            return lk

    def _count(self, key: str) -> None:
        with self._cache_lock:
            self.stats[key] = self.stats.get(key, 0) + 1

    def _request(self, url: str, method: str = "GET", range_bytes: bool = True) -> Tuple[int, float]:
        headers = {"Range": "bytes=0-0"} if (range_bytes and method == "GET") else {}
        t0 = time.perf_counter()
        resp = self.session.request(
            method,
            url,
            timeout=(self.connect_timeout, self.timeout),
            stream=True,
            allow_redirects=True,
            verify=False,     # 自签 / 域名不匹配证书很常见，不该判死
            headers=headers,
        )
        try:
            code = resp.status_code
            cost = time.perf_counter() - t0
        finally:
            resp.close()
        return code, cost

    def _fetch(self, url: str) -> Result:
        try:
            code, cost = self._request(url, "GET")
            # 403/405/501：服务器拒绝 Range/GET 探测头，补一次 HEAD 复核（不算两次延迟）
            if code in (403, 405, 501):
                try:
                    code2, _ = self._request(url, "HEAD", range_bytes=False)
                except Exception:  # noqa: BLE001
                    code2 = code
                if 200 <= code2 < 400:
                    return True, round(cost, 3), "ok"
                code = code2
            if 200 <= code < 400:
                return True, round(cost, 3), "ok"
            if code in (404, 410):
                return False, FAIL_LAT, f"http{code}"
            return False, FAIL_LAT, f"http{code}"
        except Exception as e:  # noqa: BLE001
            err = classify_error(str(e))
            # 超时/首包慢是最常见的误杀来源：同一 URL 再给一次机会（不带 Range，直接 GET）
            if err == "timeout":
                try:
                    code2, cost2 = self._request(url, "GET", range_bytes=False)
                    if 200 <= code2 < 400:
                        self._count("retry_ok")
                        return True, round(cost2, 3), "ok:retry"
                except Exception:  # noqa: BLE001
                    pass
            return False, FAIL_LAT, err
        finally:
            self._count("url")

    def probe(self, url: str) -> Result:
        """单 URL 探测（带缓存 + 同 URL 并发去重）。"""
        if not url:
            return False, FAIL_LAT, "empty"
        with self._cache_lock:
            hit = self._cache.get(url)
        if hit is not None:
            self._count("cache_hit")
            return hit
        with self._url_lock(url):
            with self._cache_lock:
                hit = self._cache.get(url)
            if hit is not None:
                self._count("cache_hit")
                return hit
            res = self._fetch(url)
            with self._cache_lock:
                self._cache[url] = res
                # 超时类失败不落盘：那是"这次卡住"，不是"这个地址死了"，下轮必须重测
                if str(res[2]) != "timeout":
                    self._dirty[url] = (res, time.time())
            return res

    def probe_many(self, urls: Iterable[str], progress_every: int = 50,
                   label: str = "UrlProber") -> Dict[str, Result]:
        """并行探测一批 URL，返回 url -> (ok, latency, reason)。"""
        from script.utils.log_helper import log_info

        uniq = list(dict.fromkeys(u for u in urls if u))
        todo: List[str] = []
        with self._cache_lock:
            for u in uniq:
                if u not in self._cache:
                    todo.append(u)
        cached = len(uniq) - len(todo)
        if not todo:
            return {u: self._cache[u] for u in uniq if u in self._cache}

        done = 0
        lock = threading.Lock()
        t0 = time.perf_counter()
        if len(todo) > 20:
            log_info(f"[{label}] 并行探测 {len(todo)} 个唯一URL（缓存命中={cached}，"
                     f"并发={self.workers}，连接超时={self.connect_timeout}s，读超时={self.timeout}s）")

        def _one(u: str) -> None:
            nonlocal done
            self.probe(u)
            with lock:
                done += 1
                if len(todo) > 20 and (done % progress_every == 0 or done == len(todo)):
                    log_info(f"[{label}] 进度 {done}/{len(todo)} 耗时={time.perf_counter() - t0:.1f}s")

        with ThreadPoolExecutor(max_workers=self.workers) as ex:
            list(ex.map(_one, todo))

        with self._cache_lock:
            out = {u: self._cache[u] for u in uniq if u in self._cache}
        self._flush_cache()
        if len(todo) > 20:
            log_info(f"[{label}] 探测完成：唯一URL={len(uniq)} 新请求={len(todo)} "
                     f"耗时={time.perf_counter() - t0:.1f}s")
        return out

    def stats_line(self) -> str:
        with self._cache_lock:
            s = dict(self.stats)
        return (f"请求={s.get('url', 0)} 缓存命中={s.get('cache_hit', 0)}")
