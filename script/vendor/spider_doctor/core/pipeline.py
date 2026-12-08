"""测活管线：把 SiteDef 交给对应运行时，跑四级链路 + 搜索，产出 SiteReport。"""

from __future__ import annotations

import json
import logging
import os
import re
import time

import requests

from script.utils import local_proxy
from script.utils.url_safety import is_private_host, normalize_url


def _http_session():
    """线程本地复用 session：播放页/直链校验一轮会打 3~5 个请求，keep-alive 能省掉重复握手。"""
    try:
        from script.utils.http_client import get_thread_session
        return get_thread_session()
    except Exception:  # noqa: BLE001
        return requests


from .checker import (
    SiteReport,
    StepResult,
    check_category,
    check_detail,
    check_home,
    check_play,
    check_search,
    extract_first_playable,
    extract_media_url,
    extract_play_candidates_all,
    extract_play_lines,
    extract_playable_candidates,
    get_list,
    is_local_proxy_url,
    local_proxy_request_headers,
    parse_result,
    pick_target,
    play_response_headers,
    unwrap_local_proxy,
)
from .config_loader import SiteDef
from .jar_static import resolve_jar, static_check_jar

log = logging.getLogger("spider-doctor")

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/122.0 Safari/537.36")
_MEDIA_RE = re.compile(
    r"https?://[^\s\"'<>\\]+?\.(?:m3u8|mp4|flv|mkv|ts)(?:\?[^\s\"'<>\\]*)?", re.I)
_PASS_UNVERIFIED = (401, 403, 405, 501)   # 防盗链/不支持 HEAD-Range，不能据此判死
_NON_MEDIA_SCHEMES = ("data:", "blob:", "file:", "javascript:", "about:", "chrome:", "edge:")
_CLIENT_PLAY_SCHEMES = ("magnet:", "ed2k:", "thunder:", "ftp:", "rtmp:", "rtsp:", "rtp:",
                        "udp:", "push:", "token:")
_LOGIN_PAGE_RE = re.compile(
    r"(扫码登录|二维码登录|请先登录|请登录后|登录后观看|登录后播放|"
    r"验证码|安全验证|访问受限|login\s*(required|needed))", re.I)
_PAGE_PATH_RE = re.compile(r"(\.html?|\.php|\.asp|\.aspx|\.jsp)$", re.I)
_MEDIA_PATH_RE = re.compile(r"\.(?:m3u8|mp4|flv|mkv|ts)(?:$|[?#])", re.I)


class _ProgressSteps(list):
    """步骤列表：每 append 一次就把当前 SiteReport 回传给父进程。

    ScriptProbe 的整源超时无法拿到子进程的最终返回值；有了这个钩子，
    home/category/detail/play/search 每完成一步就会发一条 partial，
    父进程超时后仍能用已完成步骤按 partial 计分。
    """

    def __init__(self, report, callback=None):
        super().__init__()
        self._report = report
        self._callback = callback

    def append(self, item):
        super().append(item)
        if self._callback is not None:
            try:
                self._callback(self._report)
            except Exception:
                # 进度回传不能反过来打断真实探测
                pass



def _flag_on(value) -> bool:
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def _is_page_url(url: str) -> bool:
    """播放页判定：用于避免把官方 HTML 播放页当成可直测媒体地址。"""
    try:
        from urllib.parse import urlparse
        parsed = urlparse(url)
        return bool(_PAGE_PATH_RE.search(parsed.path or "")) or "url=" in (parsed.query or "").lower()
    except Exception:  # noqa: BLE001
        return False


def _is_direct_media(url: str) -> bool:
    return bool(_MEDIA_PATH_RE.search(url or ""))


def _is_non_media_scheme(url: str) -> bool:
    return str(url or "").strip().lower().startswith(_NON_MEDIA_SCHEMES)


def _media_reachable(url: str, timeout: float = 6.0,
                     validate_body: bool = False,
                     extra_headers: dict | None = None) -> tuple[bool, str]:
    """直链可达性复核：2xx/3xx 或反盗链状态码视为可用，404/410/连接失败视为不可用。

    `validate_body=True` 时会读首块正文：
    - m3u8 必须出现 `#EXTM3U`，否则 `pan1.php?token=` 这类返回 JSON `code:202`
      的地址会被 200 + m3u8 Content-Type 误判成“直链可达”；
    - JSON/HTML 正文不能当媒体直链放行。
    """
    url = normalize_url(url)
    if not url:
        return False, "非 http 地址"
    if is_private_host(url, resolve_dns=True):
        return False, "私网/本地地址"
    headers = {
        "User-Agent": _UA,
        "Range": "bytes=0-4095",
        "Accept": "application/vnd.apple.mpegurl,application/octet-stream,*/*",
    }
    if extra_headers:
        headers.update({str(k): str(v) for k, v in extra_headers.items()})
    try:
        resp = _http_session().get(url, headers=headers,
                                   timeout=(4, max(4.0, timeout)),
                                   stream=True, verify=False, allow_redirects=True)
        code = resp.status_code
        ctype = (resp.headers.get("Content-Type") or "").lower()
        body = b""
        if validate_body:
            try:
                body = resp.raw.read(4096, decode_content=True) or b""
            except Exception:  # noqa: BLE001
                body = b""
        resp.close()
        if not (200 <= code < 400 or code in _PASS_UNVERIFIED):
            return False, f"http {code}"
        if code in _PASS_UNVERIFIED:
            return True, f"http {code} {ctype}（防盗链未校验正文）".strip()

        if validate_body:
            text = body.decode("utf-8", "ignore").lstrip("\ufeff \t\r\n")
            low = text[:2000].lower()
            is_hls = "mpegurl" in ctype or "m3u8" in url.lower() or \
                url.lower().split("?")[0].endswith(".m3u8")
            if is_hls and not low.startswith("#extm3u"):
                snippet = re.sub(r"\s+", " ", text[:80]).strip()
                return False, f"非 m3u8 正文: {snippet or '空正文'}"
            if (not is_hls) and low.startswith(("{", "[")):
                snippet = re.sub(r"\s+", " ", text[:80]).strip()
                return False, f"直链返回 JSON: {snippet}"
            if low.startswith(("<!doctype", "<html", "<head", "<body")):
                return False, "直链返回 HTML 页面"
            if not body:
                return False, "直链正文为空"
        return True, f"http {code} {ctype}".strip()
    except Exception as e:  # noqa: BLE001
        return False, f"{type(e).__name__}: {str(e)[:60]}"


