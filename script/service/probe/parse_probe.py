"""ParseProbe：TVBox 解析器 parses 测活。

判定原则（比单纯 HTTP 200 更保守）：
- 网络层只剔除确定性死链（DNS/拒连/404/410/持续超时/持续 5xx）；
- 401/403/429 是 blocked，保留降权，不当作死链；
- type=1/2/3 用至少 2 个不同平台样本做真实 `?url=` 解析验证：两个样本必须返回
  不同媒体地址，且媒体地址通过 m3u8/mp4 真实性校验，才判 alive；
- 不同类型样本返回同一路媒体（host+path 相同，忽略签名 query）判 fixed_output；
- type=0 普通嗅探用无头浏览器做验证；Chromium 不带 H.264/AAC 专有编解码，
  也通常不能原生播放 HLS，拿不到 video 元数据时保留 unverified，不据此判死；
- 官方样本按 `ext.flag` 选平台；无 flag 的通用解析器优先用本轮 CMS 播放页/直链，
  官方样本只作兜底；
- 样本失效/平台不支持时只降级为 unverified，不误杀解析器。

additional 输出字段（不写入 TVBox parses JSON）：
  parse_status      alive / unverified / blocked / dead
  parse_confidence  100 / 60 / 40 / 0
  parse_type        归一化后的 type
  parse_http_status HTTP 状态码
  parse_error       失败原因（fixed_output/no_video/media_html 等）
  parse_sample      实际使用的测试播放页
  parse_resolved_url 解析成功的播放地址
  parse_media_verified 是否通过媒体真实性校验
  parse_distinct_outputs 不同媒体地址数量
  parse_tested      实际测试样本数
  latency           可达/解析延迟（秒）
"""
from __future__ import annotations

import hashlib
import html
import json
import os
import re
import copy
import threading
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit
from concurrent.futures import ThreadPoolExecutor

from script.service.probe.base_probe import BaseProbe
from script.service.probe.parse_samples import load_parse_samples, select_samples
from script.model.parse_model import ParseItem
from script.utils.browser_sniffer import get_browser_sniffer
from script.utils.http_client import create_http_session
from script.utils.log_helper import log_debug, log_info
from script.utils.url_safety import is_private_host, normalize_url

FAIL_LATENCY = 999.0
_BODY_LIMIT = 256 * 1024
_DEFAULT_UA = ("Mozilla/5.0 (Linux; Android 13; V2049A Build/TP1A.220624.014; wv) "
               "AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/116.0.0.0 "
               "Mobile Safari/537.36")
_KEEP_STATUS = ("alive", "unverified", "blocked")
_LOGIN_RE = re.compile(
    r"(请先登录|请登录|登录后观看|登录后播放|访问受限|验证码|页面不存在|"
    r"404\s*not\s*found|error\s*404|广告|域名.*拦截)", re.I)
_JSONP_RE = re.compile(r"^[\w$.]+\s*\(\s*(.*?)\s*\)\s*;?\s*$", re.S)
_URL_PARAM_NAMES = ("url", "jx", "v", "vid", "play", "playurl")


def _as_type(value: Any) -> int:
    try:
        return int(value)
    except Exception:
        return 1


def _ext_dict(item: ParseItem) -> Dict[str, Any]:
    ext = item.ext
    if isinstance(ext, dict):
        return ext
    if isinstance(ext, str):
        try:
            data = json.loads(ext)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}
    return {}


def _parse_flags(ext: Dict[str, Any]) -> Any:
    for key in ("flag", "flags"):
        if key in ext:
            return ext.get(key)
    return None


