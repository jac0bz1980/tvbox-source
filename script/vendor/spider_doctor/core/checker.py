"""四级链路判定核心 —— 严格按 docs/CONTRACT.md 第 5 节判定表。"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl, urlparse

from script.utils.play_url_helper import extract_line_episodes
from script.utils.url_safety import extract_inner_url


def is_local_proxy_url(url: str) -> bool:
    """是否为本机 9978 /proxy 形式（不判断是否带内层 url）。"""
    text = str(url or "").strip()
    if not text:
        return False
    try:
        parsed = urlparse(text)
    except Exception:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    if parsed.path.rstrip("/") != "/proxy":
        return False
    return (parsed.hostname or "").lower() in ("127.0.0.1", "localhost", "::1")


def unwrap_local_proxy(url: str) -> str:
    """把本地 9978 /proxy?...&url=... 还原成真实媒体地址。

    FongMi 桌面代理自己是可用的，但探针进程没有起 9978 服务；
    只要 proxy query 里带内层 url，就直接测内层地址，避免把“代理不可达”
    误判成“源不可播放”。没有内层 url 的代理保持原样，由上层按原语义处理。
    """
    text = str(url or "").strip()
    if not text or not is_local_proxy_url(text):
        return text
    inner = extract_inner_url(text)
    return inner or text


def runtime_skip_reason(err: object) -> str:
    """运行时“未验证”而非“源失效”的错误：桌面不支持的能力、调用超时。

    这类错误不能记成 false，否则 WebSocket/UI 源会被整站判死；
    返回非空字符串表示应把该步骤标记为 skipped。
    """
    text = str(err or "")
    for marker in ("RuntimeUnsupported", "RuntimeTimeout"):
        if marker in text:
            return text
    return ""


def local_proxy_request_headers(url: str) -> dict[str, str]:
    """从本地 9978 /proxy 地址的 query 里取出源声明的请求头。

    FongMi 的 `proxyUrl(params, local)` 会把 params 原样 append 到代理 URL，
    真实源常用 `headers` 传 Referer/UA/Cookie。探针绕过代理直测内层地址时，
    必须把这些头带过去，否则防盗链 CDN 会把“缺 Referer”误判成死链。
    只接受字符串值，并过滤会破坏传输的逐跳头。
    """
    text = str(url or "").strip()
    if not text:
        return {}
    try:
        parsed = urlparse(text)
    except Exception:
        return {}
    if parsed.scheme not in ("http", "https"):
        return {}
    if parsed.path.rstrip("/") != "/proxy":
        return {}
    if (parsed.hostname or "").lower() not in ("127.0.0.1", "localhost", "::1"):
        return {}
    query = {}
    for key, value in parse_qsl(parsed.query, keep_blank_values=True):
        query[str(key).lower()] = str(value or "")
    out: dict[str, str] = {}
    for key in ("headers", "header"):
        raw = query.get(key)
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except Exception:  # noqa: BLE001
            continue
        if not isinstance(obj, dict):
            continue
        for hk, hv in obj.items():
            name = str(hk or "").strip()
            if not name or not isinstance(hv, (str, int, float, bool)):
                continue
            if name.lower() in ("host", "content-length", "connection", "transfer-encoding"):
                continue
            out[name] = str(hv)
    cookie = query.get("cookie") or query.get("cookies")
    if cookie:
        out.setdefault("Cookie", cookie)
    return out


@dataclass
class StepResult:
    level: str                    # home / category / detail / play / search
    ok: bool
    ms: int = 0
    detail: str = ""              # 人类可读说明
    error: str | None = None      # 异常文本
    sample: Any = None            # 关键样本（首个条目等，截断后）
    skipped: str | None = None    # 跳过原因


@dataclass
class SiteReport:
    key: str
    name: str
    kind: str                     # py / js / jar / json / xml / unknown
    api: str
    ext: str = ""
    steps: list[StepResult] = field(default_factory=list)
    load_error: str | None = None
    load_ms: int = 0
    # 视频播放测速（L3）需要的素材：play 返回的真实媒体地址 + detail 里的线路列表
    play_url: str = ""
    play_page_url: str = ""                          # parse/jx 场景，真正需要解析/嗅探的页面
    play_mode: str = ""                              # direct / parse / jx / official_parser
    play_parser: str = ""                            # 命中官方平台解析器的名字
    play_lines: list = field(default_factory=list)   # [{"flag": "...", "url": "..."}]
    # 详情里的完整线路池：每条线路保留全部剧集原始引用（非 http 的相对 ID/加密串也不丢）。
    # play_lines 只做兼容展示，4K/多线路探测必须优先读这个字段。
    play_candidates_all: list = field(default_factory=list)
    play_tried: list = field(default_factory=list)   # 抗抖动：每条试过的线路 {flag,url,ok,msg}
    sniff_required: bool = False                     # parse/jx=1，需要页面嗅探
    media_direct: bool = True                        # play 是否给出可直测地址（token/解析型=False）
    play_headers: dict = field(default_factory=dict)  # playerContent 返回的 header/headers
    # home 未出 class 时的驱动侧诊断（drpy 的 pdfa 解析命中数、规则报错等），
    # 用来区分“站点已死 / 规则 class_parse 失效 / 驱动依赖缺失”。
    home_diag: str = ""

    @property
    def alive(self) -> bool:
        """判定「源还能不能用」：detail + play + search 全过（home/category 只影响浏览体验）。

        与宿主 score.py 的口径完全一致：可用层 = detail/play/search。
        """
        if self.load_error:
            return False
        okmap = {s.level: s.ok for s in self.steps}
        return bool(okmap.get("detail")) and bool(okmap.get("play")) and bool(okmap.get("search"))

    @property
    def grade(self) -> str:
        """展示用等级（判据一律用 score.py 的 probe_level，这里只做可读化）。

        U=7 → A；U>=4 → B；U>=1 → C；仅浏览层通过 → C；否则 D。
        """
        okmap = {s.level: s.ok for s in self.steps}
        if self.load_error:
            return "D"
        usable = (okmap.get("detail") and okmap.get("play") and okmap.get("search"))
        u = (int(bool(okmap.get("detail"))) << 2) | (int(bool(okmap.get("play"))) << 1) \
            | int(bool(okmap.get("search")))
        if usable:
            return "A"
        if u >= 4:
            return "B"
        if u >= 1 or okmap.get("home") or okmap.get("category"):
            return "C"
        return "D"

    def summary_line(self) -> str:
        marks = " ".join(f"{'✅' if s.ok else ('⏭️ ' if s.skipped else '❌')}{s.level}" for s in self.steps)
        return f"[{self.grade}] {self.name} ({self.kind}) {marks}" + (f"  load_err={self.load_error}" if self.load_error else "")


# ---------------- JSON 结果解析工具 ----------------

def parse_result(raw: str | None) -> dict:
    """源返回文本 → dict。非法/空 → {}（对齐 FongMi Result.empty() 静默空）。"""
    if not raw:
        return {}
    try:
        doc = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return {}
    return doc if isinstance(doc, dict) else {}


def _is_placeholder(v: Any) -> bool:
    """drpy 引擎请求/解析失败时返回的"防无限请求"占位条目，不能当真数据。"""
    if not isinstance(v, dict):
        return False
    vod_id = _s(v.get("vod_id")).strip().lower()
    name = _s(v.get("vod_name"))
    return vod_id == "no_data" or "防无限请求" in name or "不要点" in _s(v.get("vod_remarks"))


def get_list(doc: dict) -> list[dict]:
    lst = doc.get("list")
    if not isinstance(lst, list):
        return []
    return [v for v in lst if not _is_placeholder(v)]


def get_class(doc: dict) -> list[dict]:
    cls = doc.get("class")
    return cls if isinstance(cls, list) else []


def _s(v: Any) -> str:
    return str(v) if v is not None else ""


def _flag_on(v: Any) -> bool:
    """playerContent 的 parse/jx 可能是 1/"1"/true，统一判定。"""
    return _s(v).strip().lower() in ("1", "true", "yes", "on")


def split_lines(play_url: str) -> list[str]:
    """多线路分隔 $$$（FongMi Vod.java:291）。"""
    return [p for p in _s(play_url).split("$$$")]


def split_episodes(line: str) -> list[tuple[str, str]]:
    """单线路 → [(集名, 集 url)]。`#` 分隔、`name$url`（$ 前空自动编号，无 $ 整段是 url）。"""
    eps: list[tuple[str, str]] = []
    for i, seg in enumerate(line.split("#")):
        seg = seg.strip()
        if not seg:
            continue
        if "$" in seg:
            name, url = seg.split("$", 1)
            eps.append((name.strip() or f"{i + 1:02d}", url.strip()))
        else:
            eps.append((f"{i + 1:02d}", seg))
    return eps


def is_folder(item: dict) -> bool:
    return _s(item.get("vod_tag")) == "folder" or _s(item.get("type_flag")) == "1"


# ---------------- 各级判定 ----------------

def check_home(home_raw, video_raw, home_err, video_err, home_ms, video_ms) -> StepResult:
    """级 1：homeContent(true) + homeVideoContent()（后者 list 非空覆盖前者）。"""
    if home_err and video_err:
        skip = runtime_skip_reason(home_err) or runtime_skip_reason(video_err)
        if skip:
            return StepResult("home", False, home_ms + video_ms, skipped=skip)
        return StepResult("home", False, home_ms + video_ms, error=f"home: {home_err}; homeVideo: {video_err}")
    doc = parse_result(home_raw)
    vdoc = parse_result(video_raw)
    vlist = get_list(vdoc)
    classes = get_class(doc)
    items = vlist if vlist else get_list(doc)

    problems: list[str] = []
    list_only = bool(items and not classes)
    if not classes and not items:
        problems.append("class 为空")
    elif classes:
        bad = [c for c in classes if not _s(c.get("type_id")) or not _s(c.get("type_name"))]
        if bad:
            problems.append(f"{len(bad)} 个 class 项缺 type_id/type_name")
    # 注：直播/列表型源 home 常无 list（class 非空即可进分类），list 空不算失败；
    # 反过来只有首页 list、没有 class 的源也常见（FongMi 仍可展示首页并走搜索），
    # 不能仅因 class 空就判死，分类层会自然变成 skipped。
    if items:
        bad = [v for v in items if not _s(v.get("vod_id")) or not _s(v.get("vod_name"))]
        # 首页列表只是“推荐位”，不是 FongMi 的必选能力：只要 class 正常，
        # 个别推荐项缺标准字段不应把整站 home 判死（否则会连带跳过 category）。
        # 只有在“没有分类、只能靠首页列表”时，列表结构不符才算 home 不可用。
        if bad and not classes:
            problems.append(f"{len(bad)} 个 list 项缺 vod_id/vod_name")

    sample = None
    if items:
        v0 = items[0]
        sample = {"vod_name": _s(v0.get("vod_name"))[:30], "vod_remarks": _s(v0.get("vod_remarks"))[:20]}
    if list_only:
        sample = dict(sample or {})
        sample["home_list_only"] = True
    detail_text = f"class={len(classes)} list={len(items)}"
    if list_only:
        detail_text += "（仅首页列表，无分类）"
    return StepResult(
        "home", not problems, home_ms + video_ms,
        detail=detail_text,
        error="; ".join(problems) or None, sample=sample,
    )


def check_category(raw, err, ms) -> StepResult:
    """级 2：categoryContent(tid,"1",True,{}) → list 非空项有 vod_id。"""
    if err:
        skip = runtime_skip_reason(err)
        if skip:
            return StepResult("category", False, ms, skipped=skip)
        return StepResult("category", False, ms, error=err)
    doc = parse_result(raw)
    items = get_list(doc)
    if not items:
        raw_txt = str(raw or "").strip()
        if not raw_txt:
            return StepResult("category", False, ms, detail="无返回内容")
        # 合法 {"list": []} 只能证明“这个分类当前没内容”，不能证明源坏了：
        # 赛事/直播类源经常整段时间无数据；drpy 还会返回 vod_id=no_data 的占位项。
        placeholder = "no_data" in raw_txt
        return StepResult(
            "category", False, ms, detail="list 为空",
            skipped="分类返回占位空列表" if placeholder else "分类返回空列表",
            sample={"category_outcome": "placeholder" if placeholder else "empty"},
        )
    bad = [v for v in items if not _s(v.get("vod_id"))]
    if bad and len(bad) == len(items):
        # 全部缺 vod_id 说明返回结构不符合 FongMi categoryContent 契约，
        # 不是“分类没内容”，但仍不能据此判源死，记 nt 并保留文本。
        return StepResult(
            "category", False, ms,
            detail=f"list={len(items)} 但缺 vod_id",
            skipped="分类条目缺少 vod_id",
            sample={"category_outcome": "schema_mismatch"},
        )
    pagecount = doc.get("pagecount")
    return StepResult(
        "category", bool(items) and len(bad) < len(items), ms,
        detail=f"list={len(items)} pagecount={pagecount}"
               + (f" bad={len(bad)}" if bad else ""),
        sample={"vod_name": _s(items[0].get("vod_name"))[:30],
                "category_outcome": "ok" if not bad else "partial_bad"},
    )


def pick_target(cat_items: list[dict]) -> tuple[str | None, str]:
    """从分类列表挑 detail 目标：跳过 folder 项，取第一个普通项。返回 (vod_id, 说明)。"""
    for v in cat_items:
        if not is_folder(v):
            return _s(v.get("vod_id")), f"普通项 {_s(v.get('vod_name'))[:20]}"
    if cat_items:
        # 全是 folder → 取第一个 folder 当目标（detail 会返回下一级分类列表，按 category 判）
        return _s(cat_items[0].get("vod_id")), "folder 项（detail 将返回下级列表）"
    return None, "无目标"


def check_detail(raw, err, ms, folder_mode: bool) -> StepResult:
    """级 3：detailContent([vod_id]) → list[0] + play_from/play_url 拆分。folder 模式按 category 判。"""
    if err:
        skip = runtime_skip_reason(err)
        if skip:
            return StepResult("detail", False, ms, skipped=skip)
        return StepResult("detail", False, ms, error=err)
    doc = parse_result(raw)
    items = get_list(doc)
    if not items:
        return StepResult("detail", False, ms, detail="list 为空")
    vod = items[0]
    if folder_mode:
        # folder 项的 detail 实际返回下一级列表，判 list 非空 + vod_id
        ok = bool(_s(vod.get("vod_id")))
        return StepResult("detail", ok, ms, detail=f"folder 下级 list={len(items)}", sample={"vod_name": _s(vod.get("vod_name"))[:30]})
    name = _s(vod.get("vod_name"))
    pf, pu = _s(vod.get("vod_play_from")), _s(vod.get("vod_play_url"))
    # 详情页偶尔不返回标题，但 play_from/play_url 完整；FongMi 仍能展示并播放。
    # 标题为空不再单独判死，只有播放信息也缺失时才失败；播放仍由 _verify_play 复核。
    if not pf or not pu:
        return StepResult("detail", False, ms, detail=f"play_from={pf!r:.40} play_url 为空" if not pu else "play_url 为空")
    lines = split_lines(pu)
    flags = [f.strip() for f in pf.split("$$$")]
    total_eps = 0
    empty_lines = 0
    for line in lines:
        eps = split_episodes(line)
        total_eps += len(eps)
        if not eps:
            empty_lines += 1
    if total_eps == 0:
        return StepResult("detail", False, ms, detail="全部线路均无有效集 url")
    sample = {"vod_name": name[:30], "flags": flags[:3]}
    if not name:
        sample["name_missing"] = True
    return StepResult(
        "detail", True, ms,
        detail=f"线路={len(lines)}(空 {empty_lines}) 集={total_eps}" + ("（标题为空）" if not name else ""),
        sample=sample,
    )


def extract_first_playable(detail_raw: str) -> tuple[str, str] | None:
    """从 detail 返回中取第一个 (flag, 集 url)。"""
    doc = parse_result(detail_raw)
    items = get_list(doc)
    if not items:
        return None
    vod = items[0]
    pf, pu = _s(vod.get("vod_play_from")), _s(vod.get("vod_play_url"))
    if not pf or not pu:
        return None
    for flag, line in zip(pf.split("$$$"), split_lines(pu), strict=False):
        eps = split_episodes(line)
        if eps:
            return flag.strip(), eps[0][1]
    return None


def extract_playable_candidates(detail_raw: str, limit: int = 2) -> list[tuple[str, str]]:
    """从 detail 返回中取**多条不同线路**的首个可播放集：[(flag, 集 url)]。

    抗抖动用：同一站点若有多条线路，第一条 CDN 挂了不代表站点死，
    按线路名去重后取前 limit 条，逐条验证、先到先得。
    """
    doc = parse_result(detail_raw)
    items = get_list(doc)
    if not items:
        return []
    vod = items[0]
    pf, pu = _s(vod.get("vod_play_from")), _s(vod.get("vod_play_url"))
    if not pf or not pu:
        return []
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for flag, line in zip(pf.split("$$$"), split_lines(pu), strict=False):
        name = flag.strip()
        if name in seen:
            continue
        eps = split_episodes(line)
        if not eps:
            continue
        ep_url = str(eps[0][1] or "").strip()
        # data:/blob:/file:/javascript: 是页面内伪地址（常见于登录二维码页），
        # 不能传给 playerContent，否则只会得到 No connection adapters。
        if ep_url.lower().startswith(("data:", "blob:", "file:", "javascript:", "about:")):
            continue
        seen.add(name)
        out.append((name, ep_url))
        if len(out) >= limit:
            break
    return out


def _safe_request_headers(obj: object) -> dict[str, str]:
    if isinstance(obj, str):
        try:
            obj = json.loads(obj)
        except Exception:  # noqa: BLE001
            return {}
    if not isinstance(obj, dict):
        return {}
    out: dict[str, str] = {}
    for hk, hv in obj.items():
        name = str(hk or "").strip()
        if not name or not isinstance(hv, (str, int, float, bool)):
            continue
        if name.lower() in ("host", "content-length", "connection", "transfer-encoding"):
            continue
        out[name] = str(hv)
    return out


def play_response_headers(play_raw) -> dict[str, str]:
    """取 playerContent 返回里源声明的 `header`/`headers`。

    FongMi 播放器会把结果里的 header 带进实际请求；探针直测播放地址时
    同样需要这些 Referer/Cookie/UA，否则防盗链源会被误判成死链。
    """
    doc = parse_result(play_raw)
    if not isinstance(doc, dict):
        return {}
    for key in ("header", "headers"):
        got = _safe_request_headers(doc.get(key))
        if got:
            return got
    return {}


def extract_media_url(play_raw) -> str:
    """从 play 返回里取真实媒体地址（供 L3 视频测速用）。

    三种 url 形态（str / [n,v,...] / {values,position}）与 FongMi 的 playUrl 前缀规则保持一致；
    parse/jx=1 时 url 是网页，返回空串（由上层标记"待嗅探"）。
    """
    doc = parse_result(play_raw)
    if not doc:
        return ""
    if _flag_on(doc.get("parse")) or _flag_on(doc.get("jx")):
        return ""
    raw_url = doc.get("url")
    real = ""
    if isinstance(raw_url, str):
        real = raw_url.strip()
    elif isinstance(raw_url, list):
        for i in range(1, len(raw_url), 2):
            if _s(raw_url[i]).strip():
                real = _s(raw_url[i]).strip()
                break
        if not real and raw_url and isinstance(raw_url[0], str):
            real = _s(raw_url[0]).strip()
    elif isinstance(raw_url, dict):
        vals = raw_url.get("values") or []
        pos = int(raw_url.get("position") or 0)
        if 0 <= pos < len(vals) and _s(vals[pos].get("v")).strip():
            real = _s(vals[pos].get("v")).strip()
        elif vals:
            real = _s(vals[0].get("v")).strip()
    play_url = _s(doc.get("playUrl"))
    if real and not real.lower().startswith(("http://", "https://")) and play_url:
        real = play_url + real
    real = unwrap_local_proxy(real)
    return real if real.lower().startswith(("http://", "https://")) else ""


def extract_play_lines(detail_raw: str, limit: int = 12) -> list:
    """从 detail 返回里抽取线路列表（每条线路取首集 + 前几个集名）。

    返回 [{"flag","url","eps","episodes","ep_raw","ep_name","line_index"}]。
    这里**不再过滤非 http 地址**：py/js 的详情经常是相对集 ID/加密串，过滤掉以后
    4K 探测就只能看到一条 sample，这是之前大量 4K 漏检的根因之一。
    """
    doc = parse_result(detail_raw)
    items = get_list(doc)
    if not items:
        return []
    return extract_line_episodes(items[0], limit_lines=limit)


def extract_play_candidates_all(detail_raw: str, limit: int = 0) -> list:
    """完整详情线路池（所有线路、所有剧集，保留原始集引用）。

    `limit=0` 表示不截断。4K 探测在运行时再按线路/剧集优先级决定实际测哪几条。
    """
    doc = parse_result(detail_raw)
    items = get_list(doc)
    if not items:
        return []
    return extract_line_episodes(items[0], limit_lines=limit)


def check_play(raw, err, ms) -> StepResult:
    """级 4：playerContent(flag, ep_url, []) → url 三形态非空，或 parse/jx=1 标「待嗅探」。"""
    if err:
        skip = runtime_skip_reason(err)
        if skip:
            return StepResult("play", False, ms, skipped=skip)
        return StepResult("play", False, ms, error=err)
    doc = parse_result(raw)
    if not doc:
        return StepResult("play", False, ms, detail="返回非法/空 JSON")
    if _s(doc.get("code")) not in ("", "0", "None") and doc.get("code") not in (0, None):
        return StepResult("play", False, ms, detail=f"code={doc.get('code')} msg={_s(doc.get('msg'))[:60]}")
    parse_flag = _flag_on(doc.get("parse"))
    jx_flag = _flag_on(doc.get("jx"))
    url = doc.get("url")
    play_url = _s(doc.get("playUrl"))
    real = ""
    if isinstance(url, str):
        real = url.strip()
    elif isinstance(url, list):
        # [n,v,n,v,...] 取第一个 v
        for i in range(1, len(url), 2):
            if _s(url[i]).strip():
                real = _s(url[i]).strip()
                break
        if not real and url and isinstance(url[0], str):
            real = _s(url[0]).strip()
    elif isinstance(url, dict):
        vals = url.get("values") or []
        pos = int(url.get("position") or 0)
        if 0 <= pos < len(vals) and _s(vals[pos].get("v")).strip():
            real = _s(vals[pos].get("v")).strip()
        elif vals:
            real = _s(vals[0].get("v")).strip()

    if parse_flag or jx_flag:
        # parse/jx=1 → 先按官方平台匹配 parses 解析器（pipeline 负责实际调用），
        # 解析不出再走 WebView/页面嗅探；保留原始页 URL，不能再拿 detail 的首集 URL 顶替。
        return StepResult(
            "play", False, ms,
            detail="待解析/嗅探（parse/jx=1）",
            skipped="parse/jx=1 待解析",
            sample={
                "url": _s(real)[:200],
                "parse": int(parse_flag),
                "jx": int(jx_flag),
                "play_mode": "parse" if parse_flag else "jx",
            },
        )
    if not real and not play_url:
        return StepResult("play", False, ms, detail="url 为空且无嗅探标记")
    # FongMi 实际播放地址 = playUrl 前缀 + url（Result.getRealUrl），playUrl 非空也算有效返回
    detail = f"url={play_url + real if play_url else real}"[:60]
    hdr = doc.get("header")
    hdr_keys = list(hdr.keys())[:4] if isinstance(hdr, dict) else []
    return StepResult("play", True, ms, detail=detail, sample={"parse": parse_flag, "header_keys": hdr_keys})


def check_search(raw, err, ms) -> StepResult:
    """级 5：searchContent(key,false) → list 项有 vod_id/vod_name。

    空列表语义：接口返回了合法 JSON 但没有样本，不能证明搜索坏，也不能证明
    搜索好——记为 skipped（nt），让 detail+play 已通过的源进入 partial，
    避免把“默认词无结果”当成死源。只有 JSON 非法或条目缺字段才判 fail。
    """
    if err:
        skip = runtime_skip_reason(err)
        if skip:
            return StepResult("search", False, ms, skipped=skip)
        return StepResult("search", False, ms, error=err)
    doc = parse_result(raw)
    if not str(raw or "").strip():
        # 空响应不是“合法空列表”：FongMi app.py 的 encode_json 要求 dict/list，
        # 返回空白字符串会在契约层报错，这里按 fail 处理，避免把坏搜索放成 partial。
        return StepResult("search", False, ms, detail="无返回内容",
                          sample={"search_outcome": "no_body"})
    if not doc and not str(raw).strip().startswith("["):
        return StepResult("search", False, ms, detail="返回非法/空 JSON",
                          sample={"search_outcome": "bad_json"})
    items = get_list(doc)
    if not items and str(raw or "").strip().startswith("["):
        # 少数源直接返回裸数组；FongMi 端也接受 JSON 数组，这里不能当成空列表。
        try:
            arr = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            arr = None
        if not isinstance(arr, list):
            return StepResult("search", False, ms, detail="返回非法 JSON 数组",
                              sample={"search_outcome": "bad_json"})
        items = [v for v in arr if isinstance(v, dict) and not _is_placeholder(v)]
    if not items:
        return StepResult("search", False, ms, detail="无结果（空列表，未证实搜索能力）",
                          skipped="搜索返回空列表",
                          sample={"search_outcome": "empty"})
    bad = [v for v in items if not _s(v.get("vod_id")) or not _s(v.get("vod_name"))]
    if bad and len(bad) == len(items):
        # 直播/特殊源常返回 title/url 而没有 vod_id/vod_name；这不是搜索接口坏，
        # 只是结构不满足通用契约，记 nt，避免整站被判 search fail。
        return StepResult(
            "search", False, ms,
            detail=f"结果={len(items)} 但缺标准字段",
            skipped="搜索结果缺少 vod_id/vod_name",
            sample={"search_outcome": "schema_mismatch",
                    "sample_keys": sorted(list(items[0].keys()))[:8] if items else []},
        )
    return StepResult(
        "search", bool(items) and len(bad) < len(items), ms,
        detail=f"结果={len(items)}" + (f" bad={len(bad)}" if bad else ""),
        sample={"vod_name": _s(items[0].get("vod_name"))[:30],
                "search_outcome": "ok" if not bad else "partial_bad"},
    )