def _sniff_page_media(url: str, timeout: float = 6.0,
                      extra_headers: dict | None = None) -> tuple[bool, str, str]:
    """parse/jx 页面 → 嗅探出可播放直链。返回 (ok, media_url, msg)。"""
    url = normalize_url(url)
    if not url:
        return False, "", "页面地址非 http"
    if is_private_host(url, resolve_dns=True):
        return False, "", "页面地址为私网/本地"
    headers = {"User-Agent": _UA, "Accept": "text/html,*/*"}
    if extra_headers:
        headers.update({str(k): str(v) for k, v in extra_headers.items()})
    try:
        resp = _http_session().get(url, headers=headers,
                                   timeout=(4, max(4.0, timeout)),
                                   stream=True, verify=False, allow_redirects=True)
        code = resp.status_code
        body = resp.raw.read(2 * 1024 * 1024, decode_content=True) or b""
        resp.close()
    except Exception as e:  # noqa: BLE001
        return False, "", f"页面请求失败 {type(e).__name__}: {str(e)[:60]}"
    if code >= 400:
        return False, "", f"页面 http {code}"
    text = body.decode("utf-8", "ignore")
    text = text.replace("\\/", "/")
    m = _MEDIA_RE.search(text)
    if not m:
        # 没有媒体地址时，登录/二维码/验证页必须单独识别，不能再按“解析型放行”
        if _LOGIN_PAGE_RE.search(text[:4000]):
            return False, "", "登录/二维码/验证页，无媒体地址"
        return False, "", "页面未嗅探到 m3u8/mp4"
    media = normalize_url(m.group(0).rstrip(","), base=url)
    if not media:
        return False, "", "嗅探到的媒体地址非法"
    ok, msg = _media_reachable(media, timeout, extra_headers=extra_headers)
    return ok, media, msg


def _raw_play_url(play_raw, unwrap: bool = True) -> str:
    """取播放返回里的 url 原值，不限协议（token/网盘/私有协议也能拿到）。

    `unwrap=False` 时保留原始 9978 proxy 地址，供上层提取代理声明的请求头。
    """
    doc = parse_result(play_raw)
    if not doc:
        return ""
    raw_url = doc.get("url")
    real = ""
    if isinstance(raw_url, str):
        real = raw_url.strip()
    elif isinstance(raw_url, list):
        for i in range(1, len(raw_url), 2):
            if str(raw_url[i] or "").strip():
                real = str(raw_url[i]).strip()
                break
        if not real and raw_url and isinstance(raw_url[0], str):
            real = raw_url[0].strip()
    elif isinstance(raw_url, dict):
        vals = raw_url.get("values") or []
        pos = int(raw_url.get("position") or 0)
        if 0 <= pos < len(vals) and str(vals[pos].get("v") or "").strip():
            real = str(vals[pos].get("v")).strip()
        elif vals:
            real = str(vals[0].get("v") or "").strip()
    play_url = str(doc.get("playUrl") or "")
    if real and not real.lower().startswith(("http://", "https://")) and play_url:
        real = play_url + real
    return unwrap_local_proxy(real) if unwrap else real


def _media_headers_for_play(play_raw) -> dict:
    """播放结果里可用于媒体请求的 header：proxy 参数 + playerContent header。"""
    raw_original = _raw_play_url(play_raw, unwrap=False)
    return {**local_proxy_request_headers(raw_original), **play_response_headers(play_raw)}


