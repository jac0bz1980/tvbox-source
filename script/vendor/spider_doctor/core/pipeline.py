"""测活管线：把 SiteDef 交给对应运行时，跑四级链路 + 搜索，产出 SiteReport。"""

from __future__ import annotations

import logging
import os
import re
import time

import requests

from script.utils.url_safety import is_private_host, normalize_url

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
    parse_result,
    pick_target,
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
                     validate_body: bool = False) -> tuple[bool, str]:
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
    try:
        resp = requests.get(url, headers=headers, timeout=(4, max(4.0, timeout)),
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


def _sniff_page_media(url: str, timeout: float = 6.0) -> tuple[bool, str, str]:
    """parse/jx 页面 → 嗅探出可播放直链。返回 (ok, media_url, msg)。"""
    url = normalize_url(url)
    if not url:
        return False, "", "页面地址非 http"
    if is_private_host(url, resolve_dns=True):
        return False, "", "页面地址为私网/本地"
    headers = {"User-Agent": _UA, "Accept": "text/html,*/*"}
    try:
        resp = requests.get(url, headers=headers, timeout=(4, max(4.0, timeout)),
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
    ok, msg = _media_reachable(media, timeout)
    return ok, media, msg


def _raw_play_url(play_raw) -> str:
    """取播放返回里的 url 原值，不限协议（token/网盘/私有协议也能拿到）。"""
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
    return real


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
    media = extract_media_url(play_raw)
    page = raw if str(raw or "").lower().startswith(("http://", "https://")) else (ep_url or "")
    play_mode = "parse" if parse_on else ("jx" if jx_on else "direct")

    # 1) 官方平台页：先按 parses.flag 调用对应解析器（VIP/DRM 页也走这条）。
    if page and not _is_direct_media(page) and parser_resolver is not None \
            and getattr(parser_resolver, "available", False):
        got = parser_resolver.resolve(page, timeout=timeout)
        if got.get("ok") and got.get("url"):
            return StepResult(
                "play", True, step.ms,
                detail=f"官方平台解析器 {got.get('parser', '')} 命中",
                sample={
                    "url": got["url"], "page_url": page, "media_direct": True,
                    "play_mode": "official_parser", "parser": got.get("parser", ""),
                },
            )

    # 2) 明确直链：只有不是网页形态时才直接测；官方 HTML 页不能当直链放行。
    if media and _is_direct_media(media):
        ok, msg = _media_reachable(media, timeout, validate_body=True)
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
        ok, msg = _media_reachable(media, timeout, validate_body=True)
        if ok:
            return StepResult("play", True, step.ms, detail=f"地址可达 {msg}",
                              sample={"url": media, "page_url": "", "media_direct": True,
                                      "play_mode": play_mode})
        return StepResult("play", False, step.ms, detail=f"地址不可达：{msg}",
                          sample={"url": media, "media_direct": False,
                                  "play_mode": play_mode, "resolver_error": True})

    ok, found, msg = _sniff_page_media(page, timeout)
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
               base_root: str | None = None, parser_resolver=None) -> SiteReport:
    """单源真测活。任何一级异常都不中断整体。"""
    rep = SiteReport(key=site.key, name=site.name, kind=site.kind, api=site.api, ext=site.ext)

    if site.kind == "py":
        return _probe_dynamic(rep, site, "py", timeout, search_word, do_search, base_root,
                              parser_resolver=parser_resolver)
    if site.kind == "js":
        return _probe_dynamic(rep, site, "js", timeout, search_word, do_search, base_root,
                              parser_resolver=parser_resolver)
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


def _probe_dynamic(rep: SiteReport, site: SiteDef, runtime: str, timeout: float,
                   search_word: str, do_search: bool, base_root: str | None = None,
                   parser_resolver=None) -> SiteReport:
    t0 = time.monotonic()
    try:
        if runtime == "py":
            from ..runtimes.py_runtime import PyRuntime
            rt = PyRuntime(site.api, site.key, site.ext, timeout=timeout,
                           base_root=base_root or default_base_root())
        else:
            from ..runtimes.js_runtime import JsRuntime
            rt = JsRuntime(site.api, site.key, site.ext, timeout=max(timeout, 60))
    except Exception as e:  # noqa: BLE001
        rep.load_ms = int((time.monotonic() - t0) * 1000)
        rep.load_error = f"{type(e).__name__}: {e}"
        return rep

    rep.load_ms = int((time.monotonic() - t0) * 1000)
    if runtime == "js":
        return _probe_js(rep, site, rt, search_word, do_search, timeout,
                         parser_resolver=parser_resolver)
    try:
        rt.init(site.ext)
    except Exception as e:  # noqa: BLE001
        rep.load_error = f"init 失败: {type(e).__name__}: {e}"
        return rep

    # ---- 级 1：home ----
    home_raw, home_ms, home_err = rt.home_content(True)
    video_raw, video_ms, video_err = rt.home_video_content()
    h = check_home(home_raw, video_raw, home_err, video_err, home_ms, video_ms)
    rep.steps.append(h)

    doc = parse_result(home_raw) or parse_result(video_raw)
    vdoc = parse_result(video_raw)
    if get_list(vdoc):
        doc = {**doc, "list": get_list(vdoc)}
    classes = doc.get("class") or []
    if h.ok and not classes:
        # home 有数据但没 class：首页本身可用，只是进不了分类——不判死，交给 search 兜底
        h.ok = False
        h.error = "home 无 class，改走 search 兜底"

    # ---- 级 2：category（home/class 可用才测；取不到就降级，不再整个中断） ----
    cat_items: list = []
    if h.ok and classes:
        tid = str(classes[0].get("type_id") or "")
        cat_raw, cat_ms, cat_err = rt.category_content(tid, "1", {})
        c = check_category(cat_raw, cat_err, cat_ms)
        rep.steps.append(c)
        if c.ok:
            cat_items = get_list(parse_result(cat_raw))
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
        s_raw, s_ms, s_err = rt.search_content(search_word, False)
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
        det_raw, det_ms, det_err = rt.detail_content([vid])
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
                    lambda f, e: rt.player_content(f, e, []), cands, timeout, rep.play_tried,
                    parser_resolver=parser_resolver)
                rep.steps.append(ps)
                rep.play_url = (ps.sample or {}).get("url", "") if ps.ok else ""
                sample = ps.sample if isinstance(ps.sample, dict) else {}
                rep.play_page_url = sample.get("page_url", "") or (cands[0][1] if ps.skipped else "")
                rep.play_mode = sample.get("play_mode", "")
                rep.play_parser = sample.get("parser", "")
                rep.sniff_required = not rep.play_url and bool(rep.play_page_url)
                if ps.ok:
                    rep.media_direct = bool(sample.get("media_direct", True))
        else:
            rep.steps.append(StepResult("play", False, skipped="detail 未通过"))

    # ---- 级 5：search（与 detail 独立，detail 挂了也要测；前面已兜底跑过就不再重复） ----
    if do_search and search_step is None:
        s_raw, s_ms, s_err = rt.search_content(search_word, False)
        rep.steps.append(check_search(s_raw, s_err, s_ms))
    return rep


