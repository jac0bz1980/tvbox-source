"""js 爬虫类型识别（打标用，不参与评分）。

只分两类，与客户端的 Spider ABI 一一对应：

1. `catvod_abi`：CatVod ABI spider
   `class ... extends Spider` / `globalThis.spider =` / `var spider =` /
   `export default { init, home, ... }` 这类函数对象，FongMi 5.x 也只认这一类。
2. `drpy`：drpy2 模板源驱动
   `var rule={...}` 规则 + `pdfh/pdfa`，`class_parse/homeUrl/play_parse/getMubans/__jsEvalReturn`
   等标记；经典版（cjs）与 core-lite 版（esm）都归到这一类。
3. `unknown`：判不出（按"未知放行"处理，不误删站点）。

语法（`syntax`: esm/cjs）与子形态（`variant`）仍记录，供排障用，但不决定导出：
导出只看 `catvod_js_spider` 这一个布尔——
   True  = catvod ABI spider
   False = drpy
   None  = 判不出

判定只看驱动源码本体（站点 api 指向的文件），不看 ext：
ext 是规则不是驱动，把 ext 当依据会把所有 drpy 站点都判成 drpy。
"""

from __future__ import annotations

import os
import re
import sys

# 驱动缓存目录（只用于按文件名兜底定位 WSL/Docker 路径失效时的驱动文件）
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
_CACHE_DIRS = (
    os.path.join(_ROOT, "output", "spider", "js", "cache"),
    os.path.join(_ROOT, "output", "spider", "js"),
)

# 真正的工具库（不是爬虫驱动，也不是 drpy2 引擎本体）：
# 被误配成站点 api 时不该判成"可兼容的爬虫"。
# 注意 `drpy2.min.js` / `drpy-core-lite.min.js` 不能放进这里——drpy2 源的 api 往往
# 就指向引擎本体，是/否 ESM 正是要判的东西。
_LIB_BASENAMES = {
    "cheerio.min.js", "gbk.js", "mod.js", "sortname.js", "catvod.js",
}

# drpy2 家族特征：模板引擎键名 / 规则解析入口 / 旧版 drpy 标记
_DRPY_MARKERS = (
    "drpy-core-lite",
    "getMubans",
    "class_parse",
    "play_parse",
    "homeUrl",
    "pdfh(",
    "pdfa(",
    "joinUrl",
    "__jsEvalReturn",
)

# catvod / FongMi 原生 JS Spider 特征
_CATVOD_PATTERNS = (
    re.compile(r"extends\s+Spider\b"),
    re.compile(r"globalThis\.spider\s*="),
    re.compile(r"var\s+spider\s*="),
    re.compile(r"let\s+spider\s*="),
    re.compile(r"const\s+spider\s*="),
    re.compile(r"registerSpider\s*\("),
    re.compile(r"module\.exports\s*=\s*\{[^}]{0,400}?init\s*:"),
    # 函数对象形态：export default { init, home, ... } / { home: function }
    re.compile(r"export\s+default\s*\{[^}]{0,400}?(?:\binit\b|\bhome\b)"),
    re.compile(r"(?:\bhomeVod\b|\bhomeContent\b)\s*[,}\n]"),
)

# ESM **模块语法**：带 `import ... from '...'` 的才是 FongMi 旧版/CatVod ABI 跑不了的形态
# （drpy2 3.9.52+ 的 core-lite 版就是这种：依赖兄弟文件、必须 ESM 加载器）。
# 只有结尾 `export default spider;` 的单文件爬虫不在此列——TVBox QuickJS / FongMi 的
# JsLoader 都自己处理这种尾部导出，实测在旧内核可跑。
_ESM_IMPORT = re.compile(
    r"(^|[;{}\n])\s*import\s*(?:[^'\";]{0,400}?\bfrom\s*)?['\"][^'\"]+['\"]",
    re.M,
)
_EXPORT_STMT = re.compile(
    r"(^|[;{}\n])\s*export\s*(?:default\b|const\b|let\b|var\b|function\b|class\b|\{)",
    re.M,
)


