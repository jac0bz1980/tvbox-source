"""解析器 flag / ext / URL 形态的规范化工具（第五十四批）。

目的：客户端（TVBox / FongMi 系）按 `ext.flag` 与配置里的 `flags` 数组做平台匹配，
只认标准 token；历史数据里混入的中文别名、带空格异体和重复项会让匹配直接失败。
这里统一收敛成客户端可识别的形态，并给出"客户端能否拼接播放地址"的判定。

不改变探测语义：ParseProbe 仍可读原始 flag（parse_samples 有自己的别名表）。
"""
from __future__ import annotations

import copy
import re
from typing import Any, Dict, Iterable, List

# 标准 token（客户端 flags 数组 / 解析器 ext.flag 通用）
STANDARD_FLAGS = (
    "qq", "qiyi", "youku", "mgtv", "imgo", "bilibili",
    "sohu", "letv", "leshi", "pptv", "xigua", "1905", "m1905", "wasu",
)

# 别名 → 标准 token；键按"去掉空格 + 小写"后匹配
_ALIAS = {
    "腾讯": "qq", "腾讯视频": "qq", "tencent": "qq", "v.qq": "qq", "vqq": "qq",
    "爱奇艺": "qiyi", "奇艺": "qiyi", "爱奇艺视频": "qiyi", "iqiyi": "qiyi",
    "优酷": "youku", "优酷视频": "youku", "tucheng": "youku",
    "芒果": "mgtv", "芒果tv": "mgtv", "mango": "mgtv",
    "哔哩哔哩": "bilibili", "哔哩": "bilibili", "b站": "bilibili", "bili": "bilibili",
    "搜狐": "sohu", "搜狐视频": "sohu",
    "乐视": "letv", "leshi": "letv",
    "西瓜": "xigua", "西瓜视频": "xigua",
    "1905电影网": "1905",
}

_HEADER_KEYS = {
    "user-agent": "User-Agent",
    "ua": "User-Agent",
    "referer": "Referer",
    "referrer": "Referer",
    "origin": "Origin",
    "cookie": "Cookie",
}

_SPACE_RE = re.compile(r"\s+")


def _iter_values(raw: Any) -> Iterable[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        text = raw.replace("，", ",").replace("|", ",").replace("、", ",")
        return [x for x in (p.strip() for p in text.split(",")) if x]
    if isinstance(raw, (list, tuple, set)):
        out: List[str] = []
        for item in raw:
            out.extend(_iter_values(item))
        return out
    text = str(raw).strip()
    return [text] if text else []


def normalize_flag_token(raw: str) -> str:
    """单个 flag → 标准 token；无法归属的自定义 token 保留小写形式（去空格）。"""
    token = _SPACE_RE.sub("", str(raw or "")).strip()
    if not token:
        return ""
    low = token.lower()
    if low in _ALIAS:
        return _ALIAS[low]
    if low in STANDARD_FLAGS:
        return low
    # 纯 ASCII 自定义 flag（如 FYNB / seven）保留，客户端可原样匹配
    if re.fullmatch(r"[A-Za-z0-9_.\-]{1,24}", token):
        return low
    # 中文别名未命中（少见的组合词）：保留原文会污染匹配，直接丢弃
    return ""


def normalize_flags(raw: Any, keep_custom: bool = True) -> List[str]:
    """flag 列表归一化：别名转标准 token、去重、去空。"""
    out: List[str] = []
    seen = set()
    for value in _iter_values(raw):
        token = normalize_flag_token(value)
        if not token or token in seen:
            continue
        if not keep_custom and token not in STANDARD_FLAGS:
            continue
        seen.add(token)
        out.append(token)
    return out


def normalize_header(header: Any) -> Dict[str, str]:
    """header 规范化：键名统一成客户端常见的写法，值保持原样。"""
    if not isinstance(header, dict):
        return {}
    out: Dict[str, str] = {}
    for key, value in header.items():
        name = _HEADER_KEYS.get(str(key).strip().lower(), str(key).strip())
        if not name:
            continue
        text = str(value if value is not None else "").strip()
        if text:
            out[name] = text
    return out


def normalize_parse_ext(ext: Any) -> Any:
    """解析器 ext 归一化：flag/flags → flag；header 键名规范化。

    空 ext 返回 None（不输出空对象）。其它字段（如 `params`）原样保留。
    """
    if not isinstance(ext, dict):
        return ext
    out = copy.deepcopy(ext)
    flags_raw = out.pop("flags", None)
    flag_raw = out.pop("flag", None)
    merged = normalize_flags([flag_raw, flags_raw] if isinstance(flags_raw, list)
                             else [flag_raw, flags_raw])
    if merged:
        out["flag"] = merged
    header = out.get("header")
    if header is not None:
        norm = normalize_header(header)
        if norm:
            out["header"] = norm
        else:
            out.pop("header", None)
    return out or None


def parse_url_client_compatible(url: Any) -> bool:
    """导出前判定：客户端把播放页拼到哪个参数上。

    TVBox / FongMi 系统一按 `url=`（或模板占位 `{url}`）拼接；`?v=` / `?vurl=` /
    `?jx=` 这类接口在客户端里拼出来的地址参数名不对，天然不可能成功。
    """
    text = str(url or "").strip()
    if not text.lower().startswith(("http://", "https://")):
        return False
    if "{url}" in text:
        return True
    # 必须是独立参数名 url，不能把 ?vurl= / ?playurl= 这类子串误判为可拼接
    return bool(re.search(r"(?:[?&/]url=|(?<![A-Za-z0-9_])url=$)", text, re.I))


def platform_flags(parse_ext: Any) -> List[str]:
    """解析器声明支持的平台 token（已归一化）。"""
    if not isinstance(parse_ext, dict):
        return []
    raw = parse_ext.get("flag")
    if raw is None:
        raw = parse_ext.get("flags")
    return normalize_flags(raw)
