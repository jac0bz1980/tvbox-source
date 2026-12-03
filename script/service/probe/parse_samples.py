"""解析器测活样本选择。

原则：
- VIP/官方平台解析器优先用其 `ext.flag` 声明的平台样本；
- CMS 播放地址只在域名与官方平台匹配时作为补充，不作为主判据；
- 未知 flag（例如 seven/yzm 等非公开平台）没有可靠官方样本时，不做硬失败。
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from typing import Dict, Iterable, List, Sequence, Tuple
from urllib.parse import urlparse

from script.utils.log_helper import log_warn

# ext.flag / 中文平台名归一化
_PLATFORM_ALIASES = {
    "qq": "qq", "腾讯": "qq", "tencent": "qq", "v.qq": "qq",
    "qiyi": "qiyi", "爱奇艺": "qiyi", "奇艺": "qiyi", "iqiyi": "qiyi", "imgo": "qiyi",
    "youku": "youku", "优酷": "youku", "tucheng": "youku",
    "mgtv": "mgtv", "芒果": "mgtv", "mango": "mgtv",
    "bilibili": "bilibili", "哔哩哔哩": "bilibili", "哔哩": "bilibili", "b站": "bilibili",
    "sohu": "sohu", "搜狐": "sohu",
    "letv": "letv", "乐视": "letv", "leshi": "letv",
    "pptv": "pptv",
    "xigua": "xigua", "西瓜": "xigua",
    "1905": "1905",
}
_PLATFORM_DOMAINS = {
    "qq": ("qq.com",),
    "qiyi": ("iqiyi.com", "iq.com"),
    "youku": ("youku.com",),
    "mgtv": ("mgtv.com",),
    "bilibili": ("bilibili.com",),
    "sohu": ("sohu.com",),
    "letv": ("le.com", "letv.com"),
    "pptv": ("pptv.com",),
    "xigua": ("ixigua.com",),
    "1905": ("1905.com",),
}
_MAJOR_PLATFORMS = ("qq", "qiyi", "youku", "mgtv", "bilibili")


def _iter_flag_values(flags) -> Iterable[str]:
    if flags is None:
        return []
    if isinstance(flags, str):
        raw = flags.replace("，", ",").replace("|", ",").split(",")
        return [x.strip() for x in raw if x.strip()]
    if isinstance(flags, (list, tuple, set)):
        out: List[str] = []
        for item in flags:
            out.extend(_iter_flag_values(item))
        return out
    return [str(flags).strip()] if str(flags).strip() else []


def normalize_platforms(flags) -> List[str]:
    out: List[str] = []
    for value in _iter_flag_values(flags):
        key = _PLATFORM_ALIASES.get(value.lower(), _PLATFORM_ALIASES.get(value))
        if key and key not in out:
            out.append(key)
    return out


def load_parse_samples(path: str = "", config_dir: str = "") -> Dict[str, List[str]]:
    """读取 config/parse_samples.json；不存在/非法时返回空表，不阻塞主流程。"""
    if not path:
        path = "parse_samples.json"
    if not os.path.isabs(path):
        path = os.path.abspath(os.path.join(config_dir or "config", path))
    if not os.path.exists(path):
        log_warn(f"[ParseProbe] 官方平台样本不存在: {path}，功能验证将退化为可达性")
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as exc:  # noqa: BLE001
        log_warn(f"[ParseProbe] 官方平台样本读取失败: {path}: {exc}")
        return {}
    if not isinstance(data, dict):
        return {}
    updated_at = str(data.get("_updated_at") or "").strip()
    if updated_at:
        try:
            dt = datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            age_days = (datetime.now(timezone.utc) - dt.astimezone(timezone.utc)).days
            if age_days > 30:
                log_warn(f"[ParseProbe] 官方平台样本已 {age_days} 天未更新: {path}")
        except Exception:
            log_warn(f"[ParseProbe] 官方平台样本 _updated_at 非法: {updated_at}")
    else:
        log_warn(f"[ParseProbe] 官方平台样本没有 _updated_at，无法判断是否过期: {path}")
    validated = data.get("_validated")
    if isinstance(validated, dict):
        stale = [str(k) for k, v in validated.items()
                 if isinstance(v, dict) and int(v.get("valid") or 0) <= 0]
        if stale:
            log_warn(f"[ParseProbe] 官方平台样本校验失败，仍沿用旧链接: {','.join(stale)}")
    out: Dict[str, List[str]] = {}
    for raw_key, raw_urls in data.items():
        if str(raw_key).startswith("_"):
            continue
        key = _PLATFORM_ALIASES.get(str(raw_key).lower(), _PLATFORM_ALIASES.get(str(raw_key)))
        if not key:
            continue
        if isinstance(raw_urls, str):
            raw_urls = [raw_urls]
        if not isinstance(raw_urls, list):
            continue
        urls = []
        for u in raw_urls:
            u = str(u or "").strip()
            if u.lower().startswith(("http://", "https://")) and u not in urls:
                urls.append(u)
        if urls:
            out.setdefault(key, []).extend(urls)
    return out


def _domain_matches(url: str, platform: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return False
    return any(host == d or host.endswith("." + d) for d in _PLATFORM_DOMAINS.get(platform, ()))


def platform_for_url(url: str) -> str:
    """把官方平台播放页归一到 qq/qiyi/youku/mgtv/...；非官方页返回空串。

    只按域名判断，不看 URL 参数，避免把普通 CMS 的 /play?url=... 误判成平台页。
    """
    for platform in _PLATFORM_DOMAINS:
        if _domain_matches(url, platform):
            return platform
    return ""


def select_samples(flags, samples: Dict[str, List[str]],
                   cms_urls: Sequence[str] | None = None,
                   max_per_platform: int = 2,
                   max_total: int = 4) -> List[Tuple[str, str]]:
    """返回 [(platform, url)]，优先 flag 声明的平台，CMS 只在域名匹配时加入。"""
    raw_flags = list(_iter_flag_values(flags))
    platforms = normalize_platforms(flags)
    if not raw_flags:
        platforms = list(_MAJOR_PLATFORMS)
    elif not platforms:
        # 只有 seven/yzm 这类未知 flag：没有可靠官方样本，不硬测
        return []
    out: List[Tuple[str, str]] = []
    seen = set()
    for p in platforms:
        added = 0
        for url in (samples.get(p) or []):
            if url in seen:
                continue
            out.append((p, url))
            seen.add(url)
            added += 1
            if added >= max_per_platform or len(out) >= max_total:
                break
        if len(out) >= max_total:
            break
    for url in (cms_urls or []):
        if len(out) >= max_total:
            break
        if not isinstance(url, str) or url in seen:
            continue
        for p in platforms:
            if _domain_matches(url, p):
                out.append((p, url))
                seen.add(url)
                break
    return out