def _verify_play(step: StepResult, play_raw: str, ep_url: str,
                 timeout: float, parser_resolver=None) -> StepResult:
    """在 check_play 之后做真实可达性复核。

    口径：
    - 官方平台页优先按 parses 的 flag 调解析器，解析成功后再做直链可达性；
    - http 直链：Range 首块验证，4xx（非防盗链）判不可用；
    - parse/jx 页面：解析器失败后才退回页面嗅探；页面可达但没嗅到直链记“未验证”；
    - token/网盘/私有协议：由客户端处理，只标 media_direct=False，不判死。
    """
    if not step.ok and not step.skipped:
        return step

    doc = parse_result(play_raw)
    parse_on = _flag_on(doc.get("parse"))
    jx_on = _flag_on(doc.get("jx"))
    raw = _raw_play_url(play_raw)
    raw_original = _raw_play_url(play_raw, unwrap=False)
    media = extract_media_url(play_raw)
    media_headers = _media_headers_for_play(play_raw)
    page = raw if str(raw or "").lower().startswith(("http://", "https://")) else (ep_url or "")
    play_mode = "parse" if parse_on else ("jx" if jx_on else "direct")

    # 本地 9978 proxy 没有内层 url：桌面探针自己起了 /proxy 服务，
    # 可以按 siteKey 调源 proxy(params)。能拿到媒体响应就按 play=ok 记；
    # 服务不可用/源未实现 proxy 时才保持 skipped，避免把代理能力误判为死链。
    if is_local_proxy_url(raw_original) and raw == raw_original:
        proxy_url = raw_original
        proxy_headers = local_proxy_request_headers(proxy_url)
        try:
            local_proxy.ensure_started()
            resp = requests.get(proxy_url, headers=proxy_headers, timeout=max(1.0, timeout), stream=True)
            try:
                status = int(resp.status_code or 0)
                ctype = str(resp.headers.get("Content-Type") or "").lower()
            finally:
                resp.close()
            media_like = ctype.startswith(("video/", "audio/")) or any(
                token in ctype for token in ("mpegurl", "octet-stream", "mp2t", "dash+xml")
            )
            if status == 200 and media_like:
                return StepResult(
                    "play", True, step.ms,
                    detail=f"本地 9978 proxy 命中（{ctype.split(';')[0] or 'media'}）",
                    sample={"url": proxy_url[:200], "media_direct": False,
                            "play_mode": "proxy", "proxy_status": status},
                )
        except Exception:  # noqa: BLE001
            pass
        return StepResult(
            "play", False, step.ms,
            detail="本地代理无内层 url，探针无法验证",
            skipped="本地 proxy 缺少 url 参数",
            sample={"url": raw_original[:200], "media_direct": False,
                    "play_mode": play_mode, "proxy_unresolved": True},
        )

    # 1) 官方平台页：先按 parses.flag 调用对应解析器（VIP/DRM 页也走这条）。
    if page and not _is_direct_media(page) and parser_resolver is not None \
            and getattr(parser_resolver, "available", False):
        got = parser_resolver.resolve_any(page, timeout=timeout)
        if got.get("ok") and got.get("url"):
            return StepResult(
                "play", True, step.ms,
                detail=f"解析器 {got.get('parser', '')} 命中（{got.get('platform', '')}）",
                sample={
                    "url": got["url"], "page_url": page, "media_direct": True,
                    "play_mode": "official_parser" if got.get("platform") != "generic" else "generic_parser",
                    "parser": got.get("parser", ""),
                },
            )

    # 2) 明确直链：只有不是网页形态时才直接测；官方 HTML 页不能当直链放行。
    if media and _is_direct_media(media):
        ok, msg = _media_reachable(media, timeout, validate_body=True,
                                   extra_headers=media_headers)
        if ok:
            return StepResult("play", True, step.ms, detail=f"直链可达 {msg}",
                              sample={"url": media, "page_url": "", "media_direct": True,
                                      "play_mode": "direct"})
        return StepResult("play", False, step.ms, detail=f"直链不可达：{msg}",
                          sample={"url": media, "media_direct": False,
                                  "play_mode": "direct", "resolver_error": True})

    # 3) 非 http 的客户端专用地址（token/网盘/P2P/直播协议）
    if raw and _is_non_media_scheme(raw):
        return StepResult("play", False, step.ms,
                          detail=f"非播放协议 {raw[:40]}",
                          sample={"url": raw[:60], "media_direct": False, "play_mode": play_mode})
    if raw and not raw.lower().startswith(("http://", "https://")):
        if raw.lower().startswith(_CLIENT_PLAY_SCHEMES):
            return StepResult("play", True, step.ms,
                              detail=f"客户端专用播放地址 {raw[:40]}",
                              sample={"url": raw[:60], "media_direct": False, "play_mode": play_mode})
        return StepResult("play", False, step.ms,
                          detail=f"未知播放地址形态 {raw[:40]}",
                          sample={"url": raw[:60], "media_direct": False, "play_mode": play_mode})

    # 4) 可能是网页（官方页或 parse/jx 页）：页面嗅探兜底。
    if not page:
        return StepResult("play", False, step.ms, detail="无页面可嗅探",
                          sample={"media_direct": False, "play_mode": play_mode})
    if media and not _is_page_url(media) and not _is_direct_media(media):
        # 没有媒体后缀、也不是显式网页的 http 地址（例如 /live/123），保留旧行为交给可达性。
        ok, msg = _media_reachable(media, timeout, validate_body=True,
                                   extra_headers=media_headers)
        if ok:
            return StepResult("play", True, step.ms, detail=f"地址可达 {msg}",
                              sample={"url": media, "page_url": "", "media_direct": True,
                                      "play_mode": play_mode})
        return StepResult("play", False, step.ms, detail=f"地址不可达：{msg}",
                          sample={"url": media, "media_direct": False,
                                  "play_mode": play_mode, "resolver_error": True})

    ok, found, msg = _sniff_page_media(page, timeout, extra_headers=media_headers)
    if ok and found:
        return StepResult("play", True, step.ms, detail=f"嗅探直链可达 {msg}",
                          sample={"url": found, "page_url": page, "media_direct": True,
                                  "play_mode": play_mode})
    if (msg.startswith("页面请求失败") or msg.startswith("页面 http")
            or msg.startswith("登录/") or msg.startswith("页面地址")):
        return StepResult("play", False, step.ms, detail=f"页面不可播放：{msg}",
                          sample={"url": page[:200], "page_url": page, "media_direct": False,
                                  "play_mode": play_mode})
    return StepResult("play", False, step.ms,
                      skipped=f"播放页待验证（未嗅到直链）：{msg}",
                      detail=f"页面可达但未验证：{msg}",
                      sample={"url": page[:200], "page_url": page, "media_direct": False,
                              "play_mode": play_mode})



def default_base_root() -> str:
    """VENDOR 补丁 P1：返回包含 base/ 的目录（新布局为 script/vendor）。

    优先环境变量 SD_BASE_ROOT；否则按 vendor 布局向上推：
    script/vendor/spider_doctor/core → ../.. = script/vendor。
    SD_BASE_ROOT 兼容传项目根：use_project_base 会自动解析到 script/vendor。
    """
    env = os.environ.get("SD_BASE_ROOT")
    if env:
        return env
    return os.path.abspath(
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
    )


def probe_site(site: SiteDef, config_jar: str = "", timeout: float = 30.0,
               search_word: str = "爱", do_search: bool = True,
               base_root: str | None = None, parser_resolver=None,
               progress_cb=None, search_words: list[str] | None = None) -> SiteReport:
    """单源真测活。任何一级异常都不中断整体。

    progress_cb 可选：每完成一个步骤会收到当前 SiteReport；ScriptProbe 用它
    在整源超时后保留已完成步骤，避免把 partial 结果整条丢掉。
    """
    rep = SiteReport(key=site.key, name=site.name, kind=site.kind, api=site.api, ext=site.ext)
    rep.steps = _ProgressSteps(rep, progress_cb)

    if site.kind == "py":
        return _probe_dynamic(rep, site, "py", timeout, search_word, do_search, base_root,
                              parser_resolver=parser_resolver, search_words=search_words)
    if site.kind == "js":
        return _probe_dynamic(rep, site, "js", timeout, search_word, do_search, base_root,
                              parser_resolver=parser_resolver, search_words=search_words)
    if site.kind == "jar":
        return _probe_jar(rep, site, config_jar)
    rep.load_error = f"不支持的源形态: kind={site.kind} api={site.api[:80]}"
    return rep


