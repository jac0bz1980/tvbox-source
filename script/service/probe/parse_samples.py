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

# 样本过期阈值（天）：官方播放页通常 1~2 周就失效或被地区限制，
# 超过该天数只在日志里提示并建议重刷，不擅自改样本内容。
SAMPLE_STALE_DAYS = 7
# 由 load_parse_samples 写入：本次加载到的样本年龄（-1 表示未知），供探针日志引用
SAMPLE_AGE_DAYS = -1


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
    sample_age_days = -1
    if updated_at:
        try:
            dt = datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            age_days = (datetime.now(timezone.utc) - dt.astimezone(timezone.utc)).days
            sample_age_days = age_days
            if age_days > SAMPLE_STALE_DAYS:
                log_warn(
                    f"[ParseProbe] 官方平台样本已 {age_days} 天未更新（阈值 {SAMPLE_STALE_DAYS} 天）: {path}，"
                    f"样本失效会让 type0 解析器只能停在 browser_no_media；"
                    f"请执行 python -m script.tools.refresh_parse_samples --write")
        except Exception:
            log_warn(f"[ParseProbe] 官方平台样本 _updated_at 非法: {updated_at}")
    else:
        log_warn(f"[ParseProbe] 官方平台样本没有 _updated_at，无法判断是否过期: {path}")
    globals()["SAMPLE_AGE_DAYS"] = sample_age_days

    # 校验结论：明确 valid=0 的样本不再参与测活（拿死页面去测，只会把好解析器测成 browser_no_media）
    validated = data.get("_validated") if isinstance(data.get("_validated"), dict) else {}
    dead_by_platform: Dict[str, int] = {}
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
        check = validated.get(str(raw_key)) if isinstance(validated, dict) else None
        # refresh 工具写入 `_validated` 的语义是
        #   {platform: {"checked": n, "valid": m, "dead": bool}}
        # 只有 dead=True（至少验了 2 条候选且全失败）才剔除；旧文件没有 dead 字段时，
        # 仍按"checked>=2 且 valid==0"判定，保证兼容。
        # 单条候选失败不足以剔除：自动刷新是带预算的部分刷新，可能只验了 1 条。
        if isinstance(check, dict):
            checked_n = int(check.get("checked") or 0)
            valid_n = int(check.get("valid") or 0)
            dead_flag = check.get("dead")
            is_dead = bool(dead_flag) if dead_flag is not None else bool(
                checked_n >= 2 and valid_n <= 0)
            if checked_n > 0 and valid_n <= 0 and is_dead:
                dead_by_platform[key] = dead_by_platform.get(key, 0) + 1
                continue
        urls = []
        for u in raw_urls:
            u = str(u or "").strip()
            if u.lower().startswith(("http://", "https://")) and u not in urls:
                urls.append(u)
        if urls:
            out.setdefault(key, []).extend(urls)
    if dead_by_platform:
        log_warn(f"[ParseProbe] 已剔除校验失败样本：{dict(dead_by_platform)}"
                 f"（对应平台若无剩余样本，解析器会被记为 unverified 而不是 dead）")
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
                   max_total: int = 4,
                   spread_platforms: bool = False) -> List[Tuple[str, str]]:
    """返回 [(platform, url)]，优先 flag 声明的平台，CMS 只在域名匹配时加入。

    spread_platforms=True 时按平台轮转取样本（每平台先取 1 条）。type0 必须用它：
    旧行为是「按 flag 顺序把 2 条 qq 样本塞满」，导致 90 个嗅探型解析器实际上
    只被同一个平台的两条会员页测过，样本一旦失效就全体停在 browser_no_media。
    """
    raw_flags = list(_iter_flag_values(flags))
    platforms = normalize_platforms(flags)
    if not raw_flags:
        platforms = list(_MAJOR_PLATFORMS)
    elif not platforms:
        # 只有 seven/yzm 这类未知 flag：没有可靠官方样本，不硬测
        return []
    out: List[Tuple[str, str]] = []
    seen = set()
    if spread_platforms:
        buckets = {p: [u for u in (samples.get(p) or []) if u] for p in platforms}
        for _round in range(max(1, max_per_platform)):
            for p in platforms:
                bucket = buckets.get(p) or []
                if _round >= len(bucket):
                    continue
                url = bucket[_round]
                if url in seen:
                    continue
                out.append((p, url))
                seen.add(url)
                if len(out) >= max_total:
                    break
            if len(out) >= max_total:
                break
    else:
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
