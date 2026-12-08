"""
LiveProbe：独立直播源可用性探测探针
职责：对 LiveItem 做 HTTP 连通探测；可选深测活时继续读取 m3u/txt 播放列表，
并验证至少一条频道的 HLS/直链媒体真实可读。结果写入 additional["live_status"] /
["live_alive"]，并按状态决定是否保留。

状态语义：
    ok           浅层可达，且深测活至少一条频道媒体可读（深测关闭时=HTTP 2xx/3xx）
    local_proxy  本地/私网代理地址，离线探测机无法验证，但客户端可能仍可用，保留
    blocked      401/403/405/429；深测中所有抽测频道均被拒，保留降级不判死
    unverified   播放列表可达/可解析，但本轮抽测频道未能证明媒体可读，保留
    dead         DNS/超时/拒绝连接/4xx/5xx，剔除
    invalid      空值、占位符、非 http(s)，剔除但计数，不再逐条 WARN

深测活只抽测少量频道，不把“整份列表全部频道可用”作为条件，避免大列表被
个别死频道拖死；但也不会把“播放列表 HTTP 200”直接当成直播可用。
"""
import re
import threading
import time
from typing import Any, Dict, List, Optional, Tuple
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

_KEEP_STATUSES = ("ok", "local_proxy", "blocked", "unverified")
_NOISE_NAME_RE = re.compile(
    r"(更新时间|更新公告|公告|测试|demo|test|^\d{4}[-/]\d{1,2}[-/]\d{1,2})",
    re.I,
)
_PLAYLIST_MAX_BYTES = 512 * 1024
_MEDIA_MAX_BYTES = 4096
_MAX_HLS_DEPTH = 2