def classify_js_text(text: str) -> dict:
    """按驱动源码判定：catvod ABI spider / drpy 两类。

    返回 {"flavor": catvod_abi|drpy|unknown,
          "variant": esm-lite|esm|classic|spider|"",
          "syntax": esm|cjs|"",
          "catvod_js_spider": True/False/None,
          "compat": catvod_abi|drpy|unknown,
          "evidence": "..."}
    """
    body = text or ""
    if not body.strip():
        return {"flavor": "unknown", "variant": "", "syntax": "",
                "catvod_js_spider": None, "compat": "unknown", "evidence": "empty"}

    is_esm = bool(_ESM_IMPORT.search(body))
    has_export = bool(_EXPORT_STMT.search(body))

    # drpy 先判：drpy2 也有 homeVod/spider 之类同名符号，顺序反了会误判
    drpy_hit = ""
    for marker in _DRPY_MARKERS:
        if marker in body:
            drpy_hit = marker
            break
    if not drpy_hit and re.search(r"['\"]模板['\"]|模板\.getMubans", body):
        drpy_hit = "模板.getMubans"

    if drpy_hit:
        if "drpy-core-lite" in body:
            variant = "esm-lite"
        elif is_esm:
            variant = "esm"
        else:
            variant = "classic"
        flavor = "drpy"
        evidence = f"drpy:{drpy_hit}"
    else:
        cat_hit = ""
        for pat in _CATVOD_PATTERNS:
            m = pat.search(body)
            if m:
                cat_hit = m.group(0)[:24]
                break
        if cat_hit:
            flavor, variant, evidence = "catvod_abi", "spider", f"catvod:{cat_hit}"
        else:
            flavor, variant, evidence = "unknown", "", "no_marker"

    syntax = "esm" if is_esm else "cjs"
    if not is_esm and has_export:
        evidence = f"{evidence},export-default"

    if flavor == "catvod_abi":
        # CatVod ABI（class extends Spider / globalThis.spider / 函数对象）——本开关要留的
        return {"flavor": flavor, "variant": variant, "syntax": syntax,
                "catvod_js_spider": True, "compat": "catvod_abi",
                "evidence": f"{evidence},syntax:{syntax}"[:120]}
    if flavor == "drpy":
        # drpy 模板源：不论经典版还是 ESM 版，都算"非 catvod ABI"，默认档剔除
        return {"flavor": flavor, "variant": variant, "syntax": syntax,
                "catvod_js_spider": False, "compat": "drpy",
                "evidence": f"{evidence},syntax:{syntax}"[:120]}
    # 认不出类型：不硬判，交给导出侧按"未知放行"处理并计数
    return {"flavor": flavor, "variant": variant, "syntax": syntax,
            "catvod_js_spider": None, "compat": "unknown",
            "evidence": f"{evidence},syntax:{syntax}"[:120]}


def _local_path(path: str) -> str:
    """把 WSL/Docker 风格路径（/mnt/e/...）还原成本机路径；顺带统一分隔符。"""
    if not path:
        return ""
    p = str(path).strip()
    m = re.match(r"^/mnt/([a-zA-Z])/(.+)$", p)
    if m:
        return f"{m.group(1).upper()}:\\" + m.group(2).replace("/", "\\")
    return p


def _read_driver(path: str) -> str:
    """读驱动内容：先按原路径，再按本机路径还原，最后按文件名在缓存目录里找唯一命中。"""
    cand = []
    for p in (_local_path(path), path):
        if p and p not in cand:
            cand.append(p)
    for p in cand:
        try:
            if os.path.isfile(p) and os.path.getsize(p) <= 8 * 1024 * 1024:
                with open(p, "r", encoding="utf-8", errors="ignore") as f:
                    return f.read()
        except OSError:
            continue
    # 兜底：缓存目录里同名文件（缓存文件名带 key 前缀，正常只有一份）
    base = os.path.basename(str(path).replace("\\", "/"))
    if base:
        for d in _CACHE_DIRS:
            hit = os.path.join(d, base)
            try:
                if os.path.isfile(hit) and os.path.getsize(hit) <= 8 * 1024 * 1024:
                    with open(hit, "r", encoding="utf-8", errors="ignore") as f:
                        return f.read()
            except OSError:
                continue
    return ""


