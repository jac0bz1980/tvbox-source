"""第三层：视频直链测速（VideoProbe）。

职责边界（三层探测架构）：
- L1 网络可达性（UrlProbe / CMS T4 连通）：唯一可剔除站点的一层；
- L2 爬虫函数调用返回数据深测（CmsProbe / ScriptProbe / JarProbe）：只打标；
- L3 视频直链测速（本模块）：**只打标、不剔除**，结果写 additional，供导出时按条件过滤。

素材来源（统一约定，避免各探针重复实现）：
- additional["play_url"]   —— 探针拿到的真实媒体地址（py/js 由 pipeline 从 play 返回解析，
                              cms 取 detail 播放样本，t4 直接取直链）；
- additional["play_lines"] —— [{"flag","url"}] 线路列表，取每条线路第一集；
- additional["sniff_url"]  —— 拿不到直链但拿到网页地址时用于嗅探（parse/jx=1 场景）。

开关：统一用 [probe] open_speed_test；[probe] video_only_cms=true 时只测 probe_kind=cms，
其余有素材的站点直接标 skipped（导出视为“未测速放行”，不会因此删站）。
ffprobe 不可用时本轮全部标 ffprobe_missing。
"""

from __future__ import annotations

import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, List, Optional
from urllib.parse import urlparse

import requests

from script.utils.log_helper import log_info, log_warn
from script.utils.url_safety import (
    is_private_host as _url_is_private_host,
    normalize_url,
)
from script.service.probe import ffprobe_helper
from script.service.probe import score
from script.service.probe.sample_hub import get_hub
from script.service.probe.ffprobe_helper import ffprobe_measure_speed, judge_speed

# 页面里常见的播放地址形态：m3u8 / mp4 / flv；只做正则粗嗅探，不做完整解析
_MEDIA_RE = re.compile(
    r"""https?://[^\s"'<>\\]+?(?:\.m3u8|\.mp4|\.flv)(?:\?[^\s"'<>\\]*)?""",
    re.IGNORECASE,
)
_QUOTED_URL_RE = re.compile(r"""["'](https?://[^"'<>\\]+)["']""", re.IGNORECASE)
_MEDIA_HINT_RE = re.compile(r"(m3u8|mp4|flv|playlist|\.ts\b)", re.IGNORECASE)
_PAGE_PATH_RE = re.compile(
    r"(?:\.html?|\.asp|\.aspx|\.jsp)$|/play(?:[/_.]|$)|/vodplay|/vplay", re.IGNORECASE)
_PAGE_QUERY_RE = re.compile(r"(^|&)(url|play|vurl|vid|id)=https?%3A|(^|&)(url|play|vurl)=",
                            re.IGNORECASE)
_JSON_ESCAPED_RE = re.compile(r"""https?:\\?/\\?/[^\s"'<>]+""", re.IGNORECASE)
_IFRAME_RE = re.compile(r"""<iframe[^>]+src=["']([^"']+)["']""", re.IGNORECASE)
_PLAYER_RE = re.compile(r"(?:player_aaaa|player_\w+)\s*=\s*(\{.*?\})\s*;?\s*(?:</script>|$)", re.S)
_MEDIA_RANK = ((".m3u8", 4), (".mp4", 3), (".flv", 2), (".ts", 1), (".mkv", 1))


def _media_score(url: str) -> int:
    """候选择优：m3u8 > mp4 > flv > ts，避免抓到页面里的 ts 分片或占位 mp4。"""
    low = (url or "").lower().split("#")[0]
    for ext, rank in _MEDIA_RANK:
        if ext in low:
            return rank
    return 1 if _MEDIA_HINT_RE.search(urlparse(low).query) else 0