class LiveProbe(BaseProbe):
    def __init__(self, live_check_timeout: int = 5, workers: int = 12,
                 deep: bool = False, deep_samples: int = 3,
                 deep_timeout: int = 6,
                 deep_max_bytes: int = _PLAYLIST_MAX_BYTES):
        self.live_check_timeout = max(1, int(live_check_timeout))
        self.connect_timeout = min(4, self.live_check_timeout)
        self.workers = max(1, int(workers))
        self.deep = bool(deep)
        self.deep_samples = max(1, int(deep_samples))
        self.deep_timeout = max(1, int(deep_timeout))
        self.deep_max_bytes = max(4096, int(deep_max_bytes))
        # 线程本地 session：requests.Session 不是线程安全的，多 worker 共用同一个实例
        # 会出现连接串用/池错乱，表现为偶发 unverified。与 cms/parse 探针口径对齐。
        self._local = threading.local()
        self._cache: Dict[str, Dict[str, Any]] = {}
        self._cache_lock = threading.Lock()
        self._url_locks: Dict[str, threading.Lock] = {}

    def _session(self):
        sess = getattr(self._local, "session", None)
        if sess is None:
            sess = create_http_session(retries=0, pool_size=max(10, self.workers * 2))
            self._local.session = sess
        return sess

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

    @staticmethod
    def _decode_text(body: bytes) -> str:
        if not body:
            return ""
        for enc in ("utf-8", "gb18030", "latin-1"):
            try:
                return body.decode(enc, errors="replace")
            except Exception:
                continue
        return ""

    @staticmethod
    def _read_limited(resp: Any, limit: int) -> bytes:
        """最多读 limit 字节；无限直播流也只读一小段就 close。"""
        chunks: List[bytes] = []
        size = 0
        try:
            for chunk in resp.iter_content(chunk_size=4096):
                if not chunk:
                    continue
                chunks.append(chunk)
                size += len(chunk)
                if size >= limit:
                    break
        except Exception:  # noqa: BLE001
            # 已读到的字节仍然可以用于判断（尤其是 TS/fMP4 文件头）
            pass
        return b"".join(chunks)[:limit]

    def _fetch_limited(self, url: str, headers: Optional[Dict[str, str]],
                       limit: int, range_header: bool = False,
                       timeout: Optional[float] = None) -> Tuple[int, str, Dict[str, str], bytes]:
        """GET 并读取有限正文，返回 (status, final_url, headers, body)。"""
        hdrs = dict(headers or {})
        if range_header:
            hdrs.setdefault("Range", f"bytes=0-{max(1, limit - 1)}")
        hdrs.setdefault(
            "Accept",
            "application/vnd.apple.mpegurl, application/x-mpegURL, video/*, */*",
        )
        try:
            resp = self._session().get(
                url,
                headers=hdrs,
                timeout=(self.connect_timeout, timeout or self.deep_timeout),
                stream=True,
                allow_redirects=True,
                verify=False,
            )
            try:
                status = int(resp.status_code)
                final_url = str(resp.url or url)
                resp_headers = {str(k): str(v) for k, v in resp.headers.items()}
                body = b""
                if 200 <= status < 400:
                    body = self._read_limited(resp, limit)
                return status, final_url, resp_headers, body
            finally:
                resp.close()
        except Exception:  # noqa: BLE001
            return 0, url, {}, b""

    @staticmethod
    def _parse_playlist(text: str, base_url: str) -> List[Dict[str, Any]]:
        """解析 m3u/m3u8/txt 频道列表，返回 [{name, url, headers}]。

        支持：
        - #EXTINF 下一行 URL；
        - #EXTVLCOPT:http-user-agent / http-referrer / http-cookie；
        - 纯文本 ``频道名,http://...``。
        """
        if not text:
            return []
        entries: List[Dict[str, Any]] = []
        name = ""
        headers: Dict[str, str] = {}

        def _add(raw_url: str) -> None:
            nonlocal name, headers
            # TVBox 频道地址允许用 $ 追加线路说明，例如
            # http://x/live.m3u8$LR•IPV4•2『线路1』，请求时必须截掉
            raw_url = str(raw_url or "").strip().split("$", 1)[0].strip()
            url = normalize_url(raw_url, base=base_url)
            if url:
                entries.append({"name": name[:80], "url": url, "headers": dict(headers)})
            name = ""
            headers = {}

        if "#EXTM3U" not in text.upper():
            for raw in text.splitlines():
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                m = re.match(r"^(.*?)\s*,\s*(https?://.+)$", line, re.I)
                if m:
                    name = m.group(1).strip()[:80]
                    _add(m.group(2).strip())
                elif line.lower().startswith(("http://", "https://")):
                    _add(line)
                else:
                    # TVBox txt 还有一种不带逗号的写法：频道名紧跟 URL，
                    # 例如“牛叔说电影http://host/douyu/2758565”。
                    m = re.match(r"^(.{1,80}?)(https?://\S+)$", line, re.I)
                    if m:
                        name = m.group(1).strip()[:80]
                        _add(m.group(2).strip())
            return entries

        for raw in text.splitlines():
            line = raw.strip()
            if not line:
                continue
            upper = line.upper()
            if upper.startswith("#EXTINF"):
                name = line.rsplit(",", 1)[-1].strip() if "," in line else ""
            elif upper.startswith("#EXTVLCOPT:"):
                opt = line.split(":", 1)[1].strip()
                if "=" not in opt:
                    continue
                key, value = opt.split("=", 1)
                key_l = key.strip().lower()
                value = value.strip()
                if key_l.endswith("http-user-agent"):
                    headers["User-Agent"] = value
                elif key_l.endswith(("http-referrer", "http-referer", "referrer", "referer")):
                    headers["Referer"] = value
                elif key_l.endswith("http-cookie"):
                    headers["Cookie"] = value
            elif line.startswith("#"):
                continue
            elif line.lower().startswith(("http://", "https://")):
                _add(line)
        return entries

    @staticmethod
    def _is_noise_channel(name: str) -> bool:
        return bool(_NOISE_NAME_RE.search(name or ""))

    def _select_candidates(self, entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """从列表里抽测少量频道；优先跳过“更新时间/公告/测试”占位项。"""
        usable: List[Dict[str, Any]] = []
        seen = set()
        for entry in entries:
            url = str(entry.get("url") or "")
            if not url or url in seen:
                continue
            if is_private_host(url, resolve_dns=True):
                continue
            seen.add(url)
            if not self._is_noise_channel(str(entry.get("name") or "")):
                usable.append(entry)
        if not usable:
            return []
        if len(usable) <= self.deep_samples:
            return usable

        # 首、中、尾各取一条，避免同一域名/同一分组连续失败造成误判
        positions = sorted({0, len(usable) // 2, len(usable) - 1})
        picked: List[Dict[str, Any]] = []
        for idx in positions:
            if len(picked) >= self.deep_samples:
                break
            item = usable[idx]
            if item not in picked:
                picked.append(item)
        if len(picked) < self.deep_samples:
            for item in usable:
                if item not in picked:
                    picked.append(item)
                if len(picked) >= self.deep_samples:
                    break
        return picked

    def _validate_binary(self, status: int, final_url: str,
                         resp_headers: Dict[str, str], body: bytes) -> Dict[str, Any]:
        if not 200 <= status < 400:
            return {"ok": False, "status": "blocked" if status in (401, 403, 405, 429) else "fail",
                    "reason": f"media_http_{status}", "url": final_url}
        ctype = (resp_headers.get("Content-Type") or "").lower()
        stripped = body.lstrip()
        if "text/html" in ctype or stripped.startswith(b"<"):
            return {"ok": False, "status": "fail", "reason": "media_html", "url": final_url}
        if ctype.startswith("image/"):
            return {"ok": False, "status": "fail", "reason": "media_image", "url": final_url}
        if "application/json" in ctype or stripped.startswith((b"{", b"[")):
            return {"ok": False, "status": "fail", "reason": "media_json", "url": final_url}
        if len(body) < 64:
            return {"ok": False, "status": "fail", "reason": f"media_too_small:{len(body)}",
                    "url": final_url}
        return {"ok": True, "status": "ok", "reason": "media_bytes", "url": final_url}

    def _check_binary(self, url: str, headers: Optional[Dict[str, str]]) -> Dict[str, Any]:
        """验证一个直链/切片：2xx/3xx、有真实字节、不是 HTML/JSON 错误页。"""
        status, final_url, resp_headers, body = self._fetch_limited(
            url, headers, _MEDIA_MAX_BYTES, range_header=True)
        return self._validate_binary(status, final_url, resp_headers, body)

    def _check_hls(self, url: str, headers: Optional[Dict[str, str]],
                   depth: int = 0) -> Dict[str, Any]:
        """验证 m3u8：如果是 master 就下钻 variant；否则抽测前 2 个切片。"""
        if depth > _MAX_HLS_DEPTH:
            return {"ok": False, "status": "fail", "reason": "hls_depth", "url": url}
        status, final_url, _resp_headers, body = self._fetch_limited(
            url, headers, self.deep_max_bytes)
        if not 200 <= status < 400:
            return {"ok": False, "status": "blocked" if status in (401, 403, 405, 429) else "fail",
                    "reason": f"hls_http_{status}", "url": final_url}
        text = self._decode_text(body)
        if "#EXTM3U" not in text.upper():
            return {"ok": False, "status": "fail", "reason": "not_m3u8", "url": final_url}

        lines = [x.strip() for x in text.splitlines()]
        variants: List[str] = []
        if "#EXT-X-STREAM-INF" in text.upper():
            for idx, line in enumerate(lines):
                if not line.upper().startswith("#EXT-X-STREAM-INF"):
                    continue
                for nxt in lines[idx + 1:]:
                    if not nxt or nxt.startswith("#"):
                        continue
                    variants.append(nxt)
                    break
                if len(variants) >= 2:
                    break
            for variant in variants:
                child = normalize_url(variant, base=final_url)
                if child and not is_private_host(child, resolve_dns=False):
                    res = self._check_hls(child, headers, depth + 1)
                    if res.get("ok"):
                        return res
            return {"ok": False, "status": "fail", "reason": "hls_variant_fail", "url": final_url}

        segments: List[str] = []
        for line in lines:
            if not line or line.startswith("#"):
                continue
            if line.lower().startswith(("http://", "https://")) or line.startswith("/"):
                segments.append(normalize_url(line, base=final_url))
            elif not re.match(r"^[a-z][a-z0-9+.-]*:", line, re.I):
                segments.append(normalize_url(line, base=final_url))
            if len(segments) >= 2:
                break
        segments = [x for x in segments if x and not is_private_host(x, resolve_dns=False)]
        if not segments:
            return {"ok": False, "status": "fail", "reason": "hls_no_segment", "url": final_url}

        last: Dict[str, Any] = {"ok": False, "status": "fail", "reason": "hls_segment_fail",
                                "url": final_url}
        for seg in segments[:2]:
            last = self._check_binary(seg, headers)
            if last.get("ok"):
                last["reason"] = "hls_segment_bytes"
                return last
        return last

    def _check_stream(self, entry: Dict[str, Any]) -> Dict[str, Any]:
        url = str(entry.get("url") or "")
        headers = entry.get("headers") if isinstance(entry.get("headers"), dict) else None
        if not url:
            return {"ok": False, "status": "fail", "reason": "empty_stream", "url": ""}
        if "m3u8" in url.lower() or url.lower().split("?")[0].endswith((".m3u", ".m3u8")):
            return self._check_hls(url, headers)

        status, final_url, resp_headers, body = self._fetch_limited(
            url, headers, _MEDIA_MAX_BYTES, range_header=True)
        if 200 <= status < 400 and b"#EXTM3U" in body[:512].upper():
            return self._check_hls(final_url or url, headers)
        return self._validate_binary(status, final_url, resp_headers, body)

    def _deep_result(self, base: Dict[str, Any], body: bytes, playlist_url: str,
                     ua: str = "") -> Dict[str, Any]:
        text = self._decode_text(body)
        entries = self._parse_playlist(text, playlist_url)
        result = dict(base)
        result["deep_stream_total"] = len(entries)
        if not entries:
            result.update({
                "status": "unverified", "alive": False,
                "reason": "deep_not_playlist" if "#EXTM3U" not in text.upper() else "deep_empty_playlist",
                "deep_checked": 0, "deep_ok": 0,
            })
            return result

        candidates = self._select_candidates(entries)
        if not candidates:
            result.update({
                "status": "unverified", "alive": False, "reason": "deep_no_http_candidate",
                "deep_checked": 0, "deep_ok": 0,
            })
            return result

        checked = 0
        blocked = 0
        last_reason = ""
        for entry in candidates:
            checked += 1
            headers = dict(entry.get("headers") or {})
            if ua:
                headers.setdefault("User-Agent", ua)
            res = self._check_stream({"url": entry.get("url"), "headers": headers})
            if res.get("ok"):
                result.update({
                    "status": "ok", "alive": True,
                    "reason": f"deep_ok:{str(entry.get('name') or 'stream')[:48]}",
                    "deep_checked": checked, "deep_ok": 1,
                    "deep_channel": str(entry.get("name") or "")[:80],
                    "deep_stream_url": str(res.get("url") or "")[:240],
                })
                return result
            last_reason = str(res.get("reason") or "")
            if res.get("status") == "blocked":
                blocked += 1

        result.update({
            "status": "blocked" if checked and blocked == checked else "unverified",
            "alive": False,
            "reason": f"deep_no_stream:{last_reason}"[:160],
            "deep_checked": checked, "deep_ok": 0,
        })
        return result

    def _check_url(self, raw_url: str, ua: str = "") -> Dict[str, Any]:
        """返回状态字典；缓存以归一化 URL + 自定义 UA 为 key。"""
        normalized = normalize_url(raw_url)
        if not normalized:
            return self._invalid_result("empty_or_placeholder")
        ua = str(ua or "")[:200]
        cache_key = normalized if not ua else f"{normalized}\nUA:{ua}"
        with self._cache_lock:
            hit = self._cache.get(cache_key)
        if hit is not None:
            return hit
        # 同 URL 并发去重：重复 URL 只发一次请求
        with self._url_lock(cache_key):
            with self._cache_lock:
                hit = self._cache.get(cache_key)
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
                        self._cache[cache_key] = result
                    return result
            else:
                local_reason = ""

            t0 = time.perf_counter()
            try:
                resp = self._session().get(
                    probe_url,
                    headers={"User-Agent": ua} if ua else None,
                    timeout=(self.connect_timeout, self.live_check_timeout),
                    stream=True,
                    allow_redirects=True,
                    verify=False,   # 证书异常是常见现象，不该判死
                )
                playlist_body = b""
                playlist_final = probe_url
                try:
                    code = int(resp.status_code)
                    playlist_final = str(resp.url or probe_url)
                    if self.deep and 200 <= code < 400:
                        playlist_body = self._read_limited(resp, self.deep_max_bytes)
                finally:
                    resp.close()
                latency = round(time.perf_counter() - t0, 3)
                if 200 <= code < 400:
                    result = {
                        "status": "ok", "alive": True, "reason": "http_ok",
                        "http_status": code, "latency": latency, "probe_url": probe_url,
                        "inner_url": inner,
                    }
                    if self.deep:
                        result = self._deep_result(result, playlist_body, playlist_final, ua=ua)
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
                self._cache[cache_key] = result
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

        result = self._check_url(raw_url, ua=str(getattr(live, "ua", "") or ""))
        status = str(result.get("status") or "invalid")
        live.additional.update({
            "live_alive": bool(result.get("alive", False)),
            "live_status": status,
            "live_reason": str(result.get("reason") or "")[:160],
            "live_http_status": int(result.get("http_status") or 0),
            "live_latency": float(result.get("latency") or 0.0),
            "live_probe_url": str(result.get("probe_url") or "")[:240],
        })
        if self.deep:
            live.additional.update({
                "live_deep": True,
                "live_deep_total": int(result.get("deep_stream_total") or 0),
                "live_deep_checked": int(result.get("deep_checked") or 0),
                "live_deep_ok": int(result.get("deep_ok") or 0),
            })
            channel = str(result.get("deep_channel") or "")
            if channel:
                live.additional["live_deep_channel"] = channel[:160]
            stream_url = str(result.get("deep_stream_url") or "")
            if stream_url:
                live.additional["live_deep_stream_url"] = stream_url[:240]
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
                 f"并发={self.workers}，连接超时={self.connect_timeout}s，读超时={self.live_check_timeout}s，"
                 f"深测活={'开' if self.deep else '关'}（每组抽测<={self.deep_samples} 条频道），不重试")
        with ThreadPoolExecutor(max_workers=self.workers) as ex:
            for item in ex.map(_work, item_list):
                if item.additional.get("live_status") in _KEEP_STATUSES:
                    out_list.append(item)

        log_info(f"live 探测完成：输入={total} 保留={len(out_list)} "
                 f"可用={stats.get('ok', 0)} 未验证={stats.get('unverified', 0)} "
                 f"本地代理={stats.get('local_proxy', 0)} "
                 f"被拒={stats.get('blocked', 0)} 失效={stats.get('dead', 0)} "
                 f"非法={stats.get('invalid', 0)} 耗时={time.perf_counter() - t0:.1f}s")
        return out_list