def _is_lib_file(path: str) -> bool:
    """缓存文件名带 `<key>_` 前缀，先剥前缀再比对库文件名。"""
    base = os.path.basename(str(path or "").replace("\\", "/")).lower()
    m = re.match(r"^[0-9a-f]{6,}_(.+)$", base)
    if m:
        base = m.group(1)
    return base in _LIB_BASENAMES


def classify_js_file(path: str) -> dict:
    """读文件后再判定；读不到按 unknown 处理（不能因为读失败就判死站点）。"""
    if _is_lib_file(path):
        # 库文件被当成驱动（订阅侧配错）：不是可跑的爬虫，标 unknown 不参与过滤
        return {"flavor": "unknown", "variant": "lib", "syntax": "",
                "catvod_js_spider": None, "compat": "unknown", "evidence": "lib_file"}
    try:
        text = _read_driver(path)
        if text:
            return classify_js_text(text)
    except OSError as exc:  # pragma: no cover - 仅日志
        print(f"[js_flavor] 读取失败 {path}: {exc}", file=sys.stderr)
    return {"flavor": "unknown", "variant": "", "syntax": "",
            "catvod_js_spider": None, "compat": "unknown", "evidence": "read_fail"}


def normalize_flavor(value) -> str:
    """把历史标记（drpy2 / catvod）收敛到现口径（drpy / catvod_abi）。"""
    v = str(value or "").strip().lower()
    if v in ("drpy", "drpy2"):
        return "drpy"
    if v in ("catvod_abi", "catvod", "catvod-abi"):
        return "catvod_abi"
    return "unknown"


def classify_site(site) -> dict:
    """站点级判定：优先用已落盘的驱动，其次用 additional 里已有的字段。"""
    add = getattr(site, "additional", None) or {}
    flavor = add.get("probe_js_flavor")
    # 只认新方案（带 syntax）的缓存标记：老缓存只有 flavor，缺 ESM 判定，必须重读驱动
    if flavor and add.get("probe_js_syntax"):
        flavor = normalize_flavor(flavor)
        return {
            "flavor": flavor,
            "variant": add.get("probe_js_variant", ""),
            "syntax": add.get("probe_js_syntax", ""),
            "catvod_js_spider": (add.get("probe_catvod_js_spider")
                                 if add.get("probe_catvod_js_spider") is not None
                                 else {"catvod_abi": True, "drpy": False}.get(flavor)),
            "compat": flavor,
            "evidence": add.get("probe_flavor_evidence", ""),
        }
    for key in ("js_path", "js_cache"):
        got = classify_js_file(add.get(key) or "")
        if got["flavor"] != "unknown":
            return got
    api = (getattr(site, "api", "") or "").strip()
    if api and os.path.isfile(api):
        return classify_js_file(api)
    return {"flavor": "unknown", "variant": "", "syntax": "",
            "catvod_js_spider": None, "compat": "unknown", "evidence": "no_driver"}


def apply_marks(site, got: dict) -> None:
    """把判定结果写回站点的 additional（只写标记，不碰评分字段）。"""
    add = getattr(site, "additional", None)
    if add is None:
        return
    add["probe_js_flavor"] = got.get("flavor", "unknown")
    add["probe_js_type"] = got.get("flavor", "unknown")   # 与 flavor 同值，便于按"类型"检索
    add["probe_js_variant"] = got.get("variant", "")
    add["probe_js_syntax"] = got.get("syntax", "")
    add["probe_catvod_js_spider"] = got.get("catvod_js_spider")
    add["probe_client_compat"] = got.get("compat", "unknown")
    add["probe_flavor_evidence"] = got.get("evidence", "")