# ---------------- py / js 动态测活 ----------------

def _run_play_candidates(play_fn, candidates, timeout: float,
                         tried: list, parser_resolver=None) -> StepResult:
    """抗抖动：逐条线路验证，第一条通过即返回；两条都失败返回最后一次的失败结果。

    play_fn(flag, ep_url) -> (raw, ms, err)
    """
    last: StepResult | None = None
    for index, (flag, ep_url) in enumerate(candidates, start=1):
        try:
            raw, ms, err = play_fn(flag, ep_url)
        except Exception as e:  # noqa: BLE001
            raw, ms, err = "", 0, f"{type(e).__name__}: {e}"
        step = check_play(raw, err, ms)
        if step.ok or step.skipped:
            step = _verify_play(step, raw, ep_url, timeout, parser_resolver=parser_resolver)
        if isinstance(step.sample, dict):
            step.sample.setdefault("media_headers", _media_headers_for_play(raw))
        sample = step.sample if isinstance(step.sample, dict) else {}
        tried.append({
            "flag": flag[:24], "url": (ep_url or "")[:140],
            "ep_raw": (ep_url or "")[:140],
            "ok": bool(step.ok), "msg": (step.detail or step.error or "")[:80],
            "mode": sample.get("play_mode", ""),
            "resolved": sample.get("url", "")[:140] if step.ok else "",
            "resolver_error": bool(sample.get("resolver_error")),
        })
        if step.ok:
            return step
        last = step
        if index < len(candidates):
            continue
    return last or StepResult("play", False, detail="无可用播放线路")


def _detail_direct_play(detail_raw: str, timeout: float) -> StepResult | None:
    """detail 已给出直链时，直接验证该直链。

    背景：drpy/cat 源常见形态是 detailContent 里就带了 m3u8 直链（play_url 字段），
    但 play() 只是把集数 id 交给官方解析器。旧逻辑只认 play() 的返回值，
    这类站会停在 "parser_no_url" → play=nt → 低于 usable 阈值，被误判为不可用。
    这里在 play 失败后回读 detail 原始 JSON 里的直链，用 Range+正文校验实测一次。
    """
    urls: list[str] = []
    # API 返回常把 `/` 转义成 `\/`，先解一层再匹配
    text = (detail_raw or "").replace("\\/", "/")
    for m in _MEDIA_RE.finditer(text):
        cand = normalize_url(m.group(0).replace("\\/", "/"))
        if not cand or cand in urls:
            continue
        urls.append(cand)
        if len(urls) >= 3:
            break
    for url in urls:
        ok, msg = _media_reachable(url, timeout=timeout, validate_body=True)
        if not ok:
            continue
        return StepResult(
            "play", True, detail=f"detail 直链验证通过（{msg}）",
            sample={"play_mode": "detail_direct", "url": url,
                    "media_direct": True, "verified": "body"},
        )
    return None


_HOME_DIAG_KEYS = ("pdfa", "解析", "class", "Error", "error", "失败", "denied", "403",
                   "404", "timeout", "超时", "undefined", "null", "select", "规则")