def _looks_like_media(url: str) -> bool:
    """直链判定：path 带媒体后缀，或 query 里显式带 m3u8/mp4 之类。

    但 `player.html?url=...m3u8` / `play.php?url=...` 是播放页，不能因为 query
    里有 m3u8 就跳过 parser/嗅探直接交给 ffprobe。
    """
    if not isinstance(url, str) or not url.lower().startswith(("http://", "https://")):
        return False
    low = url.lower().split("#")[0]
    parsed = urlparse(low)
    path = parsed.path
    query = parsed.query
    if _PAGE_QUERY_RE.search(query):
        return False
    if path.endswith((".html", ".htm", ".asp", ".aspx", ".jsp")):
        return False
    if path.endswith((".m3u8", ".mp4", ".flv", ".ts", ".mkv")):
        return True
    # pan1.php?token=...m3u8 这类 token 入口继续按媒体处理；普通 .php 页面不算。
    if path.endswith((".php", ".jsp")) and not _MEDIA_HINT_RE.search(query):
        return False
    return bool(_MEDIA_HINT_RE.search(query))


def _looks_like_page(url: str) -> bool:
    """明显是网页（播放页/详情页），嗅探失败时不要再拿它去跑 ffprobe。"""
    if not isinstance(url, str):
        return False
    low = url.lower().split("#")[0]
    parsed = urlparse(low)
    if _PAGE_PATH_RE.search(parsed.path or "") or _PAGE_QUERY_RE.search(parsed.query or ""):
        return True
    # .php 既可能是页面，也可能是 pan1.php?token=...m3u8 这种媒体入口。
    if (parsed.path or "").endswith((".php", ".jsp")):
        return not _MEDIA_HINT_RE.search(parsed.query or "")
    return False


def _is_private_host(url: str) -> bool:
    # 字面 IP / localhost / DNS 解析到私网统一拦截
    return _url_is_private_host(url, resolve_dns=True)


def _norm_candidate(raw: str, base: str) -> str:
    """统一处理转义/相对地址：`https:\\/\\/...`、`//host/x.m3u8`、`/x.m3u8`。"""
    cand = normalize_url(raw, base=base)
    return cand if cand and not _is_private_host(cand) else ""


def _decode_mac_url(raw: str, encrypt: int) -> str:
    """MacPlayer `player_aaaa` 的 url 解码（只做可确定的部分）。

    encrypt=1：escape/unescape（最多两层）；encrypt=2：常见 base64 变体；
    其它情况只在原文是 http 或百分号编码时兜底。解不出来就返回空串，不猜。
    """
    import base64
    from urllib.parse import unquote

    raw = (raw or "").strip()
    if raw.startswith(("http://", "https://")):
        return raw
    if encrypt == 1:
        for _ in range(2):
            raw = unquote(raw)
            if raw.startswith(("http://", "https://")):
                return raw
        return ""
    if encrypt == 2:
        try:
            pad = "=" * (-len(raw) % 4)
            for decoder in (base64.b64decode, base64.urlsafe_b64decode):
                try:
                    text = decoder(raw + pad).decode("utf-8", "ignore").strip()
                except Exception:  # noqa: BLE001
                    continue
                text = unquote(text)
                if text.startswith(("http://", "https://")):
                    return text
        except Exception:  # noqa: BLE001
            pass
        return ""
    if "%3A%2F%2F" in raw.upper():
        text = unquote(raw)
        return text if text.startswith(("http://", "https://")) else ""
    return ""


def _slice_json_object(text: str, start: int) -> str:
    """从 start 处的 `{` 起按括号配对截取完整 JSON（跳过字符串内的括号）。"""
    depth, in_str, esc = 0, False, False
    for i in range(start, min(len(text), start + 8192)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start:i + 1]
    return ""


def _extract_player_candidate(text: str) -> str:
    """从 `var player_aaaa={...}` 里取 url（含 encrypt=1/2 的解码）。"""
    match = _PLAYER_RE.search(text or "")
    if not match:
        return ""
    brace = text.find("{", match.start())
    blob = _slice_json_object(text, brace) if brace >= 0 else ""
    if not blob:
        blob = match.group(1).strip()
    doc = None
    try:
        import json5
        doc = json5.loads(blob)
    except Exception:  # noqa: BLE001
        try:
            import json
            doc = json.loads(blob)
        except Exception:  # noqa: BLE001
            doc = None
    if not isinstance(doc, dict):
        return ""
    try:
        encrypt = int(doc.get("encrypt") or 0)
    except (TypeError, ValueError):
        encrypt = 0
    for key in ("url", "url_next"):
        got = _decode_mac_url(str(doc.get(key) or ""), encrypt)
        if got and _media_score(got) >= 1:
            return got
    return ""