# ---------------- js 批量测活 ----------------
# JsRuntime 是批量协议：每轮 flush 一个新 runner 进程，跨 flush 不保留源内存状态
# （init 里拉取的密钥/模块级变量会丢）。因此 js 的多步调用必须按依赖分批，
# 每批以 init 开头、批内用 call_many 一次往返完成，批间结果回填下一批参数。

def _probe_js(rep: SiteReport, site: SiteDef, rt, search_word: str, do_search: bool,
              timeout: float = 30.0, parser_resolver=None) -> SiteReport:
    from ..runtimes.js_runtime import JsRuntimeError

    def batch(calls: list[tuple[str, dict]]) -> list[dict]:
        try:
            return rt.call_many(calls)
        except JsRuntimeError as e:
            # 整批失败：为每个调用生成失败占位，错误由各 check_* 呈现
            n = len(calls)
            return [{"raw": "", "ms": 0, "err": str(e)}] * n

    def one(fn: str, args: list) -> dict:
        """init + 单个调用（每个 flush 必须以 init 开头，跨 flush 不保留源状态）。"""
        r = batch([
            ("init", {"api": site.api, "siteKey": site.key, "ext": site.ext or ""}),
            ("call", {"fn": fn, "args": args}),
        ])
        if r[0].get("err"):
            return {"raw": "", "ms": 0, "err": f"init 失败: {r[0]['err']}"}
        return r[1]

    # ---- 批 1：init + home + homeVod ----
    r1 = batch([
        ("init", {"api": site.api, "siteKey": site.key, "ext": site.ext or ""}),
        ("call", {"fn": "home", "args": [True]}),
        ("call", {"fn": "homeVod", "args": []}),
    ])
    if r1[0].get("err"):
        rep.load_error = f"init 失败: {r1[0]['err']}"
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
    if h.ok and not classes:
        h.ok = False
        h.error = "home 无 class，改走 search 兜底"

    # ---- 级 2：category（失败只降级，不中断） ----
    cat_items: list = []
    if h.ok and classes:
        tid = str(classes[0].get("type_id") or "")
        cat_r = one("category", [tid, "1", True, {}])
        c = check_category(cat_r.get("raw") or "", cat_r.get("err"), cat_r.get("ms", 0))
        rep.steps.append(c)
        if c.ok:
            cat_items = get_list(parse_result(cat_r.get("raw") or ""))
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
        s_r = one("search", [search_word, False])
        search_step = check_search(s_r.get("raw") or "", s_r.get("err"), s_r.get("ms", 0))
        rep.steps.append(search_step)
        vid, note = pick_target(get_list(parse_result(s_r.get("raw") or "")))
        folder_mode = note.startswith("folder")

    # ---- 级 3：detail ----
    if not vid:
        rep.steps.append(StepResult("detail", False, skipped=f"无可用条目（{note or 'category/search 均无结果'}）"))
        rep.steps.append(StepResult("play", False, skipped="detail 未执行"))
    else:
        d_r = one("detail", [vid])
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
                calls: list[tuple[str, dict]] = [
                    ("init", {"api": site.api, "siteKey": site.key, "ext": site.ext or ""}),
                ]
                calls.extend(("call", {"fn": "play", "args": [flag, ep, []]}) for flag, ep in cands)
                need_search = bool(do_search and search_step is None)
                if need_search:
                    calls.append(("call", {"fn": "search", "args": [search_word, False]}))
                r = batch(calls)
                for i, (flag, ep_url) in enumerate(cands, start=1):
                    play_r = r[i] if i < len(r) else {}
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
                rep.steps.append(ps)
                rep.play_url = (ps.sample or {}).get("url", "") if ps.ok else ""
                sample = ps.sample if isinstance(ps.sample, dict) else {}
                rep.play_page_url = sample.get("page_url", "") or (cands[0][1] if ps.skipped else "")
                rep.play_mode = sample.get("play_mode", "")
                rep.play_parser = sample.get("parser", "")
                rep.sniff_required = not rep.play_url and bool(rep.play_page_url)
                if ps.ok:
                    rep.media_direct = bool(sample.get("media_direct", True))
                if need_search:
                    s_r = r[len(cands) + 1]
                    rep.steps.append(check_search(s_r.get("raw") or "", s_r.get("err"), s_r.get("ms", 0)))
                    search_step = True   # 标记已测，避免后面重复
            else:
                rep.steps.append(StepResult("play", False, detail="detail 中无可播放集"))
        else:
            rep.steps.append(StepResult("play", False, skipped="detail 未通过"))

    # ---- 级 5：search（与 detail 独立；前面已测就不重复） ----
    if do_search and search_step is None:
        s_r = one("search", [search_word, False])
        rep.steps.append(check_search(s_r.get("raw") or "", s_r.get("err"), s_r.get("ms", 0)))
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
               base_root: str | None = None):
    """批量测活，生成器逐个产出 SiteReport。"""
    for site in sites:
        try:
            rep = probe_site(site, config_jar=config_jar, timeout=timeout, search_word=search_word,
                             do_search=do_search, base_root=base_root)
        except Exception as e:  # noqa: BLE001
            log.exception("probe %s 异常", site.key)
            rep = SiteReport(key=site.key, name=site.name, kind=site.kind, api=site.api, load_error=f"{type(e).__name__}: {e}")
        yield rep
