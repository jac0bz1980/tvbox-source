"""解析器审计报告（第五十四批）：把每个平台的候选/可用/gated 分布写成人可读的 Markdown。

输出到 `output/report/parses_audit.md`，不随订阅发布。
"""
from __future__ import annotations

import os
from collections import Counter, defaultdict
from typing import Any, Dict, Iterable, List

from script.utils.parse_flags import platform_flags

_STATUS_CN = {
    "alive": "可用（多平台/多片验证）",
    "verified_single": "单条验证出流",
    "unverified": "未验证（样本/浏览器未得出结论）",
    "gated": "需登录/密钥",
    "blocked": "被平台拦截",
    "dead": "死链/固定输出",
}


def _additional(item: Any) -> Dict[str, Any]:
    add = getattr(item, "additional", None)
    return add if isinstance(add, dict) else {}


def _status(item: Any) -> str:
    return str(_additional(item).get("parse_status") or "unknown")


def _plat_map(item: Any) -> Dict[str, str]:
    raw = _additional(item).get("parse_platform_status")
    return raw if isinstance(raw, dict) else {}


def _cell(text: Any, limit: int = 90) -> str:
    value = str(text or "").replace("|", "\\|").replace("\n", " ")
    return value[:limit]


def collect_summary(items: Iterable[Any]) -> Dict[str, Any]:
    """统计：状态分布、平台维度分布、每个平台可用的解析器名。"""
    items = list(items or [])
    status = Counter(_status(x) for x in items)
    platform = defaultdict(Counter)
    usable = defaultdict(list)
    for item in items:
        for plat, state in _plat_map(item).items():
            platform[str(plat)][str(state)] += 1
            if str(state) == "ok":
                usable[str(plat)].append(str(getattr(item, "name", "") or ""))
    return {
        "total": len(items),
        "status": dict(status),
        "platform": {k: dict(v) for k, v in platform.items()},
        "usable": {k: v for k, v in usable.items()},
    }


def write_parse_audit(path: str, items: Iterable[Any]) -> str:
    """写审计报告，返回实际路径（失败返回空串）。"""
    rows = list(items or [])
    summary = collect_summary(rows)
    parent = os.path.dirname(os.path.abspath(path))
    try:
        os.makedirs(parent, exist_ok=True)
        lines: List[str] = ["# 解析器池审计报告", ""]
        lines.append("说明：本文件只用于排查，不随订阅发布。"
                     "`可用` 指客户端探测已验证出流；`需登录/密钥` 只在客户端带登录态时才可能可用。")
        lines.append("")
        lines.append("## 1. 总览")
        lines.append("")
        lines.append("| 状态 | 条数 |")
        lines.append("|---|---|")
        for key, num in sorted(summary["status"].items(), key=lambda kv: -kv[1]):
            lines.append(f"| `{key}`（{_STATUS_CN.get(key, key)}） | {num} |")
        lines.append(f"| **合计** | {summary['total']} |")
        lines.append("")
        if summary["platform"]:
            lines.append("## 2. 平台维度")
            lines.append("")
            lines.append("| 平台 | ok | 需登录 | 密钥失效 | 拦截 | 无媒体/未验证 | 可用解析器 |")
            lines.append("|---|---|---|---|---|---|---|")
            for plat in sorted(summary["platform"]):
                stats = summary["platform"][plat]
                names = "、".join(summary["usable"].get(plat, [])[:4]) or "—"
                lines.append(
                    f"| `{plat}` | {stats.get('ok', 0)} | {stats.get('needs_login', 0)} | "
                    f"{stats.get('key_invalid', 0)} | {stats.get('blocked', 0)} | "
                    f"{stats.get('no_media', 0) + stats.get('timeout', 0)} | {_cell(names, 120)} |")
            lines.append("")
        lines.append("## 3. 导出候选（alive / verified_single）")
        lines.append("")
        lines.append("| 名称 | type | flag | 状态 | 平台结果 | URL |")
        lines.append("|---|---|---|---|---|---|")
        for item in rows:
            st = _status(item)
            if st not in ("alive", "verified_single"):
                continue
            ext = getattr(item, "ext", None) or {}
            flags = "、".join(platform_flags(ext)) or "—"
            pmap = "；".join(f"{k}={v}" for k, v in sorted(_plat_map(item).items())) or "—"
            lines.append(f"| {_cell(getattr(item, 'name', ''), 40)} | {getattr(item, 'type', '')} | "
                         f"{_cell(flags, 60)} | `{st}` | {_cell(pmap, 80)} | "
                         f"{_cell(getattr(item, 'url', ''), 80)} |")
        lines.append("")
        lines.append("## 4. 未导出项（按原因）")
        lines.append("")
        lines.append("| 状态 | 名称 | 原因 | 平台结果 |")
        lines.append("|---|---|---|---|")
        for item in rows:
            st = _status(item)
            if st in ("alive", "verified_single"):
                continue
            add = _additional(item)
            reason = add.get("parse_error") or add.get("parse_reason") or ""
            pmap = "；".join(f"{k}={v}" for k, v in sorted(_plat_map(item).items())) or "—"
            lines.append(f"| `{st}` | {_cell(getattr(item, 'name', ''), 40)} | "
                         f"{_cell(reason, 60)} | {_cell(pmap, 80)} |")
        lines.append("")
        os.makedirs(parent, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines))
        os.replace(tmp, path)
        return path
    except Exception:  # noqa: BLE001 - 报告失败不影响主流程
        return ""
