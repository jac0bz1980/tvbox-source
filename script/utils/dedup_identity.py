"""集合内容身份去重。

把 ``key`` 降级成展示标识，按"内容身份"判断是否同一个源：

===========  ===============================================================
集合          身份
===========  ===============================================================
csp          (type, 归一化 api, jar 身份, ext 身份)
              —— jar/ext 不同不合并，csp_XBPQ 这类占位 api 的多条来源必须保留
cms          (type, 完整归一化 api：含 path/query，不再只用域名)
live         (type, 归一化 url)
parse        (type, 归一化 url, 是否带 ext)
doh          (name 小写, 归一化 url, ips 集合)
rules        去首尾空白后的 canonical 字段（regex/script 保持顺序）
ads/flags    canonical(value)
===========  ===============================================================

归一化：scheme/host 小写、去默认端口、修正重复 scheme、path 去尾斜杠、
query 按键排序；已知易变参数（token/sign/expires/ts 等）从身份里剔除，
输出字段本身保持原样。

冲突策略：
- 同身份、不同 key：合并成一条，保留"评分"最高的一条，其余 key 记入
  ``additional["dedup_aliases"]``（不会出现在导出 JSON 里）。
- 同 key、不同身份：两条**都保留**，打 ``additional["dedup_key_conflict"]``
  标记，导出层由 :func:`ensure_unique_keys` 自动改名 ``key#2``，不再静默丢弃。

本模块只做纯计算，不发网络请求、不读配置。
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import parse_qsl, unquote, urlencode, urlparse, urlunparse

_REPEATED_SCHEME_RE = re.compile(r"^(https?://)(?:(?:https?://)+)", re.I)
_DEFAULT_PORTS = {"http": "80", "https": "443"}

# 身份计算时剔除的易变 query 参数。它们通常只是签名/时间戳，剔除后同一接口
# 的不同"时刻"地址会被认成同一个；输出仍保留原始值。
_VOLATILE_QUERY_KEYS = {
    "_", "_t", "t", "ts", "timestamp", "time",
    "token", "access_token", "auth", "sign", "sig", "signature",
    "expires", "expire", "exp", "nonce", "key", "pwd", "password",
}

# 统计计数器：各集合 原始 → 身份去重后 → key 冲突
_STATS: Dict[str, int] = {}


def reset_stats() -> None:
    _STATS.clear()


def bump(field: str, n: int = 1) -> None:
    if n:
        _STATS[field] = _STATS.get(field, 0) + n


def stats() -> Dict[str, int]:
    return dict(_STATS)


def summary_lines() -> List[str]:
    """导出层/工作流末尾打印用的可读统计。"""
    lines: List[str] = []
    for kind in ("sites", "parses", "lives", "doh", "rules", "ads", "flags"):
        raw = _STATS.get(f"{kind}.raw")
        if raw is None:
            continue
        merged = _STATS.get(f"{kind}.merged", 0)
        uniq = max(0, raw - merged)
        conflict = _STATS.get(f"{kind}.key_conflict", 0)
        renamed = _STATS.get(f"{kind}.renamed", 0)
        lines.append(
            f"{kind}: 原始{raw} → 身份去重{uniq}（合并{merged}）"
            f"{'，key冲突' + str(conflict) if conflict else ''}"
            f"{'，导出改名' + str(renamed) if renamed else ''}")
    return lines


# ---------------------------- 基础工具 ---------------------------- #

def _sha12(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "ignore")).hexdigest()[:12]


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


_MIRROR_HOSTS = {"gh-proxy.com", "ghfast.top", "ghproxy.net", "ghproxy.com"}


def _unwrap_mirror(text: str) -> str:
    """还原 GitHub 镜像前缀：``https://gh-proxy.com/https://raw.githubusercontent...``
    → 内层地址；``cdn.jsdelivr.net/gh/owner/repo@branch/path`` → raw 地址。

    同一份 js/jar 常被不同订阅用不同镜像收录，身份必须能认出来。
    """
    for _ in range(3):
        try:
            parsed = urlparse(text)
        except Exception:
            return text
        host = (parsed.hostname or "").lower()
        if host in _MIRROR_HOSTS:
            inner = unquote(parsed.path.lstrip("/"))
            if inner.lower().startswith(("http://", "https://")):
                text = inner
                continue
            return text
        if host == "cdn.jsdelivr.net" and parsed.path.startswith("/gh/"):
            seg = parsed.path[len("/gh/"):]
            if "@" in seg:
                repo_part, rest = seg.split("@", 1)
                parts = repo_part.split("/", 1)
                if len(parts) == 2 and "/" in rest:
                    branch, rest_path = rest.split("/", 1)
                    text = (f"https://raw.githubusercontent.com/{parts[0]}/"
                            f"{parts[1]}/{branch}/{rest_path}")
                    continue
        return text
    return text


def norm_url(raw: Any, strip_volatile: bool = True) -> str:
    """URL 归一化（只用于身份比较，不改输出字段）。"""
    if not isinstance(raw, str):
        return ""
    text = raw.strip()
    if not text:
        return ""
    text = _REPEATED_SCHEME_RE.sub(r"\1", text, count=1)
    if text.startswith("//"):
        text = "http:" + text
    text = _unwrap_mirror(text)
    try:
        parsed = urlparse(text)
    except Exception:
        return text.lower()

    scheme = (parsed.scheme or "").lower()
    netloc = parsed.netloc
    if scheme in _DEFAULT_PORTS or not scheme:
        # 去默认端口；host 小写但保留 userinfo 原样（极少出现）
        netloc = re.sub(r":(%s)$" % _DEFAULT_PORTS.get(scheme, "0"),
                        "", netloc) if scheme else netloc
    netloc = netloc.lower()

    path = parsed.path or ""
    if path.endswith("/") and len(path) > 1:
        path = path.rstrip("/")

    query_pairs = []
    if parsed.query:
        try:
            query_pairs = parse_qsl(parsed.query, keep_blank_values=True)
        except Exception:
            query_pairs = []
    if strip_volatile and query_pairs:
        query_pairs = [(k, v) for k, v in query_pairs
                       if str(k).lower() not in _VOLATILE_QUERY_KEYS]
    query_pairs.sort(key=lambda kv: (str(kv[0]), str(kv[1])))

    if not netloc and not path and not query_pairs:
        # 不是 URL（例如本地相对文件名），按文件路径归一
        return text.replace("\\", "/").lstrip("./").lower()

    return urlunparse((scheme, netloc, path, "", urlencode(query_pairs), ""))


def _resource_identity(raw: Any) -> str:
    """jar / ext 这类"资源引用"的身份。

    - 空 → builtin（TVBox 内置 jar 的空串语义）
    - http(s) → 归一化 URL
    - 本地相对文件名 → 文件路径归一（不同缓存文件即使同名不同目录也不合并）
    """
    if raw is None:
        return "builtin"
    if isinstance(raw, (dict, list)):
        return "json:" + _sha12(canonical_json(raw))
    if not isinstance(raw, str):
        return "raw:" + _sha12(str(raw))
    text = raw.strip()
    if not text:
        return "builtin"
    if text.lower().startswith(("http://", "https://", "//")):
        return "url:" + norm_url(text)
    return "file:" + text.replace("\\", "/").lstrip("./").lower()


# ---------------------------- 身份计算（模型） ---------------------------- #

def _site_identity(item: Any) -> str:
    kind = "cms" if type(item).__name__ == "CmsSite" else "csp"
    api = norm_url(getattr(item, "api", "") or "")
    stype = getattr(item, "type", "")
    if kind == "cms":
        return f"cms#{stype}#{api}"
    jar = _resource_identity(getattr(item, "jar", ""))
    ext = _resource_identity(getattr(item, "ext", None))
    return f"csp#{stype}#{api}#{jar}#{ext}"


def _live_identity(item: Any) -> str:
    return "live#%s#%s" % (
        getattr(item, "type", ""),
        norm_url(getattr(item, "url", "") or "") or (getattr(item, "url", "") or "").strip())


def _parse_identity(item: Any) -> str:
    ext = getattr(item, "ext", None)
    return "parse#%s#%s#%s" % (
        getattr(item, "type", ""),
        norm_url(getattr(item, "url", "") or "") or (getattr(item, "url", "") or "").strip(),
        "1" if ext else "0")


def _doh_identity(item: Any) -> str:
    name = str(getattr(item, "name", "") or "").strip().lower()
    url = norm_url(getattr(item, "url", "") or "")
    ips = getattr(item, "ips", None) or []
    if isinstance(ips, str):
        ips = [ips]
    return "doh#%s#%s#%s" % (name, url, ",".join(sorted(str(i) for i in ips)))


def _rules_identity(item: Any) -> str:
    def _seq(v):
        if v is None:
            return []
        if isinstance(v, str):
            return [v.strip()]
        return [str(x).strip() for x in v]

    payload = {
        "name": (getattr(item, "name", None) or "").strip(),
        "hosts": _seq(getattr(item, "hosts", None)),
        # regex/script 顺序有语义，保持原顺序
        "regex": _seq(getattr(item, "regex", None)),
        "script": _seq(getattr(item, "script", None)),
        "exclude": _seq(getattr(item, "exclude", None)),
        "additional": getattr(item, "additional", {}) or {},
    }
    return "rules#" + _sha12(canonical_json(payload))


def _value_identity(item: Any, kind: str) -> str:
    value = getattr(item, "value", item)
    if isinstance(value, str):
        return f"{kind}#" + value.strip()
    return f"{kind}#" + canonical_json(value)


def identity_of(item: Any) -> Optional[str]:
    """返回模型实例的内容身份；未知模型返回 None（不去重）。"""
    cls = type(item).__name__
    if cls in ("CspSite", "CmsSite"):
        return _site_identity(item)
    if cls == "LiveItem":
        return _live_identity(item)
    if cls == "ParseItem":
        return _parse_identity(item)
    if cls == "DohItem":
        return _doh_identity(item)
    if cls == "RulesItem":
        return _rules_identity(item)
    if cls == "AdsItem":
        return _value_identity(item, "ads")
    if cls == "FlagsItem":
        return _value_identity(item, "flags")
    return None


# ---------------------------- 评分（选代表） ---------------------------- #

def _rank(item: Any) -> Tuple:
    """代表优先级：能证明"更好用"的排前面。

    顺序：probe_level → 有效延迟 → 4K → 测速 → 原始位置（越靠前越优先，
    由调用方通过 ``-index`` 保证稳定）。
    """
    add = getattr(item, "additional", None) or {}
    if not isinstance(add, dict):
        add = {}
    level = add.get("probe_level")
    level = level if isinstance(level, (int, float)) else 0
    latency = add.get("latency")
    latency = latency if isinstance(latency, (int, float)) else 0
    latency_ok = 1 if 0 < latency < 999 else 0
    is4k = 1 if add.get("is_4k") is True else 0
    speed = add.get("speed_val")
    speed = speed if isinstance(speed, (int, float)) else 0
    return (level, latency_ok, is4k, speed)


# ---------------------------- 模型列表去重 ---------------------------- #

def dedupe_models(items: Iterable[Any], prefer: str = "first",
                  track: bool = True) -> List[Any]:
    """按内容身份合并模型实例。

    prefer="first"：同组保留顺序最靠前的一条（filter 阶段用，保持抓取顺序）；
    prefer="best" ：同组保留评分最高的一条（探测后合并用，优先可用性）。
    同 key 不同身份一律全部保留，只打冲突标记。
    ``track=False`` 时不计入全局统计（导出层每个任务都会重复调用）。
    """
    raw = list(items)
    if not raw:
        return []
    kind = kind_of(raw[0])
    if kind and track:
        bump(f"{kind}.raw", len(raw))

    groups: Dict[str, List[Tuple[int, Any]]] = {}
    passthrough: List[Tuple[int, Any]] = []
    for idx, item in enumerate(raw):
        sig = identity_of(item)
        if sig is None:
            passthrough.append((idx, item))
        else:
            groups.setdefault(sig, []).append((idx, item))

    kept: List[Tuple[int, Any]] = []
    merged = 0
    for sig, members in groups.items():
        if len(members) == 1:
            kept.append(members[0])
            continue
        merged += len(members) - 1
        if prefer == "best":
            rep = max(members, key=lambda t: (_rank(t[1]), -t[0]))[1]
        else:
            rep = members[0][1]
        rep_idx = next(i for i, m in members if m is rep)
        aliases = []
        for _, other in members:
            if other is rep:
                continue
            okey = str(getattr(other, "key", "") or "").strip()
            rkey = str(getattr(rep, "key", "") or "").strip()
            if okey and okey != rkey and okey not in aliases:
                aliases.append(okey)
        if aliases:
            add = getattr(rep, "additional", None)
            if isinstance(add, dict):
                cur = add.setdefault("dedup_aliases", [])
                for a in aliases:
                    if a not in cur:
                        cur.append(a)
        kept.append((rep_idx, rep))
    kept.extend(passthrough)
    kept.sort(key=lambda t: t[0])
    result = [item for _, item in kept]

    # key 冲突：同 key 指向不同身份时不丢，只标冲突
    key_sig: Dict[str, str] = {}
    conflicts = 0
    for item in result:
        key = str(getattr(item, "key", "") or "").strip()
        if not key:
            continue
        sig = identity_of(item) or ""
        prev = key_sig.get(key)
        if prev is None:
            key_sig[key] = sig
        elif prev != sig:
            conflicts += 1
            add = getattr(item, "additional", None)
            if isinstance(add, dict):
                add["dedup_key_conflict"] = True

    if kind and track:
        bump(f"{kind}.merged", merged)
        bump(f"{kind}.key_conflict", conflicts)
    return result


def kind_of(item: Any) -> Optional[str]:
    cls = type(item).__name__
    if cls in ("CspSite", "CmsSite"):
        return "sites"
    if cls == "LiveItem":
        return "lives"
    if cls == "ParseItem":
        return "parses"
    if cls == "DohItem":
        return "doh"
    if cls == "RulesItem":
        return "rules"
    if cls == "AdsItem":
        return "ads"
    if cls == "FlagsItem":
        return "flags"
    return None


# ---------------------------- dict 列表去重（导出/模板层） ---------------------------- #

def _dict_identity(item: Dict[str, Any], kind: str) -> str:
    if kind == "sites":
        stype = item.get("type", "")
        api_raw = str(item.get("api", "") or "").strip()
        api = norm_url(api_raw)
        jar_raw = item.get("jar", item.get("spider", ""))
        has_spider_field = ("jar" in item) or ("spider" in item)
        is_http = api_raw.lower().startswith(("http://", "https://", "//"))

        # type 是权威判别：0/1 = CMS 接口源，3/4 = 脚本源（jar/ext 参与身份）
        try:
            type_num = int(stype)
        except (TypeError, ValueError):
            type_num = None
        if type_num in (0, 1) and is_http:
            # 完整 URL（含 path/query）参与身份，不再只用域名，
            # 避免同域不同接口被误合并
            return "cms#%s#%s" % (stype, api)
        if type_num in (3, 4):
            return "csp#%s#%s#%s#%s" % (
                stype, api or api_raw.lower(),
                _resource_identity(jar_raw), _resource_identity(item.get("ext")))
        # 类型缺失/异常时用字段特征兜底：有 jar/spider/ext 或非 http api → 脚本源
        if (not is_http) or has_spider_field or ("ext" in item):
            return "csp#%s#%s#%s#%s" % (
                stype, api or api_raw.lower(),
                _resource_identity(jar_raw), _resource_identity(item.get("ext")))
        return "cms#%s#%s" % (stype, api)
    if kind == "parses":
        return "parse#%s#%s#%s" % (
            item.get("type", ""),
            norm_url(item.get("url", "") or "") or str(item.get("url", "") or "").strip(),
            "1" if item.get("ext") else "0")
    if kind == "lives":
        return "live#%s#%s" % (
            item.get("type", ""),
            norm_url(item.get("url", "") or "") or str(item.get("url", "") or "").strip())
    if kind == "doh":
        ips = item.get("ips") or []
        if isinstance(ips, str):
            ips = [ips]
        return "doh#%s#%s#%s" % (
            str(item.get("name", "") or "").strip().lower(),
            norm_url(item.get("url", "") or ""),
            ",".join(sorted(str(i) for i in ips)))
    if kind == "rules":
        def _seq(v):
            if v is None:
                return []
            if isinstance(v, str):
                return [v.strip()]
            return [str(x).strip() for x in v]
        payload = {
            "name": str(item.get("name", "") or "").strip(),
            "hosts": _seq(item.get("hosts")),
            "regex": _seq(item.get("regex")),
            "script": _seq(item.get("script")),
            "exclude": _seq(item.get("exclude")),
            "additional": {k: v for k, v in item.items()
                           if k not in ("name", "hosts", "regex", "script", "exclude")},
        }
        return "rules#" + _sha12(canonical_json(payload))
    value = item.get("value", item)
    if isinstance(value, str):
        return f"{kind}#" + value.strip()
    return f"{kind}#" + canonical_json(value)


def dedupe_dicts(items: Sequence[Dict[str, Any]], kind: str,
                 track: bool = True) -> List[Dict[str, Any]]:
    """按内容身份合并 dict 列表，保留先出现的一条（模板优先）。"""
    raw = list(items or [])
    if track:
        bump(f"{kind}.raw", len(raw))
    seen: Dict[str, int] = {}
    result: List[Dict[str, Any]] = []
    merged = 0
    for item in raw:
        if not isinstance(item, dict):
            result.append(item)
            continue
        sig = _dict_identity(item, kind)
        if sig in seen:
            merged += 1
            continue
        seen[sig] = len(result)
        result.append(item)
    if track:
        bump(f"{kind}.merged", merged)
    return result


def ensure_unique_keys(site_list: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """导出前 key 唯一性兜底：同 key 的后来者自动改名 ``key#2``、``key#3``。

    TVBox 客户端按 key 索引站点，重复 key 会互相覆盖；旧实现是"静默丢后一条"，
    这里改成保留内容并改名，信息不丢。
    """
    used: set[str] = set()
    renamed = 0
    result: List[Dict[str, Any]] = []
    for item in site_list or []:
        if not isinstance(item, dict):
            result.append(item)
            continue
        key = str(item.get("key", "") or "").strip()
        if not key:
            key = "site_" + _sha12(str(item.get("api", "")))[:8]
        if key in used:
            base = key
            n = 2
            while f"{base}#{n}" in used:
                n += 1
            key = f"{base}#{n}"
            renamed += 1
        used.add(key)
        if item.get("key") != key:
            item = dict(item)
            item["key"] = key
        result.append(item)
    bump("sites.renamed", renamed)
    return result
