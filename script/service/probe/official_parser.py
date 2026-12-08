"""官方平台播放页解析器：按 parses 的 ext.flag 匹配平台并调用对应解析器。

用途：
- VideoProbe / FourKProbe 遇到 iqiyi / qq / youku / mgtv / bilibili 等官方播放页时，
  不再直接对这些页面做通用正则嗅探，而是优先匹配 parses 中 flag 对应平台的解析器；
- 解析器返回的直链（或解析接口返回的 JSON/纯文本地址）再交给 ffprobe 测速。

设计边界：
- 这里只负责“官方页 → 解析器 → 真实地址”；
- 非官方页仍由 VideoProbe 的通用页面嗅探处理；
- 不修改 TVBox parses 输出，不把内部字段写进订阅 JSON。
"""
from __future__ import annotations

import re
import threading
from typing import Any, Dict, Iterable, List, Optional
from urllib.parse import unquote, urlparse

import requests

from script.model.parse_model import ParseItem
from script.service.probe.parse_probe import (
    _as_type,
    _build_test_url,
    _ext_dict,
    _headers_for,
    _validate_parse_body,
)
from script.service.probe.parse_samples import normalize_platforms, platform_for_url
from script.utils.log_helper import log_debug
from script.utils.url_safety import is_private_host, normalize_url

_MEDIA_HINT_RE = re.compile(r"(m3u8|mp4|flv|\.ts\b)", re.I)
_BODY_LIMIT = 256 * 1024
_STATUS_RANK = {"alive": 0, "unverified": 1, "blocked": 2, "dead": 3}
_IPV4_SHAPE_RE = re.compile(r"^\d{1,4}(?:\.\d{1,4}){3}$")


def _is_plausible_resolved_url(url: str) -> bool:
    """拒绝解析器常见的脏返回：非法 IPv4（如 1125.208.x.x）和“到期”占位页。"""
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").strip()
    except Exception:
        return False
    if not host:
        return False
    if _IPV4_SHAPE_RE.match(host):
        parts = host.split(".")
        if any(not p.isdigit() or int(p) > 255 for p in parts):
            return False
    path = unquote(parsed.path or "")
    if "到期" in path or "expired" in path.lower():
        return False
    return True


def _parser_flags(parser: ParseItem) -> List[str]:
    ext = _ext_dict(parser) if parser else {}
    raw = ext.get("flag") if "flag" in ext else ext.get("flags")
    return normalize_platforms(raw)


def _parser_name(parser: ParseItem) -> str:
    return str(getattr(parser, "name", "") or getattr(parser, "url", "") or "parser")[:80]


def declared_platform_parsers(parses: Iterable[ParseItem]) -> List[ParseItem]:
    """从全量 parses 里挑出"声明了平台 flag 且可请求"的解析器，供官方页兜底解析。

    为什么需要：confirmed（alive / verified_single）池里通常只有零星几个平台，
    而 iqiyi / youku / mgtv / bilibili 的播放页必须靠 flag 匹配的解析器，
    confirmed 里没有就永远只能记 unverified。这一层只回答"能不能解析出直链"，
    不参与可用性评级。
    """
    out: List[ParseItem] = []
    seen = set()
    for p in (parses or []):
        if not isinstance(p, ParseItem):
            continue
        if not _parser_flags(p):
            continue
        if _as_type(getattr(p, "type", 1)) == 0:
            continue
        if not normalize_url(getattr(p, "url", "") or ""):
            continue
        key = (str(getattr(p, "name", "") or ""), normalize_url(getattr(p, "url", "") or ""))
        if key in seen:
            continue
        seen.add(key)
        out.append(p)
    return out