def _home_diag(stderr_text: str, home_raw: str) -> str:
    """从驱动 stderr + home 原始返回中压出可读诊断，供 probe_errors.home_diag 使用。"""
    parts: list[str] = []
    for line in (stderr_text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        if any(k in line for k in _HOME_DIAG_KEYS):
            parts.append(re.sub(r"\s+", " ", line)[:160])
    # 只保留最后 4 条特征行，避免把整段驱动日志灌进缓存
    diag = " | ".join(parts[-4:])
    raw = re.sub(r"\s+", " ", (home_raw or "")).strip()
    if raw:
        diag = f"{diag} | home_raw={raw[:160]}" if diag else f"home_raw={raw[:200]}"
    return diag[:600]


def _step_ok(rep: SiteReport, name: str) -> bool:
    return any(getattr(s, "name", "") == name and bool(getattr(s, "ok", False))
               for s in (getattr(rep, "steps", None) or []))


def _probe_dynamic(rep: SiteReport, site: SiteDef, runtime: str, timeout: float,
                   search_word: str, do_search: bool, base_root: str | None = None,
                   parser_resolver=None,
                   search_words: list[str] | None = None) -> SiteReport:
    t0 = time.monotonic()
    try:
        if runtime == "py":
            from ..runtimes.py_runtime import PyRuntime

            def py_new():
                return PyRuntime(site.api, site.key, site.ext, timeout=timeout,
                                 base_root=base_root or default_base_root())

            rt = py_new()
        else:
            from ..runtimes.js_runtime import JsRuntime
            rt = JsRuntime(site.api, site.key, site.ext, timeout=max(timeout, 60),
                           api_base=getattr(site, "api_base", "") or "")
    except Exception as e:  # noqa: BLE001
        rep.load_ms = int((time.monotonic() - t0) * 1000)
        rep.load_error = f"{type(e).__name__}: {e}"
        return rep

    rep.load_ms = int((time.monotonic() - t0) * 1000)
    # 9978 /proxy 的真实服务：无内层 url 时回调当前站点运行时的 proxy(params)。
    # 端口/地址通过 SD_PROXY_BASE 传给 js 子进程和 Python proxyUrl。
    local_proxy.ensure_started()

    def proxy_resolver(params: dict):
        raw, _, err = rt.proxy(params)
        if err:
            return [502, "text/plain; charset=utf-8", f"proxy failed: {err}"]
        try:
            return json.loads(raw) if isinstance(raw, str) and raw else raw
        except Exception:  # noqa: BLE001
            return [200, "text/plain; charset=utf-8", raw]

    local_proxy.register_resolver(site.key, proxy_resolver)
    # 单步预算：整源 90s 时单步最多 20s，任意一步卡死不会吃完整个 source 预算。
    step_timeout = max(12.0, min(30.0, float(timeout) * 0.6))
    deadline = t0 + float(timeout)
    if runtime == "js":
        try:
            return _probe_js(rep, site, rt, search_word, do_search, timeout,
                             parser_resolver=parser_resolver, search_words=search_words)
        finally:
            try:
                local_proxy.unregister_resolver(site.key)
            except Exception:  # noqa: BLE001
                pass
            try:
                rt.destroy()
            except Exception:  # noqa: BLE001
                pass

    # init 也可能因源在 init 里做登录/拉密钥而超时；第一次超时换新运行时重试一次。
    init_err = None
    for attempt in range(2):
        try:
            cap = max(1.0, deadline - time.monotonic())
            if getattr(rt, "call_timeout", None):
                rt.call_timeout = min(float(rt.call_timeout), cap)
            rt.init(site.ext)
            init_err = None
            break
        except Exception as e:  # noqa: BLE001
            init_err = e
            if attempt == 0 and "RuntimeTimeout" in str(e):
                log.warning("py init 超时，重启运行时重试（source=%s）", site.key)
                try:
                    rt.destroy()
                except Exception:  # noqa: BLE001
                    pass
                try:
                    rt = py_new()
                except Exception as new_error:  # noqa: BLE001
                    init_err = new_error
                    break
                continue
            break
    if init_err is not None:
        rep.load_error = f"init 失败: {type(init_err).__name__}: {init_err}"
        try:
            local_proxy.unregister_resolver(site.key)
        except Exception:  # noqa: BLE001
            pass
        try:
            rt.destroy()
        except Exception:  # noqa: BLE001
            pass
        return rep

    # searchable=0 表示客户端搜索入口关闭；此时不要把 search 当成失败，
    # 否则 detail/play 已验证的源会被硬压到 630 以下。后面显式补一个 nt 步骤。
    do_search = bool(do_search and getattr(site, "searchable", None) != 0)

    def py_call(method: str, *args):
        """调用 py 源码；单步 RuntimeTimeout 时重启一次运行时并重试该步。

        FongMi 每个源有独立运行时，单次调用卡死不该把后续 category/detail/search
        全部判死。这里丢旧实例、重新加载并 init，然后只重试当前步骤；重启失败
        才保留原超时错误，由 checker 标记 skipped。
        单步同时受 step_timeout 与整源 deadline 限制，避免重启/重试越过总预算。
        """
        nonlocal rt
        remaining = deadline - time.monotonic()
        if remaining <= 2.0:
            return None, 0, "RuntimeTimeout: 整源预算已耗尽"
        effective = min(step_timeout, remaining)
        old_call_timeout = getattr(rt, "call_timeout", None)
        if old_call_timeout:
            rt.call_timeout = min(float(old_call_timeout), effective)
        try:
            result = getattr(rt, method)(*args)
        finally:
            if old_call_timeout:
                rt.call_timeout = old_call_timeout
        err = str(result[2] or "")
        if "RuntimeTimeout" not in err:
            return result
        # 剩余预算不足以再跑一轮 init + 同一步时，保留这次超时，后续步骤会快速
        # 返回 broken，不再无限重启。
        if deadline - time.monotonic() <= step_timeout * 1.3:
            return result
        log.warning("py 步骤 %s 超时，重启运行时重试（source=%s）", method, site.key)
        try:
            rt.destroy()
        except Exception:  # noqa: BLE001
            pass
        try:
            rt = py_new()
            cap = max(1.0, deadline - time.monotonic())
            if getattr(rt, "call_timeout", None):
                rt.call_timeout = min(float(rt.call_timeout), cap)
            rt.init(site.ext)
        except Exception as e:  # noqa: BLE001
            log.warning("py 运行时重启失败，保留超时结果: %s", e)
            return result
        if deadline - time.monotonic() <= 2.0:
            return result
        retry_old = getattr(rt, "call_timeout", None)
        if retry_old:
            rt.call_timeout = min(float(retry_old), min(step_timeout, deadline - time.monotonic()))
        try:
            return getattr(rt, method)(*args)
        finally:
            if retry_old:
                rt.call_timeout = retry_old

    # ---- 级 1：home ----
    home_raw, home_ms, home_err = py_call("home_content", True)
    # homeContent 已给出 class/list 时，homeVideoContent 只影响首页推荐位，
    # 对分类/详情链路没有价值；低配源上它经常是最慢的一步，直接跳过可省 15~20s。
    home_doc = parse_result(home_raw) or {}
    if get_list(home_doc) or home_doc.get("class"):
        video_raw, video_ms, video_err = "", 0, None
    else:
        video_raw, video_ms, video_err = py_call("home_video_content")
    h = check_home(home_raw, video_raw, home_err, video_err, home_ms, video_ms)
    rep.steps.append(h)

    doc = parse_result(home_raw) or parse_result(video_raw)
    vdoc = parse_result(video_raw)
    if get_list(vdoc):
        doc = {**doc, "list": get_list(vdoc)}
    classes = doc.get("class") or []
    # home 有 list 但没 class：首页可展示，分类层会 skipped，仍可走 search 兜底；
    # check_home 已把这种形态记为 ok + home_list_only，不再在这里强制降级。

    # ---- 级 2：category（home/class 可用才测；取不到就降级，不再整个中断） ----
    cat_items: list = []
    if h.ok and classes:
        # 第一个分类经常是空壳（公告/最近更新），只测 classes[0] 会把有内容的
        # 源误判成 category fail。最多试 3 个，拿到第一条可用条目即停。
        final_cat = None
        for cls in classes[:3]:
            tid = str(cls.get("type_id") or "").strip()
            if not tid:
                continue
            cat_raw, cat_ms, cat_err = py_call("category_content", tid, "1", {})
            final_cat = check_category(cat_raw, cat_err, cat_ms)
            if final_cat.ok:
                items = get_list(parse_result(cat_raw))
                if items:
                    cat_items = items
                    break
            elif "RuntimeTimeout" in str(final_cat.error or ""):
                # 运行时已经 broken，换下一个分类只会立即失败；保留本次超时结果。
                break
        if final_cat is not None:
            if not cat_items and final_cat.ok:
                final_cat.ok = False
                final_cat.error = "前 3 个分类均无条目"
            rep.steps.append(final_cat)
        else:
            rep.steps.append(StepResult(
                "category", False, skipped="home class 无有效 type_id",
            ))
    else:
        rep.steps.append(StepResult(
            "category", False,
            skipped="home 未通过，未测分类" if not h.ok else "home 无 class，未测分类",
        ))

    # ---- vid 来源：category 优先，取不到用 search 兜底（这是让 d/p/s 可用站点能被识别出来的关键） ----
    vid, note = pick_target(cat_items) if cat_items else (None, "")
    folder_mode = note.startswith("folder")
    search_step = None
    if not vid and do_search:
        s_raw, s_ms, s_err = py_call("search_content", search_word, False)
        search_step = check_search(s_raw, s_err, s_ms)
        rep.steps.append(search_step)
        vid, note = pick_target(get_list(parse_result(s_raw)))
        folder_mode = note.startswith("folder")

    # ---- 级 3：detail ----
    detail_raw = ""
    if not vid:
        rep.steps.append(StepResult("detail", False, skipped=f"无可用条目（{note or 'category/search 均无结果'}）"))
        rep.steps.append(StepResult("play", False, skipped="detail 未执行"))
    else:
        det_raw, det_ms, det_err = py_call("detail_content", [vid])
        d = check_detail(det_raw, det_err, det_ms, folder_mode)
        d.detail = f"{note} → {d.detail}"
        rep.steps.append(d)
        if d.ok and not folder_mode:
            # 详情线路池必须在 play 之前落盘：即便 play 阶段只取到 2 条/因为编码集
            # 一条都没测，4K 探测仍然需要完整的原始线路去做 fresh resolve。
            rep.play_lines = extract_play_lines(det_raw)
            rep.play_candidates_all = extract_play_candidates_all(det_raw)
            # ---- 级 4：play（抗抖动：最多 2 条不同线路，任一通过即 ok） ----
            cands = extract_playable_candidates(det_raw, 2)
            if not cands:
                rep.steps.append(StepResult("play", False, detail="detail 中无可播放集"))
            else:
                ps = _run_play_candidates(
                    lambda f, e: py_call("player_content", f, e, []), cands, timeout, rep.play_tried,
                    parser_resolver=parser_resolver)
                rep.steps.append(ps)
                rep.play_url = (ps.sample or {}).get("url", "") if ps.ok else ""
                sample = ps.sample if isinstance(ps.sample, dict) else {}
                rep.play_page_url = sample.get("page_url", "") or (cands[0][1] if ps.skipped else "")
                rep.play_mode = sample.get("play_mode", "")
                rep.play_parser = sample.get("parser", "")
                rep.play_headers = sample.get("media_headers") or {}
                rep.sniff_required = not rep.play_url and bool(rep.play_page_url)
                if ps.ok:
                    rep.media_direct = bool(sample.get("media_direct", True))
        else:
            rep.steps.append(StepResult("play", False, skipped="detail 未通过"))

    # ---- 级 5：search（与 detail 独立，detail 挂了也要测；前面已兜底跑过就不再重复） ----
    if do_search and search_step is None:
        # 首个搜索词空列表时，若 detail/play 已经实测通过，再用备用词试一次：
        # 这类源不是搜索失效，而是默认词命中不了；对前两步都没过的源不再多花预算。
        words = [search_word]
        if _step_ok(rep, "detail") and _step_ok(rep, "play"):
            words += [w for w in (search_words or []) if w and w != search_word]
        last_step = None
        for word in dict.fromkeys(words):
            s_raw, s_ms, s_err = py_call("search_content", word, False)
            last_step = check_search(s_raw, s_err, s_ms)
            if last_step.ok or (last_step.sample or {}).get("search_outcome") != "empty":
                break
        if last_step is not None:
            rep.steps.append(last_step)
    elif not do_search and search_step is None:
        rep.steps.append(StepResult("search", False, skipped="searchable=0，未测搜索"))
    try:
        local_proxy.unregister_resolver(site.key)
    except Exception:  # noqa: BLE001
        pass
    try:
        rt.destroy()
    except Exception:  # noqa: BLE001
        pass
    return rep


# ---------------- js 批量测活 ----------------
# JsRuntime 是常驻 runner 协议：同一站点的 init 状态、cookie、local 和模块级变量
# 跨调用保留，因此 _probe_js 只在开头 init 一次。
# （init 里拉取的密钥/模块级变量会丢）。因此 js 的多步调用必须按依赖分批，
# 每批以 init 开头、批内用 call_many 一次往返完成，批间结果回填下一批参数。

def _probe_js(rep: SiteReport, site: SiteDef, rt, search_word: str, do_search: bool,
              timeout: float = 30.0, parser_resolver=None,
              search_words: list[str] | None = None) -> SiteReport:
    from ..runtimes.js_runtime import JsRuntimeError

    do_search = bool(do_search and getattr(site, "searchable", None) != 0)
    init_call = ("init", {"api": site.api, "apiBase": getattr(site, "api_base", "") or "",
                         "siteKey": site.key, "ext": site.ext or ""})

    def _transport_error(err: object) -> bool:
        text = str(err or "")
        return any(marker in text for marker in ("超时", "已退出", "broken", "stdin 不可用"))

    def batch(calls: list[tuple[str, dict]], retry: bool = True) -> list[dict]:
        try:
            return rt.call_many(calls)
        except JsRuntimeError as e:
            # runner 超时/退出是传输层问题，不代表源本身失效；重置进程后
            # 带上 init 重放当前这一批，避免后续 category/detail/search 全部判死。
            if retry and _transport_error(e):
                log.warning("js runner 异常，重置后重试当前批次（source=%s）: %s", site.key, e)
                try:
                    rt.reset()
                except Exception as reset_error:  # noqa: BLE001
                    log.warning("js runner 重置失败: %s", reset_error)
                retry_calls = list(calls)
                if not retry_calls or retry_calls[0][0] != "init":
                    retry_calls.insert(0, init_call)
                return batch(retry_calls, retry=False)
            # 整批失败：为每个调用生成失败占位，错误由各 check_* 呈现
            n = len(calls)
            return [{"raw": "", "ms": 0, "err": str(e)}] * n

    def one(fn: str, args: list) -> dict:
        """单次调用；init 只在开头执行一次，后续复用常驻 runner 状态。"""
        r = batch([("call", {"fn": fn, "args": args})])
        return r[0] if r else {"raw": "", "ms": 0, "err": "runner 无响应"}

    # ---- 批 1：init（只一次）+ home + homeVod ----
    r1 = batch([
        ("init", {"api": site.api, "apiBase": getattr(site, "api_base", "") or "",
                  "siteKey": site.key, "ext": site.ext or ""}),
        ("call", {"fn": "home", "args": [True]}),
        ("call", {"fn": "homeVod", "args": []}),
    ])
    if r1[0].get("err"):
        rep.load_error = f"init 失败: {r1[0]['err']}"
        return rep
    # drpy 新版驱动会 import ./drpy-core-lite.min.js；部分订阅源仓库根本没放这个文件，
    # 初始化时 模板 为 null/undefined，随后 getMubans 抛错，home 只能返回 {"class":[]}。
    # 这是“驱动依赖缺失”，不是站点内容失效。把 stderr 里的特征提升为 load_error，
    # 避免缓存里只剩一句含糊的“class 为空”。
    _stderr = ""
    try:
        _stderr = rt._stderr_text(1200) if hasattr(rt, "_stderr_text") else ""
    except Exception:
        _stderr = ""
    if "getMubans" in _stderr or ("drpy-core-lite" in _stderr and "import fail" in _stderr):
        rep.load_error = "驱动依赖缺失(drpy-core-lite): " + _stderr.replace("\n", " | ")[:600]
        return rep
    home_raw, video_raw = r1[1].get("raw") or "", r1[2].get("raw") or ""
    h = check_home(home_raw, video_raw, r1[1].get("err"), r1[2].get("err"),
                   r1[1].get("ms", 0), r1[2].get("ms", 0))
    rep.steps.append(h)

    doc = parse_result(home_raw) or parse_result(video_raw)
    vdoc = parse_result(video_raw)
    if get_list(vdoc):
        doc = {**doc, "list": get_list(vdoc)}
    classes = doc.get("class") or []
    # 同上：list-only home 是可用形态，不再强制 h.ok=False。

    # home 没出 class 时补诊断：drpy 驱动会把“选择器命中 0 条 / 规则抛错 / 首页被拦”
    # 打到 stderr（如 pdfa解析.nav-list=>0）。只留特征行，便于区分改版/失效/真死。
    if not h.ok or not classes:
        try:
            _tail = rt._stderr_text(1500) if hasattr(rt, "_stderr_text") else ""
        except Exception:  # noqa: BLE001
            _tail = ""
        rep.home_diag = _home_diag(_tail, home_raw)

    # ---- 级 2：category（失败只降级，不中断） ----
    cat_items: list = []
    if h.ok and classes:
        final_cat = None
        for cls in classes[:3]:
            tid = str(cls.get("type_id") or "").strip()
            if not tid:
                continue
            cat_r = one("category", [tid, "1", True, {}])
            final_cat = check_category(cat_r.get("raw") or "", cat_r.get("err"), cat_r.get("ms", 0))
            if final_cat.ok:
                items = get_list(parse_result(cat_r.get("raw") or ""))
                if items:
                    cat_items = items
                    break
            elif "RuntimeTimeout" in str(final_cat.error or ""):
                break
        if final_cat is not None:
            if not cat_items and final_cat.ok:
                final_cat.ok = False
                final_cat.error = "前 3 个分类均无条目"
            rep.steps.append(final_cat)
        else:
            rep.steps.append(StepResult(
                "category", False, skipped="home class 无有效 type_id",
            ))
    else:
        rep.steps.append(StepResult(
            "category", False,
            skipped="home 未通过，未测分类" if not h.ok else "home 无 class，未测分类",
        ))

    # ---- vid 来源：category 优先，取不到用 search 兜底 ----
    vid, note = pick_target(cat_items) if cat_items else (None, "")
    folder_mode = note.startswith("folder")
    search_step = None
    if not vid and do_search:
        s_r = one("search", [search_word, False, "1"])
        search_step = check_search(s_r.get("raw") or "", s_r.get("err"), s_r.get("ms", 0))
        rep.steps.append(search_step)
        vid, note = pick_target(get_list(parse_result(s_r.get("raw") or "")))
        folder_mode = note.startswith("folder")

    # ---- 级 3：detail ----
    if not vid:
        rep.steps.append(StepResult("detail", False, skipped=f"无可用条目（{note or 'category/search 均无结果'}）"))
        rep.steps.append(StepResult("play", False, skipped="detail 未执行"))
    else:
        d_r = one("detail", [[vid]])
        d = check_detail(d_r.get("raw") or "", d_r.get("err"), d_r.get("ms", 0), folder_mode)
        d.detail = f"{note} → {d.detail}"
        rep.steps.append(d)
        det_js_raw = d_r.get("raw") or ""
        cands = extract_playable_candidates(det_js_raw, 2) if (d.ok and not folder_mode) else []
        if d.ok and not folder_mode:
            # 和 py 一样：完整线路池先落盘，避免 play 只测 0~2 条时 4K 看不到全量
            rep.play_lines = extract_play_lines(det_js_raw)
            rep.play_candidates_all = extract_play_candidates_all(det_js_raw)
            if cands:
                # play（最多 2 条不同线路）与 search 合批，只启动一次 runner；
                # 两条 play 在同一批里执行，但判定按顺序"第一条通过即停"，后面的结果忽略。
                calls: list[tuple[str, dict]] = []
                calls.extend(("call", {"fn": "play", "args": [flag, ep, []]}) for flag, ep in cands)
                need_search = bool(do_search and search_step is None)
                if need_search:
                    calls.append(("call", {"fn": "search", "args": [search_word, False, "1"]}))
                r = batch(calls)
                for i, (flag, ep_url) in enumerate(cands, start=1):
                    play_r = r[i - 1] if i - 1 < len(r) else {}
                    ps = check_play(play_r.get("raw") or "", play_r.get("err"), play_r.get("ms", 0))
                    if ps.ok or ps.skipped:
                        ps = _verify_play(ps, play_r.get("raw") or "", ep_url, timeout,
                                          parser_resolver=parser_resolver)
                    sample = ps.sample if isinstance(ps.sample, dict) else {}
                    rep.play_tried.append({
                        "flag": flag[:24], "url": (ep_url or "")[:140],
                        "ep_raw": (ep_url or "")[:140],
                        "ok": bool(ps.ok), "msg": (ps.detail or ps.error or "")[:80],
                        "mode": sample.get("play_mode", ""),
                        "resolved": sample.get("url", "")[:140] if ps.ok else "",
                        "resolver_error": bool(sample.get("resolver_error")),
                    })
                    if ps.ok:
                        break
                # play 没能证明可播（解析器无 url / 只有集数 id）时，回读 detail 里的直链兜底实测
                if not ps.ok and not ps.skipped:
                    fb = _detail_direct_play(det_js_raw, timeout)
                    if fb is not None:
                        rep.play_tried.append({
                            "flag": "detail_direct", "url": (fb.sample or {}).get("url", "")[:140],
                            "ep_raw": "", "ok": True, "msg": (fb.detail or "")[:80],
                            "mode": "detail_direct",
                            "resolved": (fb.sample or {}).get("url", "")[:140],
                            "resolver_error": False,
                        })
                        ps = fb
                rep.steps.append(ps)
                rep.play_url = (ps.sample or {}).get("url", "") if ps.ok else ""
                sample = ps.sample if isinstance(ps.sample, dict) else {}
                rep.play_page_url = sample.get("page_url", "") or (cands[0][1] if ps.skipped else "")
                rep.play_mode = sample.get("play_mode", "")
                rep.play_parser = sample.get("parser", "")
                rep.play_headers = sample.get("media_headers") or {}
                rep.sniff_required = not rep.play_url and bool(rep.play_page_url)
                if ps.ok:
                    rep.media_direct = bool(sample.get("media_direct", True))
                if need_search:
                    s_r = r[len(cands)]
                    last = check_search(s_r.get("raw") or "", s_r.get("err"), s_r.get("ms", 0))
                    if ((last.sample or {}).get("search_outcome") == "empty"
                            and _step_ok(rep, "detail") and _step_ok(rep, "play")):
                        for word in (search_words or []):
                            if not word or word == search_word:
                                continue
                            last_r = one("search", [word, False, "1"])
                            last = check_search(last_r.get("raw") or "", last_r.get("err"), last_r.get("ms", 0))
                            if last.ok or (last.sample or {}).get("search_outcome") != "empty":
                                break
                    rep.steps.append(last)
                    search_step = True   # 标记已测，避免后面重复
            else:
                # detail 里没有可调 play 的集数引用，但可能本身就有直链
                fb = _detail_direct_play(det_js_raw, timeout)
                if fb is not None:
                    rep.play_tried.append({
                        "flag": "detail_direct", "url": (fb.sample or {}).get("url", "")[:140],
                        "ep_raw": "", "ok": True, "msg": (fb.detail or "")[:80],
                        "mode": "detail_direct",
                        "resolved": (fb.sample or {}).get("url", "")[:140],
                        "resolver_error": False,
                    })
                    rep.steps.append(fb)
                    rep.play_url = (fb.sample or {}).get("url", "")
                    rep.play_mode = "detail_direct"
                    rep.media_direct = True
                else:
                    rep.steps.append(StepResult("play", False, detail="detail 中无可播放集"))
        else:
            rep.steps.append(StepResult("play", False, skipped="detail 未通过"))

    # ---- 级 5：search（与 detail 独立；前面已测就不重复） ----
    if do_search and search_step is None:
        words = [search_word]
        if _step_ok(rep, "detail") and _step_ok(rep, "play"):
            words += [w for w in (search_words or []) if w and w != search_word]
        last = None
        for word in dict.fromkeys(words):
            s_r = one("search", [word, False, "1"])
            last = check_search(s_r.get("raw") or "", s_r.get("err"), s_r.get("ms", 0))
            if last.ok or (last.sample or {}).get("search_outcome") != "empty":
                break
        if last is not None:
            rep.steps.append(last)
    elif not do_search and search_step is None:
        rep.steps.append(StepResult("search", False, skipped="searchable=0，未测搜索"))
    return rep


# ---------------- jar 静态验证 ----------------

def _probe_jar(rep: SiteReport, site: SiteDef, config_jar: str) -> SiteReport:
    jar_url = resolve_jar(site.jar, config_jar)
    if not jar_url:
        rep.load_error = "csp_ 源但无 jar 地址（站点 jar 与全局 spider 均为空）"
        return rep
    class_name = site.api.split("csp_", 1)[1].split("?")[0].strip()
    if not class_name:
        rep.load_error = f"api 无法解析类名: {site.api[:60]}"
        return rep
    rep.api = f"{site.api} @ {jar_url[:80]}"
    result = static_check_jar(jar_url, class_name)
    rep.load_ms = 0
    if result["ok"]:
        rep.steps.append(StepResult(
            "home", True, detail=f"静态验证通过: {result.get('sha256')} size={result.get('size')}",
        ))
        rep.steps.append(StepResult("category", False, skipped="jar 源需 Android 运行时，v1 仅静态验证"))
    else:
        rep.load_error = result["detail"]
    return rep


# ---------------- 批量 ----------------

def probe_many(sites: list[SiteDef], config_jar: str = "", timeout: float = 30.0,
               search_word: str = "爱", do_search: bool = True, continue_on_error: bool = True,
               base_root: str | None = None, search_words: list[str] | None = None):
    """批量测活，生成器逐个产出 SiteReport。"""
    for site in sites:
        try:
            rep = probe_site(site, config_jar=config_jar, timeout=timeout, search_word=search_word,
                             do_search=do_search, base_root=base_root, search_words=search_words)
        except Exception as e:  # noqa: BLE001
            log.exception("probe %s 异常", site.key)
            rep = SiteReport(key=site.key, name=site.name, kind=site.kind, api=site.api, load_error=f"{type(e).__name__}: {e}")
        yield rep

