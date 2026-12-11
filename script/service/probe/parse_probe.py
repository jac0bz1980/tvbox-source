"""ParseProbe：TVBox 解析器 parses 测活。

判定原则（比单纯 HTTP 200 更保守）：
- 网络层只剔除确定性死链（DNS/拒连/404/410/持续超时/持续 5xx）；
- 401/403/429 是 blocked，保留降权，不当作死链；
- type=1/2/3 用至少 2 个不同平台样本做真实 `?url=` 解析验证：两个样本必须返回
  不同媒体地址，且媒体地址通过 m3u8/mp4 真实性校验，才判 alive；
- 不同类型样本返回同一路媒体（host+path 相同，忽略签名 query）判 fixed_output；
- type=0 普通嗅探用无头 Chrome 做验证；Chrome 带 H.264/AAC 解码，
  但仍通常不能原生播放 HLS，拿不到 video 元数据时保留 unverified，不据此判死；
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
from concurrent.futures import ThreadPoolExecutor, as_completed

from script.service.probe.base_probe import BaseProbe
from script.service.probe import parse_samples
from script.service.probe.parse_samples import load_parse_samples, select_samples
from script.service.probe.parse_verdict_store import (
    ParseVerdictStore, NO_MEDIA_REASONS, TRANSIENT_REASONS, GATED_REASONS,
    REGION_BLOCK_ROUNDS,
)
from script.model.parse_model import ParseItem
from script.utils.browser_sniffer import get_browser_sniffer
from script.utils.http_client import create_http_session
from script.utils.log_helper import log_debug, log_info, log_warn
from script.utils.url_safety import is_private_host, normalize_url
from script.utils.parse_report import write_parse_audit

FAIL_LATENCY = 999.0
_BODY_LIMIT = 256 * 1024
_DEFAULT_UA = ("Mozilla/5.0 (Linux; Android 13; V2049A Build/TP1A.220624.014; wv) "
               "AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/116.0.0.0 "
               "Mobile Safari/537.36")
_KEEP_STATUS = ("alive", "verified_single", "unverified", "blocked", "gated")
# 公开演示/测试流：解析器的"示例播放器""错误占位页""demo 页面"里常挂这些地址，
# 一旦被当成出流，就会出现"解析器明明不能用却 verified_single"的假阳性
# （实测 芒果 的 qq 样本 frame_fallback 命中 test-streams.mux.dev）。
_DEMO_MEDIA_RE = re.compile(
    r"test-streams\.mux\.dev|sample-videos\.com|gtv-videos-bucket|"
    r"bitdash-a\.akamaihd\.net|demo\.unified-streaming\.com|"
    r"devstreaming-cdn\.apple\.com|commondatastorage\.googleapis\.com|"
    r"players\.brightcove\.net|d2zihajmogu5jn\.cloudfront\.net|"
    # 播放器自身的占位/错误视频：哔哩哔哩的 error.mp4、各站点通用的 black.mp4 /
    # placeholder.mp4 等，播放器报错时会去请求它，被嗅探到就会被当成"能出流"。
    r"/player/media/(?:error|black|blank|placeholder)\.(?:mp4|m3u8)|"
    r"/static/player/[^\"']*/(?:error|black|placeholder)\.(?:mp4|m3u8)|"
    r"/(?:error|black|placeholder|nodata|empty)\.(?:mp4|m3u8)(?:\?|$)",
    re.I)


def _is_demo_media(url: str) -> bool:
    return bool(url) and bool(_DEMO_MEDIA_RE.search(str(url)))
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
    Playwright 的 Chrome 仍不带原生 HLS 解码，页面不一定会发出媒体请求。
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
    # 键名按实测命中率排序：多数聚合解析器用 url/playurl/m3u8，也有 vurl/src/jx
    for key in ("url", "play_url", "playUrl", "playurl", "vurl", "video",
                "m3u8", "m3u8_url", "url_m3u8", "hls", "hls_url", "src",
                "jx", "urls", "data"):
        got = _json_url(data.get(key))
        if got:
            return got
    for key in ("result", "results", "list", "info", "content"):
        if key in data:
            got = _json_url(data.get(key))
            if got:
                return got
    # 兜底：任意一层仍能拿到播放地址（有的解析器把地址藏在 playInfo/episode 里）
    for value in data.values():
        if isinstance(value, (dict, list)):
            got = _json_url(value)
            if got:
                return got
    return ""


_OK_CODES = (None, 0, 1, 200, "0", "1", "200", True, "success", "ok", "SUCCESS", "OK")
_KEY_DENY_RE = re.compile(
    r"(key|token|密钥|口令).{0,8}(无效|失效|错误|过期)|invalid.{0,10}(key|token)"
    r"|unauthorized|未授权|not\s+allowed", re.I)
_LOGIN_DENY_RE = re.compile(r"请?(?:先)?(?:登录|登入)|login|需要登录|未登录|sign\s+in", re.I)
_TOKEN_DENY_RE = re.compile(
    r"token.{0,10}(无效|失效|过期|错误)|(?:无效|失效|过期).{0,10}token|令牌", re.I)


def _gated_reason(text: str) -> str:
    """识别“结构正常但未授权”的响应，避免被当成 code=x 之类硬失败。"""
    low = (text or "")[:1500]
    if _KEY_DENY_RE.search(low):
        return "gated_key"
    if _TOKEN_DENY_RE.search(low):
        return "gated_token"
    if _LOGIN_DENY_RE.search(low):
        return "gated_login"
    return ""


def _validate_parse_body(body: str, ctype: str) -> Tuple[bool, str, str]:
    """返回 (是否成功, 播放地址, 原因)。

    reason 里以 gated 开头的表示“解析器活着但需要鉴权/会员”，与真正失效区分开；
    html_body 由上层决定是否降级走浏览器嗅探。
    """
    text = (body or "").strip().lstrip("\ufeff")
    if not text:
        return False, "", "empty_body"
    low_ctype = (ctype or "").lower()
    # 不少解析器把 JSON 标成 text/html，不能只看 Content-Type，正文以 < 开头才算 HTML。
    if text.startswith("<"):
        return False, "", ("gated_login" if _is_login_or_error_body(text, ctype)
                           else "html_body")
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
        msg = str(data.get("msg") or data.get("message") or data.get("info") or "")
        got = _json_url(data)
        if code not in _OK_CODES:
            gated = _gated_reason(f"{msg} {code}")
            if gated and not got:
                return False, "", gated
            if not got:
                return False, "", f"code={code}"
        if msg and re.search(r"(失败|错误|不支持|unsupported|error|invalid)", msg, re.I):
            if not got:
                gated = _gated_reason(msg)
                return False, "", (gated or f"msg={msg[:40]}")
    else:
        got = _json_url(data)
    if not got:
        gated = _gated_reason(text)
        return False, "", (gated or "no_url")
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


def _browser_self_check_ok(got: Optional[Dict[str, Any]], cand: str) -> bool:
    """浏览器上下文自校验（Playwright context.request）是否证明这是真媒体。

    CDN 常对解析器下发的签名地址做防盗链：requests 侧 403，但同一浏览器会话能取到。
    只有 content-type 是 video/* 或正文含 #EXTM3U 才算证据，避免把 200 的错误页当流。
    """
    mc = (got or {}).get("media_check") or {}
    if not isinstance(mc, dict):
        return False
    url = str(mc.get("url") or "")
    if url and cand and url != cand:
        return False
    status = int(mc.get("status") or 0)
    if status not in (200, 206):
        return False
    ctype = str(mc.get("ctype") or "").lower()
    head = str(mc.get("head") or "")
    if "#EXTM3U" in head[:512].upper():
        return True
    return "video/" in ctype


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
                 type0_workers: int = 2, audit_path: str = ""):
        self.timeout = max(1, int(timeout))
        self.connect_timeout = min(4, self.timeout)
        self.workers = max(1, int(workers))
        self.type0_workers = max(1, int(type0_workers))
        self.keep_unverified = bool(keep_unverified)
        self.strict = bool(strict)
        # 审计报告路径（output/report/parses_audit.md）；空=不写
        self.audit_path = str(audit_path or "")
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
        # 浏览器池联动：type0 会和 VideoProbe / 4K / T4 共用同一个 BrowserSniffer 单例，
        # type0 并发超过池容量时 sniff() 会直接返回 browser_busy（不排队），
        # 所以上限压到池容量。ParseProbe 阶段本身是浏览器池的唯一占用者
        # （官方样本健康检查已结束、脚本/视频/4K 都在其后），可以吃满池；
        # 加上 sniff 结果缓存与在途去重，同页面不会重复开会话。
        pool = int(getattr(browser_sniffer, "workers", 0) or 0)
        if pool >= 1:
            self.type0_workers = max(1, min(self.type0_workers, pool))
        self.cms_samples: List[str] = []
        # 探测专用：不重试（重试会把死链耗时放大；网络/5xx 在单条请求内部只补 1 次）
        self.session = create_http_session(retries=0, pool_size=max(10, self.workers * 2))
        self._cache: Dict[str, Dict[str, Any]] = {}
        self._cache_lock = threading.Lock()
        self._url_locks: Dict[str, threading.Lock] = {}
        # 本轮内"域名已确认网络层不可达"的短路缓存：同域名的多条解析器不再
        # 各自重跑一遍 timeout/dns（45 条 type1 死链里同域重复占了不少预算）。
        # 只影响"要不要再花时间测"，不影响状态判定：同域其它条目仍记
        # unverified（本轮未验证），绝不连带判死。
        self._host_dead: Dict[str, str] = {}
        self._host_dead_lock = threading.Lock()
        # 本轮浏览器嗅探结果缓存：官方样本只有 5 个平台十几条页面，却被几十条
        # type0 解析器各嗅一遍（实测 29 条 browser_no_media × ≤4 样本 ≈ 116 次会话，
        # 唯一页面 ≤15 个，冗余约 8 倍）。sniff() 的入参只有 (url, referer, timeout)，
        # 不含解析器的 headers，所以同 url+referer 的结论天然可复用。
        # 保守口径：正样本任何请求都复用；负样本只在"缓存时用的超时 ≥ 本次请求超时"
        # 时复用，避免短超时得到的 no_media 把后一次长超时请求也带偏。
        self._sniff_cache: Dict[str, Dict[str, Any]] = {}
        self._sniff_lock = threading.Lock()
        self._sniff_inflight: Dict[str, threading.Event] = {}
        self._sniff_hits = 0
        self._sniff_waits = 0
        # 跨轮判定记忆（地区可用性计数 + gated 投票）：放在 output/cache 下，
        # 只用于归因和抗瞬态，不参与判活阈值。可通过 TVBOX_PARSE_MEMORY=0 关闭。
        mem_on = str(os.environ.get("TVBOX_PARSE_MEMORY", "1")).strip() not in ("0", "false", "False")
        mem_path = os.path.abspath(os.path.join(
            config_dir, "..", "output", "cache", "parse_verdicts.json"))
        self.verdicts = ParseVerdictStore(mem_path if mem_on else "", enabled=mem_on)
        # type0 第二样本门槛：默认 13s，可用环境变量做 A/B（不改 config.ini）。
        try:
            self.second_sample_min = max(0.0, float(
                os.environ.get("TVBOX_PARSE_SECOND_MIN", "10") or 10))
        except Exception:
            self.second_sample_min = 10.0

    @staticmethod
    def _host_key(url: str) -> str:
        try:
            host = (urlsplit(str(url or "")).hostname or "").lower()
        except Exception:
            host = ""
        return host if host.count(".") >= 1 else ""

    def _host_dead_hit(self, url: str) -> str:
        host = self._host_key(url)
        if not host:
            return ""
        with self._host_dead_lock:
            return self._host_dead.get(host, "")

    def _mark_host_dead(self, url: str, reason: str) -> None:
        host = self._host_key(url)
        if not host:
            return
        with self._host_dead_lock:
            self._host_dead.setdefault(host, reason or "network_failed")

    def _apply_verdicts(self, item: ParseItem) -> None:
        """跨轮记忆：地区可用性归因 + gated 抗瞬态投票。

        只改 ``parse_error`` / ``parse_status``（gated 回填）与附加统计字段，
        不放宽任何判活阈值：region_blocked 仍然是 unverified。
        """
        store = getattr(self, "verdicts", None)
        if store is None or not store.enabled:
            return
        st = str(item.additional.get("parse_status") or "")
        reason = str(item.additional.get("parse_error") or "")
        url = str(item.url or "")
        host = self._host_key(url)

        if st in ("alive", "verified_single"):
            # 有出流就清掉该域名的负面积压，并记一条正向投票
            store.region_reset(host)
            store.vote_add(url, st)
            item.additional["parse_vote"] = "fresh"
            return

        # gated 投票：最近 3 轮一致为同一 gated 原因，本轮只是上游瞬态失败时沿用历史结论。
        if st in ("dead", "blocked") and reason in TRANSIENT_REASONS:
            prev = store.consistent_gated(url)
            if prev:
                item.additional.update({
                    "parse_status": "gated",
                    "parse_confidence": 70,
                    "parse_error": prev,
                    "parse_vote": "carried",
                    "parse_vote_prev": reason,
                })
                store.vote_add(url, prev)
                log_debug(f"[ParseProbe] gated 投票沿用 name={item.name} "
                          f"{reason}→{prev}")
                return

        store.vote_add(url, reason if st == "gated" else st)

        # 地区/样本可用性：逐样本看"是不是真的没有媒体活动"，只统计官方平台样本。
        peak = 0
        hit_platforms: List[str] = []
        for t in item.additional.get("parse_tried") or []:
            if not isinstance(t, dict):
                continue
            mr = str(t.get("media_reason") or "")
            if mr not in NO_MEDIA_REASONS:
                continue
            p = str(t.get("platform") or "")
            n = store.region_bump(host, p)
            if n > peak:
                peak = n
            if n:
                hit_platforms.append(f"{p}:{n}")
        if peak >= REGION_BLOCK_ROUNDS:
            item.additional["parse_error"] = "region_blocked"
            item.additional["parse_region_rounds"] = peak
            item.additional["parse_region_platforms"] = hit_platforms
            if st == "unverified":
                item.additional["parse_confidence"] = min(
                    50, int(item.additional.get("parse_confidence") or 50))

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
                        for chunk in resp.iter_content(4096):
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
        if kind in ("timeout", "refused", "network", "other", "dns", "ssl"):
            # 裸地址的参数大多为空，服务端可能一直等上游而超时；更重要的是，
            # requests 与 Chrome 的可达性并不等价（实测 jx.xmflv.com：requests
            # ReadTimeout 但 Chrome 能正常打开页面）。所以这里一律降级 unverified
            # 并继续跑浏览器/功能探测，不能短路判死。
            reason = "base_ssl" if kind == "ssl" else f"base_network_{kind}"
            return {"status": "unverified", "confidence": 60,
                    "reason": reason, "latency": lat,
                    "http_status": status}
        return {"status": "dead", "confidence": 0, "reason": kind or "request_failed",
                "latency": FAIL_LATENCY, "http_status": status}

    @staticmethod
    def _sniff_key(test_url: str, referer: str) -> str:
        try:
            u = normalize_url(test_url) or str(test_url or "")
        except Exception:  # noqa: BLE001
            u = str(test_url or "")
        try:
            r = normalize_url(referer) or str(referer or "")
        except Exception:  # noqa: BLE001
            r = str(referer or "")
        return f"{u}|{r}"

    @staticmethod
    def _sniff_positive(got: Dict[str, Any]) -> bool:
        """有确定媒体地址才算正样本；busy/error 之类不进缓存。"""
        if not isinstance(got, dict):
            return False
        if str(got.get("status") or "") not in ("ok", "media", "loaded"):
            return False
        return bool(_browser_video_url(got) or got.get("url"))

    def _sniff_cached(self, key: str, want_timeout: float) -> Optional[Dict[str, Any]]:
        with self._sniff_lock:
            entry = self._sniff_cache.get(key)
            if not entry:
                return None
            stored_t = float(entry.get("t") or 0.0)
            if entry.get("positive") or stored_t + 1e-6 >= float(want_timeout):
                self._sniff_hits += 1
                got = dict(entry.get("got") or {})
                got["cached"] = True
                return got
            return None

    def _sniff_store(self, key: str, got: Dict[str, Any], used_t: float) -> None:
        status = str(got.get("status") or "")
        if status in ("busy", "disabled", "circuit_open", "bad_url", "error"):
            return
        entry = {"t": float(used_t), "positive": self._sniff_positive(got),
                 "got": {k: v for k, v in got.items() if k != "cached"}}
        with self._sniff_lock:
            old = self._sniff_cache.get(key)
            # 正样本优先留；否则留超时更长的（结论更可信）
            if old and not entry["positive"] and float(old.get("t") or 0) > entry["t"]:
                return
            self._sniff_cache[key] = entry

    def _browser_verify(self, test_url: str, referer: str = "",
                        timeout: Optional[float] = None,
                        nav_timeout: Optional[float] = None) -> Dict[str, Any]:
        browser = self.browser
        if browser is None or not getattr(browser, "available", False):
            return {"status": "disabled", "url": "", "video_ok": False}
        want_t = float(timeout or self.browser_timeout)
        key = self._sniff_key(test_url, referer)
        hit = self._sniff_cached(key, want_t)
        if hit is not None:
            return hit

        # 在途去重：同页面已被别的解析器线程嗅探时等它出结果，而不是再开一个浏览器会话。
        # 等待上限取本次请求超时，超时就自己跑（不做负向放大）。
        owner = False
        ev: Optional[threading.Event] = None
        with self._sniff_lock:
            existing = self._sniff_inflight.get(key)
            if existing is None:
                ev = threading.Event()
                self._sniff_inflight[key] = ev
                owner = True
            else:
                self._sniff_waits += 1
        if not owner and existing is not None:
            existing.wait(min(max(2.0, want_t), 12.0))
            hit = self._sniff_cached(key, want_t)
            if hit is not None:
                return hit
            with self._sniff_lock:
                # 前一个失败了：自己接管这个 key，避免后续所有线程都空等
                if self._sniff_inflight.get(key) is existing:
                    ev = threading.Event()
                    self._sniff_inflight[key] = ev
                    owner = True
        try:
            got = self._sniff_call(test_url, referer, timeout, nav_timeout)
            self._sniff_store(key, got, want_t)
            return got
        finally:
            if owner and ev is not None:
                with self._sniff_lock:
                    if self._sniff_inflight.get(key) is ev:
                        self._sniff_inflight.pop(key, None)
                ev.set()

    def _sniff_call(self, test_url: str, referer: str,
                    timeout: Optional[float],
                    nav_timeout: Optional[float]) -> Dict[str, Any]:
        browser = self.browser
        try:
            return browser.sniff(test_url, referer=referer,
                                 timeout=timeout or self.browser_timeout,
                                 nav_timeout=nav_timeout)
        except TypeError:
            # 兼容旧版 sniff（没有 nav_timeout 参数）
            return browser.sniff(test_url, referer=referer,
                                 timeout=timeout or self.browser_timeout)
        except Exception as exc:  # noqa: BLE001
            return {"status": "error", "url": "", "error": str(exc)[:120], "video_ok": False}

    @staticmethod
    def _media_headers(headers: Dict[str, str], referer: str,
                       got: Optional[Dict[str, Any]] = None) -> Dict[str, str]:
        """校验浏览器发现的媒体时，带上页面会话 Cookie。

        实测 capcutvod / 部分中转 CDN 对浏览器放行、对裸请求回 403；缺 Cookie 会把
        真实出流的解析器判成 browser_media_unverified。
        """
        mh = dict(headers or {})
        mh["Referer"] = referer
        cookie = str((got or {}).get("cookies") or "").strip()
        if cookie:
            mh["Cookie"] = cookie
        return mh

    def _http_json_media(self, test_url: str, headers: Dict[str, str]
                         ) -> Tuple[bool, str, str, int]:
        """把解析接口当 JSON API 直接打一次（type0 的浏览器兜底之外的第二条证据链）。

        实测有一批 ext.type=0 的解析器其实是「GET ?url= 返回 JSON 播放地址」的接口，
        浏览器里页面不发媒体请求就被记成 browser_no_media；HTTP 侧直接问一次往往能
        拿到真地址。返回 (media_ok, reason, media_url, http_status)。
        """
        res = self._request(test_url, headers, read_body=True)
        status = int(res.get("status") or 0)
        if res.get("kind") != "http_ok":
            return False, str(res.get("kind") or "request_failed"), "", status
        ok, resolved, reason = _validate_parse_body(res.get("body", ""), res.get("ctype", ""))
        if not ok:
            return False, reason, "", status
        mh = dict(headers)
        mh.update(_extract_media_headers(res.get("body", "")))
        mh["Referer"] = test_url
        ok2, reason2, url2 = self._check_media(resolved, mh)
        if ok2:
            return True, "json_ok", url2, status
        return False, reason2 or "json_not_media", "", status

    def _browser_media(self, page_url: str, headers: Dict[str, str], depth: int = 2,
                       seed_got: Optional[Dict[str, Any]] = None,
                       level_timeout: Optional[float] = None,
                       deadline: Optional[float] = None
                       ) -> Tuple[bool, str, str, List[Dict[str, Any]]]:
        """嗅探页面（并递归跟随 iframe 壳页 ≤depth 层），返回
        (media_ok, reason, media_url, frames_trace)。

        jx 类解析器常见两层嵌套：外层壳页 → /jx/jx.php → 第三方解析 API 页面，
        媒体请求只在最里层发出。只嗅探一层必然 no_media。

        分层预算：旧实现每一层都吃满 browser_timeout，三层叠起来直接超过单条
        40s 硬上限，被 _probe_with_deadline 整条裁掉（probe_timeout，证据全丢）。
        现在每层按剩余预算切分（level_timeout 为单层上限，deadline 为绝对截止），
        预算不足时提前收尾并记 iframe_budget_cut，保留已拿到的部分证据。
        """

        def _left() -> float:
            return (deadline - time.monotonic()) if deadline else float("inf")

        def _lv_timeout() -> float:
            left = _left()
            if left <= 3.5:
                return 0.0
            cap = float(level_timeout or self.browser_timeout)
            return max(3.5, min(cap, left * 0.6))

        trace: List[Dict[str, Any]] = []
        if seed_got and isinstance(seed_got, dict):
            base = seed_got
        else:
            t_lv = _lv_timeout()
            if t_lv <= 0:
                return False, "browser_budget_cut", page_url, trace
            base = self._browser_verify(page_url, referer=page_url, timeout=t_lv,
                                        nav_timeout=min(4.0, max(2.0, t_lv * 0.5)))
        if base.get("status") in ("busy",):
            time.sleep(0.8)
            t_lv = _lv_timeout()
            base = self._browser_verify(
                page_url, referer=page_url, timeout=t_lv if t_lv > 0 else None,
                nav_timeout=min(4.0, max(2.0, t_lv * 0.5)) if t_lv > 0 else None)
        if base.get("status") in ("disabled", "circuit_open", "error", "bad_url"):
            return False, str(base.get("status") or "browser_error"), page_url, trace

        cand = _browser_video_url(base) or str(base.get("url") or "")
        if cand:
            mh = self._media_headers(headers, page_url, base)
            ok, reason, final = self._check_media(cand, mh)
            trace.append({"url": page_url, "level": 0, "status": base.get("status"),
                          "media_reason": reason})
            if ok:
                return True, "browser_media", final, trace
            if _browser_self_check_ok(base, cand):
                return True, "browser_fetch", cand, trace
        last_reason = "browser_no_media"
        queue: List[Tuple[str, int]] = []
        for fu in (base.get("iframe_urls") or [])[:3]:
            if fu and not _is_direct_media_url(fu) and normalize_url(fu):
                queue.append((fu, 1))
        while queue:
            if _left() <= 4.0:
                trace.append({"url": queue[0][0], "level": queue[0][1],
                              "status": "budget_cut",
                              "media_reason": "iframe_budget_cut"})
                last_reason = "iframe_budget_cut"
                break
            url, level = queue.pop(0)
            t_lv = _lv_timeout()
            nav_t = min(4.0, max(2.0, t_lv * 0.5))
            got = self._browser_verify(url, referer=page_url, timeout=t_lv,
                                       nav_timeout=nav_t)
            if got.get("status") == "busy":
                time.sleep(0.8)
                t_lv2 = _lv_timeout()
                got = self._browser_verify(
                    url, referer=page_url,
                    timeout=t_lv2 if t_lv2 > 0 else None,
                    nav_timeout=min(4.0, max(2.0, t_lv2 * 0.5)) if t_lv2 > 0 else None)
            status = got.get("status")
            f_cand = _browser_video_url(got) or str(got.get("url") or "")
            row = {"url": url, "level": level, "status": status,
                   "first_media_ms": int(got.get("first_media_ms") or -1),
                   "video_ok": bool(got.get("video_ok")),
                   "frames": len(got.get("iframe_urls") or [])}
            if status in ("busy", "disabled", "circuit_open", "error", "bad_url"):
                last_reason = "browser_busy" if status == "busy" else (
                    str(status) or "browser_error")
                row["media_reason"] = last_reason
                trace.append(row)
                continue
            if f_cand:
                mh = self._media_headers(headers, url, got)
                ok, reason, final = self._check_media(f_cand, mh)
                row["media_reason"] = reason
                trace.append(row)
                if ok:
                    return True, "frame_fallback", final, trace
                if _browser_self_check_ok(got, f_cand) and not _is_demo_media(f_cand):
                    return True, "browser_fetch", f_cand, trace
                last_reason = reason or last_reason
            else:
                trace.append(row)
            if level < depth:
                for fu in (got.get("iframe_urls") or [])[:3]:
                    if fu and not _is_direct_media_url(fu) and normalize_url(fu):
                        queue.append((fu, level + 1))
        return False, last_reason, page_url, trace

    def _check_media(self, url: str, headers: Dict[str, str]) -> Tuple[bool, str, str]:
        """轻量验证解析结果是不是真实媒体，而不是广告页/普通网页。

        m3u8 必须读到 #EXTM3U；mp4/flv/ts 看 Content-Type 或文件头；HTML 一律拒绝。
        部分 CDN 会拒绝 Range（403/416），此时退回普通 GET，避免把可用媒体误判。
        """
        resolved = normalize_url(url)
        if not resolved:
            return False, "bad_scheme", ""
        if _is_demo_media(resolved):
            # 演示/测试流不是站点真实内容，不能当作解析成功
            return False, "demo_media", resolved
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
                for chunk in resp.iter_content(4096):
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
        # 平台轮转取样：同一条解析器最多被 4 个样本覆盖，优先覆盖 4 个不同平台，
        # 而不是把 2 条样本押在同一个平台（旧行为）。
        # 取样口径（第五十四批）：声明了平台 flag 的解析器，按平台成对取样
        # （同一平台 2 条不同片子），这样"只支持爱奇艺/优酷"的解析器也能被证明可用；
        # 没声明 flag 的通用解析器保持跨平台轮转，覆盖尽量多的平台。
        declared_flags = _parse_flags(ext)
        samples = select_samples(declared_flags, self.samples,
                                 self.cms_samples, max_per_platform=2, max_total=4,
                                 spread_platforms=not bool(declared_flags))
        if not samples:
            return {"status": "unverified", "confidence": 60,
                    "reason": "no_platform_sample", "latency": base.get("latency", FAIL_LATENCY)}

        # 跨轮记忆：该域名在某平台已经连续多轮"完全无媒体活动"（多半是 IP/地区限制
        # 或样本失效），就把其它平台的样本排到前面，避免每轮都在同一个空平台上白花预算。
        # 只调整顺序、不删除样本，且计数带 7 天过期，平台恢复后仍会被重新测到。
        store = getattr(self, "verdicts", None)
        if store is not None and store.enabled:
            host_r = self._host_key(item.url)
            if host_r:
                samples = sorted(
                    samples,
                    key=lambda ps: 1 if store.region_count(host_r, str(ps[0])) >= REGION_BLOCK_ROUNDS else 0,
                )

        headers = _headers_for(item)

        # type=0：普通嗅探/WebView; 不能只看页面有没有媒体请求，必须有真实 video 播放器。
        if typ == 0:
            if not getattr(self.browser, "available", False):
                return {"status": "unverified", "confidence": 60,
                        "reason": "type0_no_browser", "latency": base.get("latency", FAIL_LATENCY)}
            tried = []
            outputs = []
            t_fp = time.monotonic()
            # 分层预算（见 docs/解析器全量探测统计-20261205.md 第八节）：
            # 旧实现外层嗅探吃满 browser_timeout(10s)，iframe 每层再吃 10s，
            # 加 HTTP/JSON 兜底后一个样本就能超过 40s 单条上限，整条被
            # _probe_with_deadline 裁成 probe_timeout，已拿到的证据一起丢掉。
            # 现在按绝对截止时间切分：外层 ≤15s、每层 iframe ≤10s、
            # HTTP/JSON 兜底合计 ≤5s，尾部留 3s 收尾。
            item_deadline = t_fp + max(20.0, float(self.item_timeout) - 3.0)
            outer_cap = max(6.0, min(float(self.browser_timeout), 10.0))
            frame_cap = max(5.0, min(float(self.browser_timeout), 8.0))
            fallback_budget = 5.0
            # 单样本最坏占用：导航(≤4s) + 等待(≤8s) + 自校验(≤5s) ≈ 17s；
            # 第二个样本的 stage_t 至少 6s（等待窗口随之缩到 ~4.8s），所以门槛低于 17s。
            # 第二十八批 A/B（12 条冒烟集各两轮）：13s → alive 5/5，10s → alive 6/6，
            # 且 10s 更快（96s vs 102~116s）；门槛 10s 时第二样本能完整跑完的比例足够，
            # 故默认 10s，可用 TVBOX_PARSE_SECOND_MIN 覆盖做回归。
            second_sample_min = float(getattr(self, "second_sample_min", 10.0))

            def _left0() -> float:
                return item_deadline - time.monotonic()

            # type0 每条样本都要起一次 Chrome（含 iframe 递归最多 3 次嗅探），
            # 3 个样本必然撞 40s 单条预算；轮转后 2 个样本已覆盖 2 个不同平台。
            for platform, sample in samples[:2]:
                # 剩余预算不足以完成"外层+一次兜底"时不再开新样本：
                # 宁可记 unverified（"没测完"）也不要让整条被硬顶裁成 timeout。
                left = _left0()
                if left <= second_sample_min:
                    tried.append({"platform": platform, "sample": sample, "http": 0,
                                  "kind": "budget_cut", "video_ok": False, "video_count": 0,
                                  "video_duration": 0, "media_ok": False,
                                  "media_reason": "sample_budget_exhausted", "resolved": ""})
                    break
                test_url = _build_test_url(normalize_url(item.url) or item.url, sample)
                if _is_direct_media_url(sample):
                    # 样本本身就是 m3u8/mp4（CMS 播放地址或直链样本）：Chrome 不原生
                    # 播 HLS，起浏览器只会空等满整个等待窗口。直接 HTTP 校验更准更快。
                    mh = dict(headers)
                    mh["Referer"] = normalize_url(item.url) or item.url
                    ok_d, reason_d, url_d = self._check_media(test_url, mh)
                    tried.append({"platform": platform, "sample": sample, "http": 0,
                                  "kind": "direct_media", "video_ok": False,
                                  "video_count": 0, "video_duration": 0,
                                  "media_ok": ok_d, "media_reason": reason_d,
                                  "resolved": url_d or test_url, "hook_hits": 0,
                                  "outer_ms": 0, "budget_left_ms": int(max(0.0, _left0()) * 1000)})
                    if ok_d:
                        outputs.append({"platform": platform, "sample": sample,
                                        "url": url_d or test_url})
                    continue
                stage_t = max(6.0, min(outer_cap, left - 12.0))
                t_outer = time.monotonic()
                got = self._browser_verify(test_url, referer=test_url, timeout=stage_t,
                                           nav_timeout=min(4.0, stage_t * 0.4))
                outer_ms = int((time.monotonic() - t_outer) * 1000)
                if got.get("status") == "busy":
                    # 浏览器池只是瞬间排满，稍等一次可能拿到空闲 worker；
                    # 直接记 browser_busy 会把“没验证”当成页面无媒体/不可用。
                    time.sleep(max(0.5, min(1.5, float(self.browser_timeout) / 8.0)))
                    got = self._browser_verify(test_url, referer=test_url, timeout=stage_t,
                                               nav_timeout=min(4.0, stage_t * 0.4))
                    outer_ms = int((time.monotonic() - t_outer) * 1000)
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
                # 浏览器已拿到 status=ok 和最佳媒体候选时，即使 Chrome 因缺少
                # 原生 HLS 支持拿不到 duration/readyState，也要实际校验候选流。
                if out_url and (video_ok or got.get("status") == "ok"):
                    media_headers = self._media_headers(headers, test_url, got)
                    media_ok, media_reason, media_url = self._check_media(out_url, media_headers)
                    if not media_ok and _browser_self_check_ok(got, out_url):
                        media_ok, media_reason, media_url = True, "browser_fetch", out_url
                # Chrome 不能原生播 HLS，页面可能只是没发出媒体请求；
                # 页面 HTML/JS 里若已写出真实 m3u8/mp4，补一次 HTTP 侧提取。
                if not media_ok and not _is_direct_media_url(sample) \
                        and _left0() > fallback_budget + 1.0:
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
                # iframe 壳页：jx 类解析器外层只有 <iframe src=...>，真播放器在里层，
                # 甚至两层（壳页→jx.php→第三方解析 API）。这里递归跟随 ≤2 层。
                frame_used = ""
                frames_trace: List[Dict[str, Any]] = []
                if not media_ok and got.get("iframe_urls") and _left0() > 4.0:
                    ok3, reason3, url3, frames_trace = self._browser_media(
                        test_url, headers, depth=2, seed_got=got,
                        level_timeout=frame_cap, deadline=item_deadline)
                    if ok3:
                        media_ok, media_reason, media_url = True, reason3, url3
                        if frames_trace:
                            frame_used = str(frames_trace[-1].get("url") or "")
                    else:
                        media_reason = reason3 or media_reason
                # 浏览器侧拿不到媒体时，把同一 test_url 当 JSON API 再问一次：
                # 不少标注 type=0 的解析器其实同时支持 GET ?url= 返回 JSON 直链。
                if not media_ok and _left0() > 4.0:
                    j_ok, j_reason, j_url, j_http = self._http_json_media(test_url, headers)
                    if j_ok:
                        media_ok, media_reason, media_url = True, "type0_json_fallback", j_url
                    else:
                        media_reason = media_reason or j_reason
                tried.append({
                    "platform": platform, "sample": sample, "http": 0,
                    "kind": got.get("status", ""), "video_ok": video_ok,
                    "video_count": got.get("video_count", 0),
                    "video_duration": got.get("video_duration", 0),
                    "codec_h264": got.get("codec_h264", ""),
                    "codec_hls": got.get("codec_hls", ""),
                    "media_ok": media_ok, "media_reason": media_reason,
                    "resolved": media_url or out_url,
                    "first_media_ms": int(got.get("first_media_ms") or -1),
                    "wait_ms": int(got.get("wait_ms") or 0),
                    "outer_ms": outer_ms,
                    "budget_left_ms": int(max(0.0, _left0()) * 1000),
                    "hook_hits": int(got.get("hook_hits") or 0),
                    "frames": len(got.get("iframe_urls") or []),
                    "frame_used": frame_used,
                    "frames_trace": frames_trace,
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
                # 只有 1 条样本拿到真实媒体：证据等级低于 alive，但也不是“未验证”，
                # 单独记 verified_single（导出保留，排在 unverified 之前）。
                return {"status": "verified_single", "confidence": 75,
                        "reason": "browser_media_single", "latency": base.get("latency", FAIL_LATENCY),
                        "tried": tried, "outputs": outputs, "distinct_outputs": 1,
                        "sample": outputs[0]["sample"], "resolved_url": outputs[0]["url"],
                        "platform": outputs[0]["platform"], "media_verified": True}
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
                # 页面里确有 video 元素，但 Chrome 拿不到 duration/尺寸。
                return {"status": "unverified", "confidence": 60,
                        "reason": "browser_no_video", "latency": base.get("latency", FAIL_LATENCY),
                        "tried": tried}
            if any(str(t.get("media_reason") or "") not in
                   ("", "no_video", "browser_no_media") for t in tried):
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
        html_degraded = False
        t_fp = time.monotonic()
        for platform, sample in samples:
            # 同上：单条预算按样本切分，避免一个慢样本把整条拖成 timeout
            if time.monotonic() - t_fp > self.item_timeout * 0.65:
                tried.append({"platform": platform, "sample": sample, "http": 0,
                              "kind": "budget_cut", "reason": "sample_budget_exhausted"})
                break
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
                if reason.startswith("gated"):
                    row["gated"] = reason
                # type1 返回 HTML 播放页：很多“解析接口”其实是壳页，必须按 type0 的
                # 浏览器流程再验证一轮，否则会把能用的解析器判成 html_body 死链。
                # 只降级一次：4 个样本都返 HTML 时逐个起浏览器会把单条拖到 40s 上限，
                # 而且同一个站点的壳页行为是一致的。
                if reason == "html_body" and not html_degraded \
                        and getattr(self.browser, "available", False):
                    html_degraded = True
                    ok2, reason2, url2, frames_trace = self._browser_media(
                        test_url, headers, depth=2,
                        level_timeout=max(5.0, min(float(self.browser_timeout), 10.0)),
                        deadline=t_fp + max(15.0, float(self.item_timeout) - 5.0))
                    row.update({"kind": "html_degraded", "media_reason": reason2,
                                "frames_trace": frames_trace})
                    if ok2:
                        outputs.append({"platform": platform, "sample": sample,
                                        "url": url2, "via": "type_mismatch_html"})
                        row.update({"media_ok": True, "resolved": url2,
                                    "kind": "html_degraded_ok"})
                        if len(outputs) >= 2:
                            break
                        continue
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
            return {"status": "verified_single", "confidence": 75,
                    "reason": f"json_{outputs[0].get('via') or 'ok'}_single",
                    "latency": base.get("latency", FAIL_LATENCY),
                    "sample": outputs[0]["sample"], "resolved_url": outputs[0]["url"],
                    "tried": tried, "outputs": outputs, "distinct_outputs": 1,
                    "media_verified": True}
        gated = next((str(t.get("gated")) for t in tried if t.get("gated")), "")
        if gated:
            # 解析器活着但需要登录/密钥/Token：这是“被鉴权挡住”，不是死链。
            return {"status": "gated", "confidence": 55, "reason": gated,
                    "latency": base.get("latency", FAIL_LATENCY), "tried": tried}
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


    def _apply_keep_policy(self, item: ParseItem) -> ParseItem:
        """统一出口的保留策略（第五十四批修复）。

        旧实现只在 `_probe_single_parse` 末尾做 keep_unverified/strict 降级，
        超时分支（`_probe_with_deadline`）和 `host_dead_cache` 早退都绕过了它，
        于是 `parse_strict=true` 时仍有 12 条 unverified 进了导出。
        现在所有出口都必须经过这里，保证"配置说什么就导出什么"。
        strict 只留 `alive` 与 `verified_single`（两者都证明真实出流，
        只是样本覆盖不同），其余一律降级成 dead。
        """
        add = item.additional
        if add is None:  # pragma: no cover - ParseItem 默认有 dict
            item.additional = add = {}
        status = str(add.get("parse_status") or "")
        if not self.keep_unverified and status not in ("alive", "verified_single"):
            add["parse_status"] = "dead"
            add["parse_confidence"] = 0
            add["parse_keep_reason"] = "keep_unverified=false"
        elif self.strict and status not in ("alive", "verified_single"):
            add["parse_status"] = "dead"
            add["parse_confidence"] = 0
            add["parse_keep_reason"] = "parse_strict=true"
        return item

    def _attach_platform_status(self, item: ParseItem, final: Dict[str, Any]) -> None:
        """把"这个解析器在哪个平台真的出流"写进 additional。

        客户端是按平台 flag 选解析器的，只有"整体 alive"不够用：
        支持优酷但不支持爱奇艺的解析器，在旧口径下只能算 unverified。
        平台状态用于导出分组（ParsePlatform）和审计报告。
        """
        add = item.additional
        outputs = final.get("outputs") or []
        out_plats = {str(o.get("platform") or "") for o in outputs
                     if isinstance(o, dict) and o.get("url")}
        tried = final.get("tried") or []
        rank = {"ok": 0, "needs_login": 1, "key_invalid": 2, "blocked": 3,
                "timeout": 4, "no_media": 5}
        pmap: Dict[str, str] = {}

        def _set(platform: str, state: str) -> None:
            platform = str(platform or "").strip()
            if not platform:
                return
            old = pmap.get(platform)
            if old is None or rank.get(state, 9) < rank.get(old, 9):
                pmap[platform] = state

        for platform in out_plats:
            _set(platform, "ok")
        for row in tried:
            if not isinstance(row, dict):
                continue
            platform = str(row.get("platform") or "")
            if not platform:
                continue
            if row.get("media_ok") or (row.get("url") in out_plats):
                _set(platform, "ok")
                continue
            gated = str(row.get("gated") or "")
            reason = str(row.get("reason") or "")
            if "login" in gated or reason.startswith("gated_login"):
                _set(platform, "needs_login")
            elif "key" in gated or reason.startswith("gated_key"):
                _set(platform, "key_invalid")
            elif row.get("kind") == "blocked" or reason == "blocked":
                _set(platform, "blocked")
            elif row.get("kind") in ("timeout", "busy", "disabled", "circuit_open"):
                _set(platform, "timeout")
            else:
                _set(platform, "no_media")
        if pmap:
            add["parse_platform_status"] = pmap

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
            if str(base.get("reason") or "").startswith(("dns", "network")):
                self._mark_host_dead(item.url, base.get("reason", ""))
            log_debug(f"解析器死链 name={item.name} reason={base.get('reason')}")
            return item

        # 同域已有条目在本轮确认网络层不可达（dns/timeout）：不再重复起浏览器，
        # 但状态记 unverified（本轮未验证），不连带判死。
        if self._host_dead_hit(item.url):
            item.additional.update({
                "parse_status": "unverified",
                "parse_confidence": 55,
                "parse_error": "host_dead_cache",
            })
            return item

        final = self._functional_probe(item, base)
        if final.get("status") == "dead" and str(final.get("reason") or "") in (
                "dns", "timeout", "refused", "network", "other", "network_failed"):
            self._mark_host_dead(item.url, str(final.get("reason") or ""))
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
        # 平台维度结论（哪些平台真的出流），供导出分组 / 审计报告使用
        try:
            self._attach_platform_status(item, final)
        except Exception as exc:  # noqa: BLE001 - 统计失败不影响探测
            log_debug(f"平台状态统计失败 name={item.name}: {exc}")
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
        # 跨轮记忆：地区归因 + gated 抗瞬态。必须放在 keep_unverified/strict 之前，
        # 否则被降级成 dead 的条目拿不到 gated 回填。
        self._apply_verdicts(item)
        # 保留/严格策略统一放到 `_probe_with_deadline` 出口执行（见 _apply_keep_policy），
        # 这里不再做，避免超时/异常路径绕过配置。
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
            return self._apply_keep_policy(item)
        if "item" in box:
            return self._apply_keep_policy(box["item"])
        if item.additional is None:
            item.additional = {}
        item.additional.update({
            "latency": FAIL_LATENCY,
            "parse_status": "unverified",
            "parse_confidence": 60,
            "parse_error": str(box.get("error") or "probe_error")[:120],
        })
        return self._apply_keep_policy(item)

    def run(self, item_list: List[ParseItem]) -> List[ParseItem]:
        total = len(item_list)
        valid_items: List[ParseItem] = []
        if not total:
            log_info("解析器探测完成：输入总数=0，存活有效=0")
            return valid_items

        stats: Dict[str, int] = {"alive": 0, "verified_single": 0, "unverified": 0,
                                 "gated": 0, "blocked": 0, "dead": 0}
        # 全部结果（含被 strict/keep_unverified 删掉的），只用于审计报告
        all_results: List[ParseItem] = []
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
            res.additional["ms"] = round(elapsed * 1000.0, 1)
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
                             f"verified_single={stats['verified_single']} "
                             f"unverified={stats['unverified']} gated={stats['gated']} "
                             f"blocked={stats['blocked']} dead={stats['dead']}")
            return res

        log_info(f"[ParseProbe] 开始探测解析器：共 {total} 条"
                 f"（唯一URL={len({p.url for p in item_list if p.url})}），"
                 f"并发={self.workers}，type0并发={self.type0_workers}，"
                 f"读超时={self.timeout}s，"
                 f"官方样本={sum(len(v) for v in self.samples.values())} 条"
                 f"（样本库年龄={getattr(parse_samples, 'SAMPLE_AGE_DAYS', -1)} 天，"
                 f"阈值={getattr(parse_samples, 'SAMPLE_STALE_DAYS', 7)} 天），"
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
        try:
            # type0 单独限流：它每条要占两次浏览器调用，和 type1/2/3 混跑时
            # 10 个解析线程会瞬间把 browser_sniff_workers 的池打满，产生 browser_busy。
            # 但两批**不再串行**：HTTP 批吃连接池、type0 批吃浏览器池，资源不重叠，
            # 同时提交后总耗时取两批的较大值，而不是相加（原来 type0 300s + HTTP 70s
            # 直接串成 370s）。type0 仍压到 type0_workers，浏览器池不会被抢空。
            type0_items = [x for x in item_list if _as_type(x.type) == 0]
            http_items = [x for x in item_list if _as_type(x.type) != 0]
            with ThreadPoolExecutor(max_workers=self.workers) as http_ex, \
                    ThreadPoolExecutor(max_workers=min(self.type0_workers, self.workers)) as t0_ex:
                futures = [http_ex.submit(_work, x) for x in http_items]
                futures += [t0_ex.submit(_work, x) for x in type0_items]
                for fut in as_completed(futures):
                    try:
                        res_item = fut.result()
                    except Exception as exc:  # noqa: BLE001
                        log_warn(f"[ParseProbe] 单条探测线程异常，跳过：{type(exc).__name__}: {exc}")
                        continue
                    all_results.append(res_item)
                    status = res_item.additional.get("parse_status", "dead")
                    if status in _KEEP_STATUS:
                        valid_items.append(res_item)
        finally:
            stop_heartbeat.set()

        priority = {"alive": 0, "verified_single": 1, "unverified": 2, "blocked": 4}

        def _rank(x: ParseItem) -> float:
            st = x.additional.get("parse_status")
            reason = str(x.additional.get("parse_error") or "")
            if st == "gated":
                # 需登录的解析器在客户端（带 Cookie）里仍可能可用，排在 unverified
                # 之前；KEY 失效的解析器要靠上游换 key，本轮不可用，排在其后。
                # 这样 parses_num 截断时不会把"能救回来的"先切掉。
                return 1.5 if reason == "gated_login" else 3.5
            return float(priority.get(st, 5))

        valid_items.sort(key=lambda x: (
            _rank(x),
            x.additional.get("latency", FAIL_LATENCY),
        ))
        log_info(f"解析器探测完成：输入总数={total}，保留={len(valid_items)}，"
                 f"alive={stats['alive']} verified_single={stats['verified_single']} "
                 f"unverified={stats['unverified']} gated={stats['gated']} "
                 f"blocked={stats['blocked']} dead={stats['dead']}，"
                 f"耗时={time.perf_counter() - t0:.1f}s")
        if self._sniff_hits or self._sniff_waits:
            log_info(f"[ParseProbe] 浏览器嗅探复用：缓存命中={self._sniff_hits} 次，"
                     f"在途等待={self._sniff_waits} 次，"
                     f"实际嗅探会话={len(self._sniff_cache)} 个页面")
        top = sorted(reasons.items(), key=lambda x: -x[1])[:6]
        if top:
            log_info("解析器失败原因 TOP: " + "; ".join(f"{k}({v})" for k, v in top))
        hook_total = sum(
            int(t.get("hook_hits") or 0)
            for it in valid_items
            for t in (it.additional.get("parse_tried") or []) if isinstance(t, dict)
        )
        if hook_total:
            log_info(f"[ParseProbe] 页面内 hook 命中媒体候选 {hook_total} 次（fetch/XHR/video.src/JSON/hls）")
        # 跨轮记忆落盘（地区计数、gated 投票）
        carried = sum(
            1 for it in valid_items
            if str(it.additional.get("parse_vote") or "") == "carried"
        )
        region_n = sum(
            1 for it in valid_items
            if str(it.additional.get("parse_error") or "") == "region_blocked"
        )
        try:
            self.verdicts.save()
        except Exception:
            pass
        if carried or region_n:
            log_info(f"[ParseProbe] 跨轮记忆：region_blocked={region_n} "
                     f"gated沿用={carried}")
        # 平台维度汇总 + 审计报告（只给人看，不随订阅发布）
        try:
            from script.utils.parse_report import collect_summary
            summary = collect_summary(all_results)
            if summary.get("platform"):
                parts = []
                for plat, st in sorted(summary["platform"].items()):
                    ok = st.get("ok", 0)
                    parts.append(f"{plat}: ok={ok} 需登录={st.get('needs_login', 0)} "
                                 f"无媒体/超时={st.get('no_media', 0) + st.get('timeout', 0)}")
                log_info("解析器平台覆盖: " + "；".join(parts))
            if self.audit_path:
                rp = write_parse_audit(self.audit_path, all_results)
                if rp:
                    log_info(f"解析器审计报告: {rp}")
        except Exception as exc:  # noqa: BLE001 - 报告失败不影响主流程
            log_debug(f"解析器审计报告写入失败: {exc}")
        return valid_items