def _pick_media_from_text(text: str, base: str) -> str:
    """从一页文本里挑分数最高的媒体地址（m3u8 > mp4 > flv > ts）。"""
    found: List[str] = []
    hit = _MEDIA_RE.search(text or "")
    if hit:
        found.append(_norm_candidate(hit.group(0), base))
    for raw in _JSON_ESCAPED_RE.findall(text or "")[:300]:
        found.append(_norm_candidate(raw, base))
    for raw in _QUOTED_URL_RE.findall(text or "")[:300]:
        found.append(_norm_candidate(raw, base))
    player = _extract_player_candidate(text)
    if player:
        found.append(player)
    scored = [( _media_score(u), u) for u in found if u and _media_score(u)]
    if not scored:
        return ""
    scored.sort(key=lambda x: -x[0])
    return scored[0][1]


def _extract_iframes(text: str, base: str) -> List[str]:
    """页面里的 iframe（播放器套娃最常见的一层），最多返回 3 个。"""
    out = []
    for raw in _IFRAME_RE.findall(text or "")[:10]:
        cand = _norm_candidate(raw, base)
        if cand and not _is_private_host(cand) and not _looks_like_media(cand):
            out.append(cand)
        if len(out) >= 3:
            break
    return out


def _fetch_page(session: requests.Session, url: str, timeout: float, referer: str = "") -> str:
    """取页面正文（最多 2MB），带 Referer 与浏览器 UA；cookie 由 session 自动回放。"""
    headers = {
        "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                       "(KHTML, like Gecko) Chrome/122.0 Safari/537.36"),
        "Accept": "text/html,application/xhtml+xml,application/json,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    if referer:
        headers["Referer"] = referer
    try:
        resp = session.get(url, headers=headers, timeout=(4, timeout),
                           verify=False, allow_redirects=True, stream=True)
        try:
            body = resp.raw.read(2 * 1024 * 1024, decode_content=True) or b""
        finally:
            resp.close()
        return body.decode("utf-8", "ignore")
    except Exception:  # noqa: BLE001
        return ""


def sniff_media_url(page_url: str, timeout: float = 8.0, referer: str = "",
                    stats: Optional[dict] = None, browser_sniffer=None,
                    browser_timeout: float = 10.0) -> str:
    """从播放页/接口页嗅探视频直链（支持 iframe 一跳与 MacPlayer 配置解码）。

    - 第一跳：播放页正文 → 正则/JSON/player_aaaa 候选，取分数最高者；
    - 分数不足（没拿到 m3u8/mp4）且页面有 iframe：再跟进最多 1 个套娃页；
    - 正则失败/只拿到低优先级地址时，可用 Playwright 无头浏览器捕获真实媒体请求；
    - 全程带 Referer + 同一 Session 回放 Cookie；私网地址一律跳过。
    失败返回空串，由上层标记 sniff_failed；stats 用于统计成功率。
    """
    st = stats if isinstance(stats, dict) else {}
    st.setdefault("pages", 0)
    st["attempt"] = 1
    st["hit"] = 0
    if not isinstance(page_url, str) or not page_url.lower().startswith(("http://", "https://")):
        return ""
    if _is_private_host(page_url):
        return ""

    try:
        from script.utils.http_client import get_thread_session
        session = get_thread_session()
    except Exception:  # noqa: BLE001
        session = requests.Session()
    visited, queue, best, best_rank = set(), [(page_url, referer)], "", 0
    for hop in range(2):
        if hop >= len(queue):
            break
        page, ref = queue[hop]
        if page in visited:
            continue
        visited.add(page)
        text = _fetch_page(session, page, timeout, ref or page)
        if not text:
            continue
        st["pages"] += 1
        cand = _pick_media_from_text(text, page)
        rank = _media_score(cand)
        if rank > best_rank:
            best, best_rank = cand, rank
        if best_rank >= 4:      # m3u8 已命中，不再多花一次请求
            break
        if hop == 0:
            for nxt in _extract_iframes(text, page):
                queue.append((nxt, page))
    if best:
        st["hit"] = 1
        st["hit_url"] = best
    st["best_score"] = best_rank

    # 只有正则完全没抓到候选时才启用浏览器；已经拿到 m3u8/mp4/flv 的站点不再重复开页面。
    if best_rank == 0 and browser_sniffer is not None:
        if getattr(browser_sniffer, "available", False):
            got = browser_sniffer.sniff(page_url, referer=referer, timeout=browser_timeout)
            st["browser_status"] = got.get("status", "")
            st["browser_attempt"] = 1
            st["pages"] += int(got.get("pages") or 0)
            if got.get("url"):
                best = got["url"]
                best_rank = max(best_rank, _media_score(best))
                st["source"] = "browser"
                st["hit"] = 1
                st["hit_url"] = best
    return best


class VideoProbe:
    """视频直链测速（第三层）。只打标，不增删站点。"""

    name = "video"

    def __init__(self, ffprobe_timeout: float = 20.0, window_seconds: float = 8.0,
                 min_samples: int = 6, thread_pool: int = 8,
                 open_speed_test: bool = True, speed_min_kbps: float = 300.0,
                 speed_min_ratio: float = 0.8, sample_limit: int = 0,
                 only_cms: bool = True,
                 sniff: bool = True, sniff_timeout: float = 8.0,
                 max_attempts: int = 2, browser_sniffer=None,
                 browser_timeout: float = 10.0, parser_resolver=None):
        self.ffprobe_timeout = float(ffprobe_timeout)
        self.window_seconds = float(window_seconds)
        self.min_samples = max(1, int(min_samples))
        self.thread_pool = max(1, int(thread_pool))
        self.open_speed_test = bool(open_speed_test)
        self.speed_min_kbps = speed_min_kbps if speed_min_kbps > 0 else 300.0
        self.speed_min_ratio = speed_min_ratio
        self.sample_limit = max(0, int(sample_limit))
        self.only_cms = bool(only_cms)
        self.sniff = bool(sniff)
        self.sniff_timeout = float(sniff_timeout)
        self.max_attempts = max(1, int(max_attempts))
        self.browser_sniffer = browser_sniffer
        self.browser_timeout = max(2.0, float(browser_timeout))
        self.parser_resolver = parser_resolver
        # 阶段预算（monotonic deadline）：到点后仍在排队的站点标 budget_skipped，不判死
        self.deadline: Optional[float] = None

    def set_deadline(self, deadline: Optional[float]) -> None:
        self.deadline = deadline

    def _budget_over(self) -> bool:
        return self.deadline is not None and time.monotonic() >= self.deadline

    # ---------------- 素材解析 ----------------
    _KIND_RANK = {"direct": 0, "stream": 0, "html": 1, "parse": 2, "token": 2, "cloud": 4, "p2p": 4}

    @classmethod
    def _raw_candidates(cls, extra: dict) -> List[str]:
        """收集站点所有可用播放素材（归一化、去私网、按可测类型排序）。

        play_lines 只取每条线路第一集；play_candidates_all 是 CMS 完整线路池。
        先测 direct/html，避免前 3 条都是网盘/P2P/解析页时漏掉真正的 m3u8。
        """
        cands: List[str] = []

        def _add(value: Any) -> None:
            if not isinstance(value, str):
                return
            normalized = normalize_url(value)
            if normalized and not _is_private_host(normalized):
                cands.append(normalized)

        if extra.get("sniffed_url"):
            _add(extra["sniffed_url"])
        for value in (extra.get("play_url"), extra.get("play_page_url"), extra.get("sniff_url")):
            _add(value)
        for line in (extra.get("play_lines") or [])[:8]:
            _add(line.get("url") if isinstance(line, dict) else "")
        for line in (extra.get("play_candidates_all") or [])[:16]:
            if isinstance(line, dict):
                _add(line.get("url") or line.get("play_url"))
            else:
                _add(line)
        unique = list(dict.fromkeys(cands))
        unique.sort(key=lambda u: (
            cls._KIND_RANK.get(score.classify_play_kind(u), 3),
            -_media_score(u),
        ))
        return unique

    @staticmethod
    def _probe_kind(item: Any) -> str:
        """站点探针类型：cms / t4 / py / js / jar 等，由上一阶段写入 additional。"""
        extra = getattr(item, "additional", None) or {}
        return str(extra.get("probe_kind") or "").strip().lower()

    @staticmethod
    def _has_material(extra: dict) -> bool:
        """是否具备视频测速素材（与导出字段保持一致）。"""
        return bool(extra.get("play_url") or extra.get("play_page_url")
                    or extra.get("play_lines") or extra.get("sniff_url"))

    def _is_cms(self, item: Any) -> bool:
        """严格按 probe_kind=cms 判定；T4 即使复用 CMS 模型也不在 CMS 范围内。"""
        return self._probe_kind(item) == "cms"

    def _resolve_candidate(self, page: str, extra: dict):
        """单个候选 → (可测地址, 来源, 失败状态)。"""
        if _looks_like_media(page):
            return page, "play", ""
        # 官方平台页优先走 parses.flag 对应的解析器；VIP/DRM 页不能靠通用正则硬猜。
        if self.parser_resolver is not None and getattr(self.parser_resolver, "available", False):
            platform = self.parser_resolver.platform_for(page)
            if platform:
                got = self.parser_resolver.resolve_any(page, timeout=self.sniff_timeout)
                extra["parser_attempt"] = True
                extra["parser_status"] = got.get("reason", "")
                if got.get("ok") and got.get("url"):
                    extra["parser_resolved_url"] = got["url"]
                    extra["parser_name"] = got.get("parser", "")
                    extra["parser_platform"] = platform
                    return got["url"], "parser", ""
        if not self.sniff:
            return page, "play", ""
        stats: dict = {}
        hub = get_hub()
        got = hub.sniff(page, self.sniff_timeout, stats=stats,
                        browser_sniffer=self.browser_sniffer,
                        browser_timeout=self.browser_timeout)
        if stats.get("cache_hit"):
            extra["sniff_cache_hit"] = True
        extra["sniff_attempt"] = True
        extra["sniff_pages"] = int(extra.get("sniff_pages") or 0) + stats.get("pages", 0)
        if stats.get("browser_attempt"):
            extra["browser_sniff_attempt"] = True
            extra["browser_sniff_status"] = stats.get("browser_status", "")
        if got:
            extra["sniff_hit"] = True
            extra["sniff_source"] = stats.get("source", "regex")
            extra["sniffed_url"] = got
            extra["sniff_from"] = page
            return got, "sniff", ""
        if not _looks_like_page(page):
            # 形如 /live/123 的流端点没有媒体后缀，也不是网页：兜底交给 ffprobe 判
            return page, "play", ""
        return "", "", "sniff_failed"

    @staticmethod
    def _ff_headers(item: Any, page: str) -> dict:
        """给 ffprobe 的请求头：用站点 api 的站点根作 Referer，降低防盗链 403。"""
        api = str(getattr(item, "api", "") or page)
        try:
            parsed = urlparse(api if api.startswith(("http://", "https://")) else page)
            referer = f"{parsed.scheme}://{parsed.netloc}/" if parsed.netloc else ""
        except Exception:  # noqa: BLE001
            referer = ""
        extra = getattr(item, "additional", None) or {}
        play_headers = extra.get("play_headers") if isinstance(extra, dict) else None
        headers = {"Referer": referer} if referer else {}
        if isinstance(play_headers, dict):
            headers.update({str(k): str(v) for k, v in play_headers.items()
                            if str(k).strip() and isinstance(v, (str, int, float, bool))})
        return headers

    # ---------------- 单站任务 ----------------
    def _probe_one(self, item: Any):
        """返回 (item, status)；只改 item.additional，不决定去留。"""
        extra = getattr(item, "additional", None)
        if extra is None:
            return item, "no_additional"
        # 阶段预算到点：排队中的站点直接标跳过，不判死（导出视为未测速放行）
        if self._budget_over():
            extra["speed_status"] = "budget_skipped"
            extra["budget_skipped"] = True
            extra["video_ok"] = False
            return item, "budget_skipped"
        # 每轮先清掉旧测速字段，避免上次 speed_kbps 残留让失败站点继续过阈值。
        for key in list(extra.keys()):
            if key.startswith("speed_") or key == "video_ok":
                extra.pop(key, None)
        cands = self._raw_candidates(extra)
        if not cands:
            # 有播放地址但形态不可直测（token/网盘/解析/P2P）：记 no_media，导出层不因此删站
            if extra.get("media_direct") is False or str(extra.get("play_kind") or "") in (
                    "token", "cloud", "p2p", "parse"):
                extra["speed_status"] = "no_media"
            else:
                extra["speed_status"] = "no_url"
            extra["video_ok"] = False
            return item, extra["speed_status"]

        records, best = [], None
        for page in cands[: self.max_attempts]:
            url, source, status = self._resolve_candidate(page, extra)
            if status:
                records.append({"page": page, "status": status})
                continue
            headers = self._ff_headers(item, page)
            if not url or _is_private_host(url):
                records.append({"url": url, "status": "private_url", "msg": "私网/本地播放地址"})
                continue
            try:
                res = get_hub().measure_speed(
                    url, headers=headers, timeout_total=self.ffprobe_timeout,
                    window_seconds=self.window_seconds, min_samples=self.min_samples,
                )
            except Exception as e:  # noqa: BLE001
                records.append({"url": url, "status": "error", "msg": str(e)[:120]})
                continue
            ok, why = judge_speed(res, min_kbps=self.speed_min_kbps,
                                  min_ratio=self.speed_min_ratio)
            status = "ok" if ok else ("failed" if not res.ok else "below_threshold")
            rec = {
                "url": url, "source": source, "status": status,
                "kbps": round(res.kbps, 1), "ratio": res.ratio,
                "ttfb_ms": res.ttfb_ms, "why": why,
                "sample": res.samples[:8], "bytes": res.bytes_total,
            }
            records.append(rec)
            if best is None or (res.kbps or 0) > (best.get("kbps") or 0):
                best = rec
            if ok:
                break

        extra["speed_tried"] = records
        if best and best.get("url"):
            extra["speed_url"] = best["url"]
            extra["speed_source"] = best.get("source") or "play"
            extra["speed_kbps"] = best.get("kbps") or 0
            extra["speed_bps"] = int((best.get("kbps") or 0) * 1024)
            extra["speed_ratio"] = best.get("ratio") or 0
            extra["speed_ttfb_ms"] = best.get("ttfb_ms") or 0
            extra["speed_status"] = best["status"]
            extra["video_ok"] = best["status"] == "ok"
            if best.get("why"):
                extra["speed_msg"] = best["why"]
            if best["status"] == "ok":
                try:
                    item.speed_val = round(best.get("kbps") or 0, 1)
                except Exception:  # noqa: BLE001
                    pass
            return item, best["status"]

        last = records[-1] if records else {}
        extra["speed_status"] = last.get("status") or "failed"
        extra["video_ok"] = False
        if last.get("msg"):
            extra["speed_msg"] = last["msg"]
        return item, extra["speed_status"]

    # ---------------- 主流程 ----------------
    def run(self, item_list: List[Any]) -> List[Any]:
        items = list(item_list or [])
        if not items:
            return items
        if not self.open_speed_test:
            for item in items:
                extra = getattr(item, "additional", None)
                if extra is not None:
                    extra["speed_status"] = "disabled"
                    extra["video_ok"] = False
            log_info("VideoProbe 未开启（open_speed_test=false），跳过视频测速")
            return items

        for item in items:
            extra = getattr(item, "additional", None)
            if extra is None:
                continue
            if self.only_cms and not self._is_cms(item):
                extra["speed_status"] = "skipped"
                extra["speed_msg"] = "only_cms"
                extra["video_ok"] = False
                continue
            if not self._has_material(extra):
                # 深测没拿到任何播放素材：非直连源记 no_media（不算失败），其余 no_url
                if extra.get("media_direct") is False or str(extra.get("play_kind") or "") in (
                        "token", "cloud", "p2p", "parse"):
                    extra["speed_status"] = "no_media"
                else:
                    extra.setdefault("speed_status", "no_url")
                extra.setdefault("video_ok", False)

        targets = [
            it for it in items
            if self._has_material(getattr(it, "additional", None) or {})
            and (not self.only_cms or self._is_cms(it))
        ]
        # 优先级：probe_level 高的先测、延迟低的先测（配合 video_sample_limit 截断时先覆盖优质站点）
        def _prio(it):
            add = getattr(it, "additional", None) or {}
            try:
                lv = -int(add.get("probe_level") or 0)
            except (TypeError, ValueError):
                lv = 0
            return (lv, float(add.get("latency") or 999.0))
        targets.sort(key=_prio)
        if self.sample_limit and len(targets) > self.sample_limit:
            rest = targets[self.sample_limit:]
            targets = targets[:self.sample_limit]
            for item in rest:
                item.additional["speed_status"] = "skipped"
        if not targets:
            log_info(f"VideoProbe 无可用播放素材（范围={'仅CMS' if self.only_cms else '全类型'}），跳过视频测速")
            return items

        if not ffprobe_helper.ffprobe_available():
            for item in targets:
                item.additional["speed_status"] = "ffprobe_missing"
            log_warn("⚠ffprobe 不可用，第三层视频测速跳过（可用 FFPROBE_BIN 指定路径）")
            return items

        workers = min(self.thread_pool, len(targets))
        log_info(f"VideoProbe 视频测速开始：候选={len(targets)} 并发={workers} "
                 f"范围={'仅CMS' if self.only_cms else '全类型'} "
                 f"窗口={self.window_seconds}s 阈值 kbps>={self.speed_min_kbps:.0f} "
                 f"ratio>={self.speed_min_ratio:.2f} 嗅探={self.sniff}")
        t0 = time.perf_counter()
        stats: dict = {}
        executor: Optional[ThreadPoolExecutor] = None
        try:
            executor = ThreadPoolExecutor(max_workers=workers)
            futures = {executor.submit(self._probe_one, it): it for it in targets}
            done = 0
            for fut in as_completed(futures):
                item = futures[fut]
                try:
                    _, status = fut.result()
                except Exception as e:  # noqa: BLE001
                    status = "exception"
                    item.additional["speed_status"] = "error"
                    item.additional["speed_msg"] = str(e)[:120]
                stats[status] = stats.get(status, 0) + 1
                done += 1
                if done % 20 == 0 or done == len(targets):
                    log_info(f"[VideoProbe] 进度 {done}/{len(targets)} "
                             f"耗时={time.perf_counter() - t0:.1f}s 状态={dict(stats)}")
        except KeyboardInterrupt:
            log_warn("⚠收到 Ctrl-C，VideoProbe 停止派发新任务，等待 ffprobe 子进程回收……")
            raise
        finally:
            if executor is not None:
                executor.shutdown(wait=True)

        ok_cnt = stats.get("ok", 0)
        sniff_att = sum(1 for it in items
                        if (getattr(it, "additional", None) or {}).get("sniff_attempt"))
        sniff_hit = sum(1 for it in items
                        if (getattr(it, "additional", None) or {}).get("sniff_hit"))
        rate = (sniff_hit * 100.0 / sniff_att) if sniff_att else 0.0
        reason_cnt: dict = {}
        for it in targets:
            add = getattr(it, "additional", None) or {}
            if add.get("speed_status") in ("failed", "below_threshold", "error"):
                msg = str(add.get("speed_msg") or add.get("speed_status"))[:60]
                reason_cnt[msg] = reason_cnt.get(msg, 0) + 1
        top = sorted(reason_cnt.items(), key=lambda x: -x[1])[:5]
        log_info(f"VideoProbe 完成：输入={len(items)} 测速={len(targets)} "
                 f"流畅={ok_cnt} 状态分布={dict(stats)} 总耗时={time.perf_counter() - t0:.1f}s "
                 f"嗅探命中={sniff_hit}/{sniff_att}({rate:.1f}%)")
        if top:
            log_info("VideoProbe 失败原因 TOP: " + "; ".join(f"{k}({v})" for k, v in top))
        if stats.get("budget_skipped"):
            log_info(f"VideoProbe 阶段预算到点：跳过 {stats['budget_skipped']} 站（标 budget_skipped）")
        log_info(get_hub().summary())
        return items
