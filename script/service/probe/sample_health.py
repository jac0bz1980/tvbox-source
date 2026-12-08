"""官方平台样本健康度检查 + 按需自动刷新。

为什么需要：`config/parse_samples.json` 里的官方播放页是固定旧页面，1~2 周就会被
换片、下线或被地区限制。样本一失效，type0 解析器不管好坏都只能停在
`browser_no_media`——这是"解析器探测准确率"最大的单一外部干扰项。

本模块把"刷样本"从人工命令变成两个闭环：

1. 工作流开跑前：样本过期（默认 7 天）或某平台校验结果 valid=0 → 只刷这些平台，
   带总预算（默认 240s），刷完重新加载样本继续跑；任何一步失败都保留旧样本。
2. 常驻调度：每周固定跑一次全平台刷新（`refresh_all`）。

不做的事：不因为"刷不到样本"就判死任何解析器；不把单条媒体直链当播放页；
不在没有浏览器（Playwright/Chrome）时硬刷。
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from script.utils.log_helper import log_info, log_warn

_MAJOR = ("qq", "qiyi", "youku", "mgtv", "bilibili")


def _samples_path(settings) -> str:
    path = str(getattr(settings, "parse_samples_file", "") or "").strip()
    if not path:
        path = os.path.join(getattr(settings, "config_dir", "config"), "parse_samples.json")
    elif not os.path.isabs(path):
        path = os.path.abspath(os.path.join(str(getattr(settings, "config_dir", "config")), path))
    return path


def inspect_samples(settings, stale_days: Optional[int] = None) -> Dict[str, Any]:
    """读样本文件，给出年龄、各平台条数、校验失效平台、是否需要刷新。"""
    from script.service.probe.parse_samples import SAMPLE_STALE_DAYS

    path = _samples_path(settings)
    limit = int(stale_days or SAMPLE_STALE_DAYS)
    out: Dict[str, Any] = {
        "path": path, "exists": os.path.exists(path), "age_days": -1,
        "platforms": {}, "dead": [], "issues": [], "need_refresh": False,
    }
    if not out["exists"]:
        out["issues"].append("missing")
        out["need_refresh"] = True
        return out
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as exc:  # noqa: BLE001
        out["issues"].append(f"unreadable:{type(exc).__name__}")
        out["need_refresh"] = True
        return out
    if not isinstance(data, dict):
        out["issues"].append("bad_format")
        out["need_refresh"] = True
        return out

    for key, value in data.items():
        if str(key).startswith("_"):
            continue
        if isinstance(value, str):
            value = [value]
        if isinstance(value, list):
            out["platforms"][str(key)] = len([u for u in value if str(u).startswith("http")])

    updated_at = str(data.get("_updated_at") or "").strip()
    if updated_at:
        try:
            dt = datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            out["age_days"] = int((datetime.now(timezone.utc) - dt.astimezone(timezone.utc)).days)
        except Exception:
            out["issues"].append("bad_updated_at")
    else:
        out["issues"].append("no_updated_at")

    validated = data.get("_validated") if isinstance(data.get("_validated"), dict) else {}
    # 每个平台自己的校验时间（部分刷新只会更新被刷到的平台）。文件级 _updated_at
    # 一旦被部分刷新刷新成"今天"，没刷到的平台就会看起来也是新的，所以按平台算年龄。
    platform_age: Dict[str, int] = {}
    for platform, check in validated.items():
        if not isinstance(check, dict):
            continue
        checked_n = int(check.get("checked") or 0)
        at = str(check.get("at") or "").strip()
        if at and checked_n > 0:
            try:
                dt = datetime.fromisoformat(at.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                platform_age[str(platform)] = int(
                    (datetime.now(timezone.utc) - dt.astimezone(timezone.utc)).days)
            except Exception:
                pass
        if checked_n <= 0 or int(check.get("valid") or 0) > 0:
            continue
        dead_flag = check.get("dead")
        is_dead = bool(dead_flag) if dead_flag is not None else checked_n >= 2
        if is_dead:
            out["dead"].append(str(platform))
    out["platform_age"] = platform_age
    if platform_age:
        # 取最老的平台年龄做有效年龄，避免部分刷新掩盖未刷新平台的过期
        out["age_days"] = max([out["age_days"]] + list(platform_age.values()))

    if out["age_days"] < 0 or out["age_days"] > limit:
        out["issues"].append("stale")
    if out["dead"]:
        out["issues"].append("dead_platforms")
    if not out["platforms"]:
        out["issues"].append("no_samples")
    out["need_refresh"] = any(i in out["issues"] for i in ("stale", "dead_platforms", "no_samples", "missing"))
    return out


def _write_last_report(settings, payload: Dict[str, Any]) -> None:
    """把最近一次样本健康/刷新结果落到 output，便于复盘"这轮结论是不是被样本拖累"。

    同时追加一行到 `sample_health_history.jsonl`（只保留最近 200 行），
    这样能看出"样本是不是一周比一周差"，而不是只有一个最新快照。
    """
    try:
        out_dir = str(getattr(settings, "output_dir", "output") or "output")
        os.makedirs(out_dir, exist_ok=True)
        path = os.path.join(out_dir, "sample_health_last.json")
        payload = dict(payload)
        payload["at"] = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2, default=str)
        os.replace(tmp, path)

        hist = os.path.join(out_dir, "sample_health_history.jsonl")
        after = payload.get("after") or {}
        line = {
            "at": payload["at"],
            "stage": payload.get("stage"),
            "age_days": after.get("age_days"),
            "issues": after.get("issues"),
            "dead": after.get("dead"),
            "platforms": after.get("platforms"),
            "refresh": payload.get("refresh"),
        }
        lines: List[str] = []
        if os.path.exists(hist):
            with open(hist, "r", encoding="utf-8") as f:
                lines = f.read().splitlines()[-199:]
        lines.append(json.dumps(line, ensure_ascii=False, default=str))
        with open(hist, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    except Exception as exc:  # noqa: BLE001
        log_warn(f"[SampleHealth] 写健康报告失败 {type(exc).__name__}: {exc}")


def refresh_by_platform(settings, platforms: List[str], total_budget: float = 240.0,
                        max_per_platform: int = 2) -> Dict[str, Any]:
    """按平台分配时间片逐个刷新：慢平台不会因为前一个平台吃满预算而整轮轮不到。

    每个平台单独调用一次刷新工具，写回时按平台合并，互不覆盖。平台按"自己的
    校验时间最旧优先"排序，dead 平台排最前。
    """
    report = inspect_samples(settings)
    age_map = report.get("platform_age") or {}
    dead = set(report.get("dead") or [])
    order = sorted(platforms, key=lambda p: (0 if p in dead else 1,
                                            -int(age_map.get(p, 999))))
    n = max(1, len(order))
    per = max(45.0, float(total_budget) / n)
    results: Dict[str, Any] = {}
    for platform in order:
        res = refresh_samples(settings, [platform], budget_seconds=per,
                              max_per_platform=max_per_platform)
        results[platform] = {"ok": res.get("ok"), "seconds": res.get("seconds")}
        log_info(f"[SampleHealth] 分平台刷新 {platform} ok={res.get('ok')} "
                 f"耗时={res.get('seconds')}s 时间片={per:.0f}s")
    return {"ok": all(v.get("ok") for v in results.values()) if results else False,
            "per_platform_budget": round(per, 1), "platforms": results}


def refresh_samples(settings, platforms: Optional[List[str]] = None,
                    budget_seconds: float = 240.0,
                    max_per_platform: int = 2,
                    keep_browser: bool = True) -> Dict[str, Any]:
    """调用刷新工具；返回 {ok, stats, path}。异常一律吞掉并记录，不阻塞主流程。

    keep_browser 默认 True：这个入口只会在工作流进程内被调用，BrowserSniffer 是
    单例，刷新结束时关掉会把主流程正在用的浏览器一起关掉。
    """
    path = _samples_path(settings)
    args = ["--samples", path, "--write",
            "--max-per-platform", str(max(1, int(max_per_platform))),
            "--budget-seconds", str(max(0.0, float(budget_seconds)))]
    if keep_browser:
        args.append("--keep-browser")
    if platforms:
        args += ["--platforms", ",".join(platforms)]
    try:
        from script.tools import refresh_parse_samples as refresh_mod
        t0 = datetime.now()
        code = refresh_mod.main(args)
        return {"ok": code == 0, "code": code, "path": path,
                "seconds": round((datetime.now() - t0).total_seconds(), 1)}
    except SystemExit as exc:
        return {"ok": False, "code": getattr(exc, "code", 1), "path": path, "error": "SystemExit"}
    except Exception as exc:  # noqa: BLE001
        log_warn(f"[SampleHealth] 刷新异常 {type(exc).__name__}: {exc}")
        return {"ok": False, "path": path, "error": f"{type(exc).__name__}"}


def maybe_refresh_samples(settings, browser=None,
                          budget_seconds: float = 240.0) -> Dict[str, Any]:
    """工作流开跑前的守卫：只在样本有问题且浏览器可用时刷新。"""
    enabled = bool(getattr(settings, "parse_samples_autorefresh", True))
    report = inspect_samples(settings)
    if not enabled:
        if report["need_refresh"]:
            log_info(f"[SampleHealth] 样本需要刷新但已关闭自动刷新：{report['issues']}")
        return {**report, "action": "disabled"}
    if not report["need_refresh"]:
        return {**report, "action": "skip"}
    if browser is not None and not bool(getattr(browser, "available", False)):
        log_warn(f"[SampleHealth] 样本需要刷新（{report['issues']}）但浏览器不可用，沿用旧样本")
        return {**report, "action": "no_browser"}

    targets: List[str] = []
    if "stale" in report["issues"] or "no_samples" in report["issues"] or "missing" in report["issues"]:
        targets = [p for p in _MAJOR if report["platforms"].get(p) is not None] or list(_MAJOR)
    for p in report["dead"]:
        if p not in targets:
            targets.append(p)

    log_info(f"[SampleHealth] 样本需要刷新 issues={report['issues']} "
             f"age={report['age_days']}天 targets={targets or '全部'} "
             f"预算={budget_seconds:.0f}s")
    multi = len(targets) > 1
    if multi:
        res = refresh_by_platform(settings, targets, total_budget=budget_seconds)
    else:
        res = refresh_samples(settings, targets or None, budget_seconds=budget_seconds)
    after = inspect_samples(settings)
    log_info(f"[SampleHealth] 刷新完成 ok={res.get('ok')} "
             f"耗时={res.get('seconds')}s 新年龄={after['age_days']}天 "
             f"stale={'stale' in after['issues']} dead={after['dead']}")
    _write_last_report(settings, {"stage": "workflow", "before": report,
                                  "refresh": res, "after": after})
    return {**after, "action": "refreshed", "refresh": res}


def refresh_all(settings, budget_seconds: float = 600.0) -> Dict[str, Any]:
    """常驻调度的每周全量刷新入口（不判断是否需要，直接刷）。"""
    enabled = bool(getattr(settings, "parse_samples_autorefresh", True))
    if not enabled:
        log_info("[SampleHealth] 自动刷新已关闭，跳过定时刷新")
        return {"ok": False, "action": "disabled"}
    log_info(f"[SampleHealth] 定时刷新全部平台样本，预算={budget_seconds:.0f}s")
    # 定时刷新同样按平台分时间片：600s 全平台串行时，前两个平台吃满后剩下的会轮空。
    res = refresh_by_platform(settings, list(_MAJOR), total_budget=budget_seconds,
                              max_per_platform=3)
    after = inspect_samples(settings)
    log_info(f"[SampleHealth] 定时刷新完成 ok={res.get('ok')} 年龄={after['age_days']}天 "
             f"issues={after['issues']}")
    _write_last_report(settings, {"stage": "scheduler", "refresh": res, "after": after})
    return {"ok": res.get("ok"), "action": "refresh_all", "after": after, "refresh": res}