def _headers_for(item: ParseItem) -> Dict[str, str]:
    ext = _ext_dict(item)
    headers = {
        "User-Agent": _DEFAULT_UA,
        "Accept": "application/json,text/plain,text/html,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    raw = ext.get("header") or ext.get("headers")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            raw = None
    if isinstance(raw, dict):
        for k, v in raw.items():
            if k and v is not None:
                headers[str(k)] = str(v)
    return headers


def _build_test_url(base: str, sample: str) -> str:
    """把样本 URL 填进解析器的 url/jx/v 参数；支持 {url} 占位符。"""
    base = str(base or "").strip()
    if "{url}" in base:
        return base.replace("{url}", quote(sample, safe=""))
    parts = urlsplit(base)
    qs = parse_qsl(parts.query, keep_blank_values=True)
    existing = [(k, v) for k, v in qs if k.lower() in _URL_PARAM_NAMES]
    param = existing[0][0] if existing else "url"
    qs = [(k, v) for k, v in qs if k != param]
    qs.append((param, sample))
    return urlunsplit((parts.scheme, parts.netloc, parts.path,
                       urlencode(qs, doseq=True), parts.fragment))


def _is_direct_media_url(url: str) -> bool:
    """判断样本是否本身就是媒体流；type0 需要播放页而不是裸 m3u8。"""
    try:
        path = urlsplit(str(url or "")).path.lower()
    except Exception:  # noqa: BLE001
        return False
    return any(path.endswith(ext) for ext in (
        ".m3u8", ".mp4", ".mkv", ".flv", ".ts", ".avi", ".mov", ".m4v",
    ))


def _extract_media_urls(body: str, limit: int = 5) -> List[str]:
    """从解析器页面 HTML/JS 里提取直接媒体地址。

    type0 的页面经常把真实 m3u8 写在 `var url='...'` 或 iframe 参数里；
    Playwright 的 Chromium 不带 HLS 解码，页面不一定会发出媒体请求。
    这里只接受 path 以媒体扩展名结尾的 URL，裸页面/播放器地址会被过滤。
    """
    text = (body or "").replace("\\/", "/").replace("\\u002F", "/")
    text = html.unescape(text)
    out: List[str] = []
    for raw in re.findall(r"""https?://[^\s"'<>\\]+""", text)[:400]:
        u = raw.rstrip("),;]}")
        if u.startswith("//"):
            u = "https:" + u
        if not _is_direct_media_url(u):
            continue
        if u not in out:
            out.append(u)
        if len(out) >= limit:
            break
    return out


def _is_login_or_error_body(text: str, ctype: str) -> bool:
    low = (text or "")[:3000].lower()
    if "json" in (ctype or "").lower():
        return False
    if not text:
        return False
    if "<html" not in low and "<!doctype" not in low and "登录" not in low:
        return False
    return bool(_LOGIN_RE.search(low))


def _json_url(data: Any) -> str:
    """从常见解析响应中提取播放地址。"""
    if isinstance(data, str):
        return data.strip() if data.strip().lower().startswith(
            ("http://", "https://", "//", "magnet:", "ed2k:")) else ""
    if isinstance(data, list):
        for item in data:
            got = _json_url(item)
            if got:
                return got
        return ""
    if not isinstance(data, dict):
        return ""
    for key in ("url", "play_url", "playUrl", "video", "src"):
        got = _json_url(data.get(key))
        if got:
            return got
    for key in ("data", "result", "results", "list"):
        if key in data:
            got = _json_url(data.get(key))
            if got:
                return got
    return ""


def _validate_parse_body(body: str, ctype: str) -> Tuple[bool, str, str]:
    """返回 (是否成功, 播放地址, 原因)。"""
    text = (body or "").strip().lstrip("\ufeff")
    if not text:
        return False, "", "empty_body"
    low_ctype = (ctype or "").lower()
    # 不少解析器把 JSON 标成 text/html，不能只看 Content-Type，正文以 < 开头才算 HTML。
    if text.startswith("<"):
        return False, "", "html_body"
    if "html" in low_ctype and not text.startswith(("{", "[", "http://", "https://", "//")):
        return False, "", "html_body"
    # 少数解析器直接返回纯文本播放地址
    if text.lower().startswith(("http://", "https://", "//")):
        if text.startswith("//"):
            text = "https:" + text
        return True, text, "plain_url"
    m = _JSONP_RE.match(text)
    if m:
        text = m.group(1).strip()
    try:
        data = json.loads(text)
    except Exception:
        return False, "", "not_json"
    # 常见错误 code / msg
    if isinstance(data, dict):
        code = data.get("code", data.get("status", None))
        if code not in (None, 0, 200, "0", "200", "success", "ok"):
            return False, "", f"code={code}"
        msg = str(data.get("msg") or data.get("message") or "")
        if msg and re.search(r"(失败|错误|不支持|unsupported|error|invalid)", msg, re.I):
            if not _json_url(data):
                return False, "", f"msg={msg[:40]}"
    got = _json_url(data)
    if not got:
        return False, "", "no_url"
    if got.startswith("//"):
        got = "https:" + got
    if not got.lower().startswith(("http://", "https://", "magnet:", "ed2k:")):
        return False, "", "bad_url_scheme"
    return True, got, "ok"


def _extract_media_headers(body: str) -> Dict[str, str]:
    """解析器返回的 header 是播放器请求媒体时真正需要的请求头。"""
    text = (body or "").strip().lstrip("\ufeff")
    m = _JSONP_RE.match(text)
    if m:
        text = m.group(1).strip()
    try:
        data = json.loads(text)
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    raw = data.get("header") or data.get("headers")
    if not isinstance(raw, dict):
        for key in ("data", "result"):
            sub = data.get(key)
            if isinstance(sub, dict):
                raw = sub.get("header") or sub.get("headers")
                if isinstance(raw, dict):
                    break
    if not isinstance(raw, dict):
        return {}
    out: Dict[str, str] = {}
    for key, value in raw.items():
        if key and value is not None:
            out[str(key)] = str(value)
    return out


def _classify_error(err: str) -> str:
    low = err.lower()
    if "nameresolution" in low or "name or service not known" in low or "getaddrinfo" in low:
        return "dns"
    if "ssl" in low or "certificate" in low:
        return "ssl"
    if "timed out" in low or "timeout" in low:
        return "timeout"
    if "connection refused" in low or "newconnectionerror" in low:
        return "refused"
    if "connection reset" in low or "remote disconnected" in low or "proxy" in low:
        return "network"
    return "other"


def _media_identity(url: str) -> str:
    """用于判断两个样本是否返回了同一路媒体，忽略签名 query。"""
    try:
        parts = urlsplit(url)
        return f"{parts.netloc.lower()}|{parts.path.rstrip('/').lower()}"
    except Exception:
        return ""


def _browser_video_url(got: Dict[str, Any]) -> str:
    src = str(got.get("video_src") or "")
    if src.lower().startswith(("http://", "https://")):
        return src
    return str(got.get("url") or "")


class ParseProbe(BaseProbe):
    def __init__(self, timeout: int = 6, workers: int = 16,
                 config_dir: str = "", samples_path: str = "",
                 keep_unverified: bool = True, strict: bool = False,
                 browser_sniffer=None, browser_timeout: float = 10.0,
                 item_timeout: float | None = None,
                 type0_workers: int = 2):
        self.timeout = max(1, int(timeout))
        self.connect_timeout = min(4, self.timeout)
        self.workers = max(1, int(workers))
        self.type0_workers = max(1, int(type0_workers))
        self.keep_unverified = bool(keep_unverified)
        self.strict = bool(strict)
        self.browser_timeout = max(2.0, float(browser_timeout))
        # 单条解析器的硬上限：基础请求 + 最多 4 个样本 + 最多 2 次浏览器验证。
        # 不能用 ThreadPoolExecutor.shutdown(wait=True) 来兜底：只要有一条 requests
        # 卡在 socket 读、DNS 或 Playwright 收尾，ex.map 就会永远停在它前面。
        self.item_timeout = max(
            30.0,
            float(item_timeout) if item_timeout is not None else max(35.0, self.timeout * 5.0),
        )
        if not config_dir:
            config_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "../../../config"))
        self.config_dir = config_dir
        self.samples = load_parse_samples(samples_path, config_dir)
        self.browser = browser_sniffer
        self.cms_samples: List[str] = []
        # 探测专用：不重试（重试会把死链耗时放大；网络/5xx 在单条请求内部只补 1 次）
        self.session = create_http_session(retries=0, pool_size=max(10, self.workers * 2))
        self._cache: Dict[str, Dict[str, Any]] = {}
        self._cache_lock = threading.Lock()
        self._url_locks: Dict[str, threading.Lock] = {}

    def set_cms_samples(self, urls: List[str]) -> None:
        """可选：传入本轮 CMS 播放地址；播放页优先于裸媒体，供通用解析器嗅探。"""
        seen = set()
        pages: List[str] = []
        media: List[str] = []
        for u in urls or []:
            if not isinstance(u, str) or not u or u in seen:
                continue
            seen.add(u)
            (media if _is_direct_media_url(u) else pages).append(u)
        self.cms_samples = pages + media

    def _url_lock(self, key: str) -> threading.Lock:
        with self._cache_lock:
            lk = self._url_locks.get(key)
            if lk is None:
                lk = threading.Lock()
                self._url_locks[key] = lk
            return lk

    def _request(self, url: str, headers: Dict[str, str],
                 read_body: bool = True) -> Dict[str, Any]:
        """带缓存/单 URL 去重的 GET；返回状态、延迟、正文、最终 URL。"""
        hkey = hashlib.sha1(
            json.dumps(headers, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()[:12]
        key = f"{url}|{hkey}|{int(read_body)}"
        with self._cache_lock:
            hit = self._cache.get(key)
        if hit is not None:
            return hit
        with self._url_lock(key):
            with self._cache_lock:
                hit = self._cache.get(key)
            if hit is not None:
                return hit
            res = self._request_once(url, headers, read_body)
            with self._cache_lock:
                self._cache[key] = res
            return res

    def _request_once(self, url: str, headers: Dict[str, str],
                      read_body: bool) -> Dict[str, Any]:
        last: Dict[str, Any] = {}
        # requests 的 read timeout 只管单次 socket 读；服务端慢速滴数据时，
        # iter_content 可能把 256KB 上限拖成几分钟。这里给每次尝试加硬截止时间。
        # 关键是每次尝试单独计时：旧实现共用一个预算，第一次超时后第二次已经没时间，
        # 很多慢解析器因此被直接记成 dead/timeout。
        attempt_budget = max(4.0, float(self.timeout))
        for attempt in range(2):
            deadline = time.monotonic() + attempt_budget
            t0 = time.perf_counter()
            try:
                resp = self.session.get(
                    url, headers=headers,
                    timeout=(self.connect_timeout, self.timeout),
                    stream=True, allow_redirects=True, verify=False,
                )
                status = resp.status_code
                ctype = (resp.headers.get("content-type") or "").lower()
                body = ""
                if read_body:
                    buf = bytearray()
                    # 关键：iter_content 会等缓冲区凑满才返回。服务端 1 字节/秒地滴数据时，
                    # 只靠循环里的 deadline 检查仍会卡住；定时器到点直接关闭 response，
                    # 从 socket 层打断阻塞读取。
                    timer = threading.Timer(attempt_budget, resp.close)
                    timer.daemon = True
                    timer.start()
                    try:
                        for chunk in resp.iter_content(1):
                            if time.monotonic() >= deadline:
                                raise TimeoutError(
                                    f"body read exceeded {attempt_budget:.1f}s budget")
                            buf.extend(chunk)
                            if len(buf) >= _BODY_LIMIT:
                                break
                        if time.monotonic() >= deadline:
                            raise TimeoutError(
                                f"body read exceeded {attempt_budget:.1f}s budget")
                    finally:
                        timer.cancel()
                        resp.close()
                    body = bytes(buf).decode("utf-8", "ignore")
                else:
                    resp.close()
                final_url = resp.url or url
                lat = round(time.perf_counter() - t0, 3)
                kind = "http_ok" if 200 <= status < 300 else (
                    "redirect" if 300 <= status < 400 else
                    "blocked" if status in (401, 403, 429) else
                    "dead" if status in (404, 410) else
                    "server" if status >= 500 else "status"
                )
                res = {
                    "kind": kind, "status": status, "latency": lat, "body": body,
                    "ctype": ctype, "final_url": final_url, "error": "",
                    "attempts": attempt + 1,
                }
                if kind in ("http_ok", "redirect", "blocked", "dead"):
                    return res
                last = res
                if attempt == 0 and kind == "server":
                    time.sleep(0.35)
                    continue
                return res
            except Exception as exc:  # noqa: BLE001
                kind = _classify_error(str(exc))
                if time.monotonic() >= deadline:
                    kind = "timeout"
                last = {
                    "kind": kind, "status": 0,
                    "latency": FAIL_LATENCY, "body": "", "ctype": "",
                    "final_url": url, "error": f"{type(exc).__name__}: {exc}"[:200],
                    "attempts": attempt + 1,
                }
                if (attempt == 0 and last["kind"] in (
                        "timeout", "network", "other", "dns", "refused")):
                    time.sleep(0.3)
                    continue
                break
        return last

    def _base_probe(self, item: ParseItem) -> Dict[str, Any]:
        url = normalize_url(item.url)
        typ = _as_type(item.type)
        if not url or not isinstance(url, str):
            if typ == 0:
                # 内置/无 URL 的嗅探器，不能因为没法 GET 就判死
                return {"status": "unverified", "confidence": 60, "reason": "no_url_builtin",
                        "latency": 0.0, "http_status": 0}
            return {"status": "dead", "confidence": 0, "reason": "no_url",
                    "latency": FAIL_LATENCY, "http_status": 0}
        if typ != 0 and is_private_host(url, resolve_dns=True):
            # 离线探测机无法访问解析器所在内网，也不能替用户探测内网端口
            return {"status": "unverified", "confidence": 60, "reason": "private_url",
                    "latency": 0.0, "http_status": 0}
        headers = _headers_for(item)
        res = self._request(url, headers, read_body=True)
        kind = res.get("kind")
        status = res.get("status")
        lat = res.get("latency", FAIL_LATENCY)
        if kind == "http_ok" or kind == "redirect":
            if _is_login_or_error_body(res.get("body", ""), res.get("ctype", "")):
                return {"status": "unverified", "confidence": 60, "reason": "invalid_body",
                        "latency": lat, "http_status": status}
            return {"status": "unverified", "confidence": 60, "reason": "reachable",
                    "latency": lat, "http_status": status}
        if kind == "blocked":
            return {"status": "blocked", "confidence": 40, "reason": f"http_{status}",
                    "latency": FAIL_LATENCY, "http_status": status}
        if kind in ("dead", "status"):
            # 解析器地址普遍需要 url/v 参数，裸地址返回 404/400/405 很常见，
            # 不能据此判死；交给后续带样本的功能探测决定。
            return {"status": "unverified", "confidence": 60,
                    "reason": f"base_http_{status}", "latency": lat,
                    "http_status": status}
        if kind == "server":
            # 5xx 也可能只是裸地址参数缺失/上游临时错误，带样本再测一次。
            return {"status": "unverified", "confidence": 60,
                    "reason": f"base_http_{status}", "latency": lat,
                    "http_status": status}
        if typ != 0 and kind in ("timeout", "refused", "network", "other"):
            # type1/2/3 的裸地址常带空的 ?url=，服务端可能一直等上游而超时；
            # 这并不代表填入样本后也不可用，必须继续做功能探测。
            return {"status": "unverified", "confidence": 60,
                    "reason": f"base_network_{kind}", "latency": lat,
                    "http_status": status}
        return {"status": "dead", "confidence": 0, "reason": kind or "request_failed",
                "latency": FAIL_LATENCY, "http_status": status}

    def _browser_verify(self, test_url: str, referer: str = "") -> Dict[str, Any]:
        browser = self.browser
        if browser is None or not getattr(browser, "available", False):
            return {"status": "disabled", "url": "", "video_ok": False}
        try:
            return browser.sniff(test_url, referer=referer, timeout=self.browser_timeout)
        except Exception as exc:  # noqa: BLE001
            return {"status": "error", "url": "", "error": str(exc)[:120], "video_ok": False}

    def _check_media(self, url: str, headers: Dict[str, str]) -> Tuple[bool, str, str]:
        """轻量验证解析结果是不是真实媒体，而不是广告页/普通网页。

        m3u8 必须读到 #EXTM3U；mp4/flv/ts 看 Content-Type 或文件头；HTML 一律拒绝。
        部分 CDN 会拒绝 Range（403/416），此时退回普通 GET，避免把可用媒体误判。
        """
        resolved = normalize_url(url)
        if not resolved:
            return False, "bad_scheme", ""
        if is_private_host(resolved, resolve_dns=False):
            return False, "private_media", resolved
        path = urlsplit(resolved).path.lower()
        base_headers = dict(headers or {})
        base_headers.update({
            "Accept": "application/vnd.apple.mpegurl,application/x-mpegURL,"
                      "video/mp4,video/*,*/*;q=0.8",
        })

        def _fetch(use_range: bool):
            req_headers = dict(base_headers)
            if use_range:
                req_headers["Range"] = "bytes=0-2047"
            budget = max(4.0, min(float(self.timeout), 8.0))
            deadline = time.monotonic() + budget
            resp = self.session.get(
                resolved, headers=req_headers,
                timeout=(min(4, self.timeout), self.timeout),
                stream=True, allow_redirects=True, verify=False,
            )
            status = resp.status_code
            ctype = (resp.headers.get("content-type") or "").lower()
            final_url = resp.url or resolved
            body = b""
            timer = threading.Timer(budget, resp.close)
            timer.daemon = True
            timer.start()
            try:
                for chunk in resp.iter_content(1):
                    body += chunk
                    if len(body) >= 2048 or time.monotonic() >= deadline:
                        break
                if time.monotonic() >= deadline:
                    raise TimeoutError
            finally:
                timer.cancel()
                resp.close()
            return status, ctype, final_url, body

        try:
            status, ctype, final_url, body = _fetch(True)
            if status in (400, 403, 405, 416):
                # Range 不被支持或防盗链只拦 Range 时，普通 GET 仍可能拿到媒体。
                try:
                    status, ctype, final_url, body = _fetch(False)
                except Exception:  # noqa: BLE001
                    pass
        except TimeoutError:
            return False, "media_timeout", resolved
        except Exception as exc:  # noqa: BLE001
            return False, f"media_request:{type(exc).__name__}", resolved
        if status not in (200, 206):
            return False, f"media_http:{status}", final_url
        text = body.decode("utf-8", "ignore").lstrip("\ufeff \t\r\n")
        low_text = text[:256].lower()
        if low_text.startswith(("<!doctype", "<html", "<head", "<body")):
            return False, "media_html", final_url
        upper_text = text[:2048].upper()
        # 不依赖扩展名/Content-Type：不少 CDN 用 /play?id= 这类无扩展名地址
        # 返回 application/octet-stream 的 HLS 清单；也有 CDN 错误地标 text/html。
        if "#EXTM3U" in upper_text:
            return True, "m3u8", final_url
        if "html" in ctype:
            return False, "media_html", final_url
        if ctype and "mpegurl" in ctype:
            return False, "m3u8_no_header", final_url
        if ".m3u8" in path:
            return False, "m3u8_no_header", final_url
        if "video/" in ctype:
            return True, "video_content_type", final_url
        if any(path.endswith(ext) for ext in (".mp4", ".flv", ".mkv", ".ts")):
            if text.startswith("FLV") or body[:1] == b"\x47" or b"ftyp" in body[:64]:
                return True, path.rsplit(".", 1)[-1], final_url
            return False, "media_magic", final_url
        # 无扩展名的 octet-stream：只接受明确的 TS/MP4 文件头，避免把任意二进制当媒体。
        if "octet-stream" in ctype:
            if body[:1] == b"\x47":
                return True, "ts", final_url
            if b"ftyp" in body[:64]:
                return True, "mp4", final_url
        return False, "not_media", final_url

    def _functional_probe(self, item: ParseItem, base: Dict[str, Any]) -> Dict[str, Any]:
        typ = _as_type(item.type)
        ext = _ext_dict(item)
        samples = select_samples(_parse_flags(ext), self.samples,
                                 self.cms_samples, max_total=4)
        if not samples:
            return {"status": "unverified", "confidence": 60,
                    "reason": "no_platform_sample", "latency": base.get("latency", FAIL_LATENCY)}

        headers = _headers_for(item)

        # type=0：普通嗅探/WebView; 不能只看页面有没有媒体请求，必须有真实 video 播放器。
        if typ == 0:
            if not getattr(self.browser, "available", False):
                return {"status": "unverified", "confidence": 60,
                        "reason": "type0_no_browser", "latency": base.get("latency", FAIL_LATENCY)}
            tried = []
            outputs = []
            for platform, sample in samples[:2]:
                test_url = _build_test_url(normalize_url(item.url) or item.url, sample)
                got = self._browser_verify(test_url, referer=test_url)
                if got.get("status") == "busy":
                    # 浏览器池只是瞬间排满，稍等一次可能拿到空闲 worker；
                    # 直接记 browser_busy 会把“没验证”当成页面无媒体/不可用。
                    time.sleep(max(0.5, min(1.5, float(self.browser_timeout) / 8.0)))
                    got = self._browser_verify(test_url, referer=test_url)
                # 浏览器池已满/已熔断时不要继续排队，否则最后几条会把整轮拖住。
                if got.get("status") in ("busy", "disabled", "circuit_open"):
                    tried.append({
                        "platform": platform, "sample": sample, "http": 0,
                        "kind": got.get("status", ""), "video_ok": False,
                        "video_count": 0, "video_duration": 0,
                        "media_ok": False, "media_reason": "browser_unavailable",
                        "resolved": "",
                    })
                    break
                out_url = _browser_video_url(got) or str(got.get("url") or "")
                video_ok = bool(got.get("video_ok"))
                media_ok, media_reason, media_url = (False, "no_video", out_url)
                # 浏览器已拿到 status=ok 和最佳媒体候选时，即使 Chromium 因缺少
                # H.264/AAC 编解码拿不到 duration/readyState，也要实际校验候选流。
                if out_url and (video_ok or got.get("status") == "ok"):
                    media_headers = dict(headers)
                    media_headers["Referer"] = test_url
                    media_ok, media_reason, media_url = self._check_media(out_url, media_headers)
                # Chromium 不能原生播 HLS，页面可能只是没发出媒体请求；
                # 页面 HTML/JS 里若已写出真实 m3u8/mp4，补一次 HTTP 侧提取。
                if not media_ok and not _is_direct_media_url(sample):
                    page_res = self._request(test_url, headers, read_body=True)
                    if page_res.get("kind") == "http_ok":
                        for cand in _extract_media_urls(page_res.get("body", "")):
                            if cand.lower().rstrip("/") == str(sample).lower().rstrip("/"):
                                continue
                            mh = dict(headers)
                            mh["Referer"] = test_url
                            ok2, reason2, url2 = self._check_media(cand, mh)
                            if ok2:
                                media_ok, media_reason, media_url = True, "html_fallback", url2
                                break
                            media_reason = reason2 or media_reason
                tried.append({
                    "platform": platform, "sample": sample, "http": 0,
                    "kind": got.get("status", ""), "video_ok": video_ok,
                    "video_count": got.get("video_count", 0),
                    "video_duration": got.get("video_duration", 0),
                    "codec_h264": got.get("codec_h264", ""),
                    "codec_hls": got.get("codec_hls", ""),
                    "media_ok": media_ok, "media_reason": media_reason,
                    "resolved": media_url or out_url,
                })
                if media_ok:
                    outputs.append({"platform": platform, "sample": sample, "url": media_url or out_url})
            if len(outputs) >= 2:
                identities = {_media_identity(o["url"]) for o in outputs if _media_identity(o["url"])}
                if len(identities) < 2:
                    return {"status": "dead", "confidence": 0, "reason": "fixed_output",
                            "latency": base.get("latency", FAIL_LATENCY),
                            "tried": tried, "outputs": outputs, "distinct_outputs": len(identities),
                            "media_verified": True}
                return {"status": "alive", "confidence": 100, "reason": "browser_media",
                        "latency": base.get("latency", FAIL_LATENCY),
                        "sample": outputs[0]["sample"], "resolved_url": outputs[0]["url"],
                        "platform": outputs[0]["platform"], "browser_status": "ok",
                        "tried": tried, "outputs": outputs, "distinct_outputs": len(identities),
                        "media_verified": True}
            if outputs:
                return {"status": "unverified", "confidence": 60,
                        "reason": "insufficient_samples", "latency": base.get("latency", FAIL_LATENCY),
                        "tried": tried, "outputs": outputs, "distinct_outputs": 1,
                        "sample": outputs[0]["sample"]}
            if any(t.get("kind") == "codec_unsupported" for t in tried):
                return {"status": "unverified", "confidence": 60,
                        "reason": "browser_codec_unsupported", "latency": base.get("latency", FAIL_LATENCY),
                        "tried": tried}
            if any(t.get("kind") in ("busy", "disabled", "circuit_open") for t in tried):
                # 浏览器池繁忙/熔断说明这一条根本没验证，不能当成页面无媒体。
                return {"status": "unverified", "confidence": 60,
                        "reason": "browser_busy", "latency": base.get("latency", FAIL_LATENCY),
                        "tried": tried}
            if any(t.get("kind") == "timeout" for t in tried):
                return {"status": "unverified", "confidence": 60,
                        "reason": "browser_timeout", "latency": base.get("latency", FAIL_LATENCY),
                        "tried": tried}
            if any(t.get("kind") in ("ok", "no_media") and not t.get("video_ok")
                   and int(t.get("video_count") or 0) > 0 for t in tried):
                # 页面里确有 video 元素，但 Chromium 拿不到 duration/尺寸。
                return {"status": "unverified", "confidence": 60,
                        "reason": "browser_no_video", "latency": base.get("latency", FAIL_LATENCY),
                        "tried": tried}
            if any(t.get("media_reason") not in ("", "no_video") for t in tried):
                return {"status": "unverified", "confidence": 60,
                        "reason": "browser_media_unverified", "latency": base.get("latency", FAIL_LATENCY),
                        "tried": tried}
            return {"status": "unverified", "confidence": 60,
                    "reason": "browser_no_media", "latency": base.get("latency", FAIL_LATENCY),
                    "tried": tried, "sample": samples[0][1]}

        # type=1/2/3：真实解析请求 + JSON 校验 + 媒体真实性校验 + 多样本一致性校验
        tried = []
        blocked = 0
        outputs = []
        resolved_outputs: List[str] = []
        base_network = str(base.get("reason", "")).startswith("base_network_")
        for platform, sample in samples:
            test_url = _build_test_url(normalize_url(item.url) or item.url, sample)
            res = self._request(test_url, headers, read_body=True)
            row = {"platform": platform, "sample": sample,
                   "http": res.get("status"), "kind": res.get("kind")}
            tried.append(row)
            if res.get("kind") == "blocked":
                blocked += 1
                continue
            if res.get("kind") != "http_ok":
                row["reason"] = res.get("kind") or "request_failed"
                # 裸地址网络失败时先只验证一个样本；样本仍超时就别把 4 个样本
                # 全部耗满，避免慢解析器把单条 40s 预算拖成 probe_timeout。
                if base_network and res.get("kind") in ("timeout", "refused", "network", "other"):
                    break
                continue
            ok, resolved, reason = _validate_parse_body(res.get("body", ""), res.get("ctype", ""))
            if not ok:
                row["reason"] = reason
                continue
            resolved_outputs.append(resolved)
            media_headers = dict(headers)
            media_headers.update(_extract_media_headers(res.get("body", "")))
            media_headers["Referer"] = test_url
            media_ok, media_reason, media_url = self._check_media(resolved, media_headers)
            row.update({"resolved": resolved, "media_ok": media_ok,
                        "media_reason": media_reason, "media_url": media_url})
            if not media_ok:
                row["reason"] = media_reason
                continue
            outputs.append({"platform": platform, "sample": sample,
                            "url": media_url or resolved})
            if len(outputs) >= 2:
                identities = {_media_identity(o["url"]) for o in outputs if _media_identity(o["url"])}
                if len(identities) >= 2:
                    break
        if blocked == len(samples):
            return {"status": "blocked", "confidence": 40, "reason": "all_blocked",
                    "latency": FAIL_LATENCY, "tried": tried}
        resolved_ids = {_media_identity(u) for u in resolved_outputs if _media_identity(u)}
        if len(resolved_outputs) >= 2 and len(resolved_ids) < 2:
            return {"status": "dead", "confidence": 0, "reason": "fixed_output",
                    "latency": base.get("latency", FAIL_LATENCY),
                    "tried": tried, "outputs": outputs,
                    "distinct_outputs": len(resolved_ids), "media_verified": False}
        if len(outputs) >= 2:
            identities = {_media_identity(o["url"]) for o in outputs if _media_identity(o["url"])}
            if len(identities) < 2:
                return {"status": "dead", "confidence": 0, "reason": "fixed_output",
                        "latency": base.get("latency", FAIL_LATENCY),
                        "tried": tried, "outputs": outputs, "distinct_outputs": len(identities),
                        "media_verified": True}
            return {"status": "alive", "confidence": 100, "reason": "json_ok",
                    "latency": base.get("latency", FAIL_LATENCY),
                    "sample": outputs[0]["sample"], "resolved_url": outputs[0]["url"],
                    "platform": outputs[0]["platform"], "http_status": 200,
                    "tried": tried, "outputs": outputs, "distinct_outputs": len(identities),
                    "media_verified": True}
        if len(outputs) == 1:
            return {"status": "unverified", "confidence": 60,
                    "reason": "insufficient_samples", "latency": base.get("latency", FAIL_LATENCY),
                    "sample": outputs[0]["sample"], "resolved_url": outputs[0]["url"],
                    "tried": tried, "outputs": outputs, "distinct_outputs": 1,
                    "media_verified": True}
        last_reason = next((str(t.get("reason")) for t in reversed(tried)
                            if t.get("reason")), "sample_not_parseable")
        kinds = [str(t.get("kind") or "") for t in tried]
        if kinds and all(k in ("timeout", "refused", "network", "other", "dns")
                         for k in kinds):
            return {"status": "dead", "confidence": 0,
                    "reason": kinds[-1] or "network_failed",
                    "latency": base.get("latency", FAIL_LATENCY), "tried": tried}
        return {"status": "unverified", "confidence": 60,
                "reason": last_reason, "latency": base.get("latency", FAIL_LATENCY),
                "tried": tried, "sample": samples[0][1]}


    def _probe_single_parse(self, item: ParseItem) -> ParseItem:
        if item.additional is None:
            item.additional = {}
        typ = _as_type(item.type)
        item.additional.update({
            "latency": FAIL_LATENCY,
            "parse_status": "dead",
            "parse_confidence": 0,
            "parse_type": typ,
            "parse_http_status": 0,
            "parse_error": "",
        })
        base = self._base_probe(item)
        item.additional["parse_http_status"] = base.get("http_status", 0)
        item.additional["latency"] = base.get("latency", FAIL_LATENCY)
        if base.get("status") == "dead":
            # 这里只剩 type0 的确定性网络失败与所有类型的 DNS/SSL/no_url；
            # type1/2/3 的 timeout/refused 已在 _base_probe 降级，会继续带样本验证。
            item.additional["parse_status"] = "dead"
            item.additional["parse_confidence"] = 0
            item.additional["parse_error"] = base.get("reason", "request_failed")
            log_debug(f"解析器死链 name={item.name} reason={base.get('reason')}")
            return item

        final = self._functional_probe(item, base)
        # 功能验证失败时，如果不是确定性网络死链，保留基础可达性状态；
        # fixed_output/no_video 是功能层面已确认不可用，不能被 base 可达性覆盖。
        deterministic_dead = final.get("reason") in (
            "fixed_output", "no_video", "html_body", "media_html", "m3u8_no_header",
            "timeout", "refused", "network", "other", "dns", "network_failed",
        )
        if final.get("status") == "dead" and base.get("status") in ("unverified", "blocked") \
                and not deterministic_dead:
            final = base
            final["reason"] = final.get("reason", "base_reachable")
        item.additional.update({
            "parse_status": final.get("status", "unverified"),
            "parse_confidence": final.get("confidence", 60),
            "parse_error": final.get("reason", ""),
            "parse_sample": final.get("sample", ""),
            "parse_resolved_url": final.get("resolved_url", ""),
            "parse_platform": final.get("platform", ""),
            "parse_browser_status": final.get("browser_status", ""),
            "parse_media_verified": bool(final.get("media_verified")),
            "parse_distinct_outputs": int(final.get("distinct_outputs") or 0),
            "parse_tested": len(final.get("tried") or []),
            "parse_verified_count": len(final.get("outputs") or []),
            "parse_partial": bool(
                final.get("status") == "unverified"
                and len(final.get("outputs") or []) > 0
            ),
        })
        if final.get("latency") not in (None, FAIL_LATENCY):
            item.additional["latency"] = final.get("latency")
        if final.get("tried"):
            item.additional["parse_tried"] = final.get("tried")
        item.additional["parse_browser_video_ok"] = any(
            bool(t.get("video_ok")) for t in (final.get("tried") or []) if isinstance(t, dict)
        )
        item.additional["parse_browser_video_count"] = max(
            (int(t.get("video_count") or 0) for t in (final.get("tried") or []) if isinstance(t, dict)),
            default=0,
        )
        item.additional["parse_browser_codec_h264"] = any(
            bool(t.get("codec_h264")) for t in (final.get("tried") or []) if isinstance(t, dict)
        )
        item.additional["parse_browser_codec_hls"] = any(
            bool(t.get("codec_hls")) for t in (final.get("tried") or []) if isinstance(t, dict)
        )
        if not self.keep_unverified and item.additional["parse_status"] != "alive":
            item.additional["parse_status"] = "dead"
            item.additional["parse_confidence"] = 0
        if self.strict and item.additional["parse_status"] != "alive":
            item.additional["parse_status"] = "dead"
            item.additional["parse_confidence"] = 0
        return item

    def _probe_with_deadline(self, item: ParseItem) -> ParseItem:
        """在守护线程里跑单条探测，超时后放弃结果。

        递归/浏览器/requests 底层都可能卡在无法中断的 C 调用里；只靠
        ThreadPoolExecutor 的 future 超时不够，因为 executor 的 worker 不是守护线程，
        ``with ThreadPoolExecutor`` 退出时仍会 join 卡住的 worker。这里把每条任务的
        真实执行放到 daemon 线程，调用方最多等 item_timeout，保证本轮一定能收尾。
        """
        box: Dict[str, Any] = {}
        # 超时后原线程可能还在写 item.additional；给真实执行用副本，避免
        # 已经返回并参与排序的 item 事后被改状态。
        inner_item = copy.deepcopy(item)

        def _runner() -> None:
            try:
                box["item"] = self._probe_single_parse(inner_item)
            except BaseException as exc:  # noqa: BLE001
                box["error"] = f"{type(exc).__name__}: {exc}"

        worker = threading.Thread(
            target=_runner, name="parse-probe-item", daemon=True)
        worker.start()
        worker.join(self.item_timeout)
        if worker.is_alive():
            log_info(
                f"[ParseProbe] 单条超时放弃 {self.item_timeout:.0f}s "
                f"name={item.name} url={(item.url or '')[:80]}"
            )
            if item.additional is None:
                item.additional = {}
            item.additional.update({
                "latency": FAIL_LATENCY,
                "parse_status": "unverified",
                "parse_confidence": 60,
                "parse_error": "probe_timeout",
                "parse_http_status": int(item.additional.get("parse_http_status") or 0),
                "parse_tested": 0,
            })
            return item
        if "item" in box:
            return box["item"]
        if item.additional is None:
            item.additional = {}
        item.additional.update({
            "latency": FAIL_LATENCY,
            "parse_status": "unverified",
            "parse_confidence": 60,
            "parse_error": str(box.get("error") or "probe_error")[:120],
        })
        return item

    def run(self, item_list: List[ParseItem]) -> List[ParseItem]:
        total = len(item_list)
        valid_items: List[ParseItem] = []
        if not total:
            log_info("解析器探测完成：输入总数=0，存活有效=0")
            return valid_items

        stats: Dict[str, int] = {"alive": 0, "unverified": 0, "blocked": 0, "dead": 0}
        reasons: Dict[str, int] = {}
        done = 0
        lock = threading.Lock()
        t0 = time.perf_counter()
        last_activity = [t0]
        running: Dict[int, Tuple[str, str, float]] = {}

        def _work(item: ParseItem) -> ParseItem:
            nonlocal done
            t_item = time.perf_counter()
            with lock:
                running[id(item)] = (item.name or "", item.url or "", t_item)
            try:
                res = self._probe_with_deadline(item)
            finally:
                with lock:
                    running.pop(id(item), None)
            elapsed = time.perf_counter() - t_item
            if elapsed >= max(8.0, float(self.timeout) * 1.5):
                log_info(f"[ParseProbe] 慢项 {elapsed:.1f}s "
                         f"name={item.name} url={(item.url or '')[:80]} "
                         f"error={res.additional.get('parse_error', '')}")
            kind = res.additional.get("parse_status", "dead")
            reason = str(res.additional.get("parse_error") or "none")[:48]
            with lock:
                stats[kind] = stats.get(kind, 0) + 1
                reasons[reason] = reasons.get(reason, 0) + 1
                done += 1
                last_activity[0] = time.monotonic()
                if done % 20 == 0 or done == total:
                    log_info(f"[ParseProbe] 进度 {done}/{total}：alive={stats['alive']} "
                             f"unverified={stats['unverified']} blocked={stats['blocked']} "
                             f"dead={stats['dead']}")
            return res

        log_info(f"[ParseProbe] 开始探测解析器：共 {total} 条"
                 f"（唯一URL={len({p.url for p in item_list if p.url})}），"
                 f"并发={self.workers}，type0并发={self.type0_workers}，"
                 f"读超时={self.timeout}s，"
                 f"官方样本={sum(len(v) for v in self.samples.values())} 条，"
                 f"保留未验证={self.keep_unverified}，"
                 f"单条上限={self.item_timeout:.0f}s")

        stop_heartbeat = threading.Event()

        def _heartbeat() -> None:
            # ex.map 是按输入顺序取结果；某条卡住时，后面已完成的项仍会让 done
            # 增长。这里只在整轮没有新完成项时提示“仍在收尾”，避免用户看到
            # 140/155 后长时间无输出而以为进程死了。
            while not stop_heartbeat.wait(8.0):
                with lock:
                    finished = done
                    idle = time.monotonic() - last_activity[0]
                    oldest = sorted(running.values(), key=lambda x: x[2])[:3]
                if finished >= total:
                    return
                if idle >= 7.5:
                    slow_names = "；".join(
                        f"{name}({(time.monotonic() - start):.0f}s) "
                        f"{(url or '')[:60]}"
                        for name, url, start in oldest
                    )
                    log_info(
                        f"[ParseProbe] 收尾中：已完成 {finished}/{total}，"
                        f"剩余 {total - finished} 条仍在执行，"
                        f"单条硬上限 {self.item_timeout:.0f}s"
                        + (f"；最久未返回：{slow_names}" if slow_names else "")
                    )

        heartbeat = threading.Thread(
            target=_heartbeat, name="parse-probe-heartbeat", daemon=True)
        heartbeat.start()
        def _run_batch(batch: List[ParseItem], max_workers: int) -> None:
            if not batch:
                return
            with ThreadPoolExecutor(max_workers=max_workers) as ex:
                for res_item in ex.map(_work, batch):
                    status = res_item.additional.get("parse_status", "dead")
                    if status in _KEEP_STATUS:
                        valid_items.append(res_item)

        try:
            # type0 单独限流：它每条要占两次浏览器调用，和 type1/2/3 混跑时
            # 10 个解析线程会瞬间把 browser_sniff_workers=3 的池打满，产生 browser_busy。
            # 先跑 HTTP 类，再跑浏览器类，既隔离资源又保持整体吞吐。
            type0_items = [x for x in item_list if _as_type(x.type) == 0]
            http_items = [x for x in item_list if _as_type(x.type) != 0]
            _run_batch(http_items, self.workers)
            _run_batch(type0_items, min(self.type0_workers, self.workers))
        finally:
            stop_heartbeat.set()

        priority = {"alive": 0, "unverified": 1, "blocked": 2}
        valid_items.sort(key=lambda x: (
            priority.get(x.additional.get("parse_status"), 3),
            x.additional.get("latency", FAIL_LATENCY),
        ))
        log_info(f"解析器探测完成：输入总数={total}，保留={len(valid_items)}，"
                 f"alive={stats['alive']} unverified={stats['unverified']} "
                 f"blocked={stats['blocked']} dead={stats['dead']}，"
                 f"耗时={time.perf_counter() - t0:.1f}s")
        top = sorted(reasons.items(), key=lambda x: -x[1])[:6]
        if top:
            log_info("解析器失败原因 TOP: " + "; ".join(f"{k}({v})" for k, v in top))
        return valid_items