class OfficialParserResolver:
    """按官方平台 flag 选择 parses 解析器并解析播放页。"""

    def __init__(self, parsers: Optional[Iterable[ParseItem]] = None,
                 timeout: float = 6.0, browser_sniffer=None,
                 browser_timeout: float = 10.0, max_parsers: int = 4):
        self.timeout = max(1.0, min(float(timeout), 8.0))
        self.browser_timeout = max(2.0, float(browser_timeout))
        self.max_parsers = max(1, int(max_parsers))
        self.browser = browser_sniffer
        self._lock = threading.RLock()
        self._parsers: List[ParseItem] = []
        # 声明型解析器池：带 ext.flag（平台声明）但尚未通过 ParseProbe 验活。
        # 只用于"官方页能不能解析出直链"这一件事，解析成功不升级为可用源（见 script_probe._mark）。
        self._declared: List[ParseItem] = []
        self._cache: Dict[str, Dict[str, Any]] = {}
        self._local = threading.local()
        self.set_parsers(parsers or [])

    @property
    def available(self) -> bool:
        with self._lock:
            return bool(self._parsers or self._declared)

    def set_parsers(self, parsers: Iterable[ParseItem],
                    declared: Optional[Iterable[ParseItem]] = None) -> None:
        """替换解析器列表；清空缓存，避免旧解析器结论影响本轮。

        declared 是"平台声明型"候选：官方平台源（iqiyi/youku/mgtv/bili）在
        confirmed 池里通常一个都没有，不补这一层的话这些源永远停在 unverified。
        """
        confirmed = [p for p in (parsers or []) if isinstance(p, ParseItem)]
        confirmed_ids = {id(p) for p in confirmed}
        extra: List[ParseItem] = []
        seen_urls = set()
        for p in (declared or []):
            if not isinstance(p, ParseItem) or id(p) in confirmed_ids:
                continue
            key = (str(getattr(p, "name", "") or ""), normalize_url(getattr(p, "url", "") or ""))
            if key in seen_urls:
                continue
            seen_urls.add(key)
            extra.append(p)
        with self._lock:
            self._parsers = confirmed
            self._declared = extra
            self._cache.clear()

    def _is_confirmed(self, parser: ParseItem) -> bool:
        with self._lock:
            return any(parser is p for p in self._parsers)

    def platform_for(self, url: str) -> str:
        return platform_for_url(str(url or ""))

    def _candidates(self, platform: str) -> List[ParseItem]:
        with self._lock:
            out = []
            for p in self._parsers:
                if platform not in _parser_flags(p):
                    continue
                # type=1/2/3 是可以直接请求的解析接口；type=0 是无 URL 的内置嗅探器，
                # 只有显式给了 URL 时才能用浏览器试。
                if _as_type(getattr(p, "type", 1)) != 0 and not normalize_url(getattr(p, "url", "")):
                    continue
                out.append(p)
            out.sort(key=lambda p: (
                _STATUS_RANK.get(str(getattr(p, "status", None)
                                     or (getattr(p, "additional", {}) or {}).get("parse_status")
                                     or ""), 4),
                0 if _as_type(getattr(p, "type", 1)) != 0 else 1,
                len(str(getattr(p, "url", "") or "")),
            ))
            # 声明型池排在 confirmed 之后：先试验过活的，再用"声明过该平台"的兜底
            seen = {id(p) for p in out}
            extra = []
            for p in self._declared:
                if id(p) in seen or platform not in _parser_flags(p):
                    continue
                if _as_type(getattr(p, "type", 1)) == 0:
                    continue
                if not normalize_url(getattr(p, "url", "")):
                    continue
                extra.append(p)
            extra.sort(key=lambda p: len(str(getattr(p, "url", "") or "")))
            return (out + extra)[:self.max_parsers]

    def _session(self) -> requests.Session:
        session = getattr(self._local, "session", None)
        if session is None:
            # 统一走 create_http_session：固定 UA/连接池/超时口径，且不复用外部裸 Session
            try:
                from script.utils.http_client import create_http_session
                session = create_http_session(retries=0, pool_size=8)
            except Exception:  # noqa: BLE001
                session = requests.Session()
            self._local.session = session
        return session

    def _call_parser(self, parser: ParseItem, page_url: str,
                     timeout: Optional[float] = None) -> Dict[str, Any]:
        """调用单个解析器；返回 ok/url/reason。"""
        parser_url = normalize_url(getattr(parser, "url", ""))
        if not parser_url:
            return {"ok": False, "reason": "parser_no_url"}
        if is_private_host(parser_url, resolve_dns=True):
            return {"ok": False, "reason": "parser_private"}
        typ = _as_type(getattr(parser, "type", 1))
        test_url = _build_test_url(parser_url, page_url)
        effective_timeout = max(1.0, float(timeout if timeout is not None else self.timeout))

        if typ == 0:
            # type=0 是 WebView/内置嗅探器；没有真实可请求的解析接口，只能让浏览器试。
            if not getattr(self.browser, "available", False):
                return {"ok": False, "reason": "type0_no_browser"}
            try:
                got = self.browser.sniff(test_url, referer=page_url, timeout=self.browser_timeout)
            except Exception as exc:  # noqa: BLE001
                return {"ok": False, "reason": f"browser:{type(exc).__name__}"}
            return ({"ok": True, "url": got["url"], "reason": "browser_media"}
                    if got.get("url") else {"ok": False, "reason": got.get("status") or "browser_no_media"})

        headers = _headers_for(parser)
        try:
            resp = self._session().get(
                test_url, headers=headers,
                timeout=(4, effective_timeout), allow_redirects=True, verify=False,
                stream=True,
            )
            body = resp.raw.read(_BODY_LIMIT, decode_content=True) or b""
            ctype = (resp.headers.get("content-type") or "").lower()
            status = resp.status_code
            resp.close()
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "reason": f"request:{type(exc).__name__}"}

        if status in (401, 403, 429):
            return {"ok": False, "reason": f"http_{status}"}
        if not (200 <= status < 300):
            return {"ok": False, "reason": f"http_{status}"}

        ok, resolved, reason = _validate_parse_body(
            body.decode("utf-8", "ignore"), ctype,
        )
        if not ok or not resolved:
            return {"ok": False, "reason": reason or "no_url"}

        url = normalize_url(resolved)
        if not url or not _is_plausible_resolved_url(url) or is_private_host(url, resolve_dns=True):
            return {"ok": False, "reason": "resolved_private_or_invalid"}
        # 解析器理论上返回直链；若返回的是网页，交给上层浏览器再抓一次。
        if not _MEDIA_HINT_RE.search(url):
            if getattr(self.browser, "available", False):
                try:
                    got = self.browser.sniff(url, referer=page_url, timeout=self.browser_timeout)
                except Exception:  # noqa: BLE001
                    got = {}
                if got.get("url"):
                    return {"ok": True, "url": got["url"], "reason": "parser_page_browser"}
        return {"ok": True, "url": url, "reason": reason or "ok"}

    def _generic_candidates(self, limit: int = 2) -> List[ParseItem]:
        """任意页可用的通用解析器：不再要求 platform flag 匹配。

        很多 parse/jx 源使用自建站/短链页，页面 URL 不属于任何官方平台；
        只按 flag 匹配会直接落到 not_official。这里按解析器状态排序后取前 N 个，
        用于官方平台未命中时的受控回退。
        """
        with self._lock:
            out = []
            for p in self._parsers:
                if _as_type(getattr(p, "type", 1)) == 0:
                    continue
                if not normalize_url(getattr(p, "url", "")):
                    continue
                out.append(p)
            out.sort(key=lambda p: (
                _STATUS_RANK.get(str(getattr(p, "status", None)
                                     or (getattr(p, "additional", {}) or {}).get("parse_status")
                                     or ""), 4),
                len(str(getattr(p, "url", "") or "")),
            ))
            limit_n = max(1, int(limit))
            picked = out[:limit_n]
            if len(picked) < limit_n:
                seen = {id(p) for p in picked}
                for p in self._declared:
                    if len(picked) >= limit_n:
                        break
                    if id(p) in seen or _as_type(getattr(p, "type", 1)) == 0:
                        continue
                    if not normalize_url(getattr(p, "url", "")):
                        continue
                    picked.append(p)
            return picked

    def resolve_generic(self, page_url: str, timeout: Optional[float] = None,
                        limit: int = 2) -> Dict[str, Any]:
        """非官方页 → 通用解析器回退；结果按 page|generic 独立缓存。"""
        page = normalize_url(page_url)
        if not page or not page.lower().startswith(("http://", "https://")):
            return {"ok": False, "url": "", "reason": "page_not_http",
                    "platform": "generic", "tried": []}
        if is_private_host(page, resolve_dns=True):
            return {"ok": False, "url": "", "reason": "page_private",
                    "platform": "generic", "tried": []}
        cache_key = f"generic|{page}"
        with self._lock:
            hit = self._cache.get(cache_key)
            if hit is not None:
                return hit
            candidates = self._generic_candidates(limit)
        if not candidates:
            result = {"ok": False, "url": "", "reason": "no_generic_parser",
                      "platform": "generic", "tried": []}
            with self._lock:
                self._cache[cache_key] = result
            return result

        effective_timeout = max(1.0, min(float(timeout), 8.0)) if timeout is not None else self.timeout
        tried: List[Dict[str, Any]] = []
        for parser in candidates:
            got = self._call_parser(parser, page, timeout=effective_timeout)
            tried.append({
                "name": _parser_name(parser),
                "type": _as_type(getattr(parser, "type", 1)),
                "ok": bool(got.get("ok")),
                "reason": got.get("reason", ""),
            })
            if got.get("ok") and got.get("url"):
                result = {
                    "ok": True, "url": got["url"], "reason": got.get("reason", ""),
                    "platform": "generic", "parser": _parser_name(parser),
                    "confirmed": self._is_confirmed(parser),
                    "tried": tried,
                }
                with self._lock:
                    self._cache[cache_key] = result
                log_debug(f"[GenericParser] 解析成功 parser={result['parser']} "
                          f"url={page[:80]} → {result['url'][:100]}")
                return result
        result = {"ok": False, "url": "", "reason": "all_generic_parser_failed",
                  "platform": "generic", "tried": tried}
        with self._lock:
            self._cache[cache_key] = result
        log_debug(f"[GenericParser] 解析失败 tried={len(tried)} url={page[:80]}")
        return result

    def resolve_any(self, page_url: str, timeout: Optional[float] = None,
                    generic_limit: int = 2) -> Dict[str, Any]:
        """官方平台优先，失败/非官方页再走通用解析器。"""
        official = self.resolve(page_url, timeout=timeout)
        if official.get("ok"):
            return official
        # 页面本身非法/私网时不必再试通用解析器；官方平台无专用 parser 或全部失败时
        # 仍允许通用 parser 尝试，否则自建播放页/小众平台会永远停在 no_parser。
        if official.get("reason") in ("page_not_http", "page_private"):
            return official
        generic = self.resolve_generic(page_url, timeout=timeout, limit=generic_limit)
        if generic.get("ok"):
            return generic
        # 保留官方尝试链，便于报告里看到为什么没命中
        official["generic_tried"] = generic.get("tried", [])
        official["generic_reason"] = generic.get("reason", "")
        return official

    def resolve(self, page_url: str, timeout: Optional[float] = None) -> Dict[str, Any]:
        """官方播放页 → 真实地址。

        返回 {ok, url, platform, parser, reason, tried}；非官方页返回 not_official。
        """
        page = normalize_url(page_url)
        if not page or not page.lower().startswith(("http://", "https://")):
            return {"ok": False, "url": "", "reason": "page_not_http", "platform": "", "tried": []}
        platform = self.platform_for(page)
        if not platform:
            return {"ok": False, "url": "", "reason": "not_official", "platform": "", "tried": []}
        if is_private_host(page, resolve_dns=True):
            return {"ok": False, "url": "", "reason": "page_private", "platform": platform, "tried": []}

        with self._lock:
            hit = self._cache.get(page)
            if hit is not None:
                return hit
            candidates = self._candidates(platform)
        if not candidates:
            result = {"ok": False, "url": "", "reason": "no_parser_for_platform",
                      "platform": platform, "tried": []}
            with self._lock:
                self._cache[page] = result
            return result

        if timeout is not None:
            effective_timeout = max(1.0, min(float(timeout), 8.0))
        else:
            effective_timeout = self.timeout
        tried: List[Dict[str, Any]] = []
        for parser in candidates:
            got = self._call_parser(parser, page, timeout=effective_timeout)
            tried.append({
                "name": _parser_name(parser),
                "type": _as_type(getattr(parser, "type", 1)),
                "ok": bool(got.get("ok")),
                "reason": got.get("reason", ""),
            })
            if got.get("ok") and got.get("url"):
                result = {
                    "ok": True, "url": got["url"], "reason": got.get("reason", ""),
                    "platform": platform, "parser": _parser_name(parser),
                    "confirmed": self._is_confirmed(parser),
                    "tried": tried,
                }
                with self._lock:
                    self._cache[page] = result
                log_debug(f"[OfficialParser] {platform} 解析成功 parser={result['parser']} "
                          f"url={page[:80]} → {result['url'][:100]}")
                return result

        result = {"ok": False, "url": "", "reason": "all_parser_failed",
                  "platform": platform, "tried": tried}
        with self._lock:
            self._cache[page] = result
        log_debug(f"[OfficialParser] {platform} 解析失败 tried={len(tried)} url={page[:80]}")
        return result
