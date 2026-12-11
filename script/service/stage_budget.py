"""阶段预算 + 按历史收益排序（第五十一批）。

目的：
- 整轮运行有时间上限时，先跑历史收益高的阶段，把低收益阶段让到后面或直接跳过，
  而不是每个阶段都全量跑完再发现超时；
- 每个可独立裁剪的阶段（script/video/4k）有独立预算，到点后剩余目标标
  `budget_skipped`，不判死、不删站；
- 历史收益落盘 `output/cache/stage_stats.json`：记录每阶段耗时与有效产出，
  下一轮按 `有效产出/耗时` 排序（EMA 平滑，避免单轮抖动）。

口径：
- script 有效 = probe_level>=700 的站点数（真可用）；
- video 有效 = speed_status=ok 的站点数；
- 4k 有效 = confirmed_4k 线路/站点数（探针自己统计）；
- t4 有效 = remote/direct 可用站点数。
预算单位统一为秒；0 表示不限。
"""

from __future__ import annotations

import json
import os
import time
from typing import Dict, Iterable, List, Optional


_STAGES = ("script_probe", "video", "4k", "t4")


class StageBudget:
    def __init__(self, path: str = "", enabled: bool = True,
                 total_minutes: float = 0.0,
                 stage_minutes: Optional[Dict[str, float]] = None,
                 history: bool = True) -> None:
        self.enabled = bool(enabled)
        self.path = str(path or "")
        self.history_enabled = bool(history) and bool(self.path)
        self.total_seconds = max(0.0, float(total_minutes or 0.0) * 60.0)
        self.stage_seconds: Dict[str, float] = {
            k: max(0.0, float((stage_minutes or {}).get(k) or 0.0) * 60.0)
            for k in _STAGES
        }
        self._run_start = 0.0
        self._stage_start: Dict[str, float] = {}
        self._deadlines: Dict[str, float] = {}
        self._data: Dict[str, dict] = {}
        self._load()

    # ---------------- 历史 ----------------
    def _load(self) -> None:
        if not (self.history_enabled and os.path.isfile(self.path)):
            return
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                self._data = {k: v for k, v in (raw.get("stages") or {}).items()
                              if isinstance(v, dict)}
        except Exception:  # noqa: BLE001
            self._data = {}

    def _ema(self, stage: str, key: str) -> float:
        try:
            return float((self._data.get(stage) or {}).get(key) or 0.0)
        except (TypeError, ValueError):
            return 0.0

    def projected_seconds(self, stage: str) -> float:
        return self._ema(stage, "ema_seconds")

    def roi(self, stage: str) -> float:
        """历史收益：有效产出 / 秒。没有历史返回 0。"""
        sec = self._ema(stage, "ema_seconds")
        useful = self._ema(stage, "ema_useful")
        return (useful / sec) if sec > 0 else 0.0

    def order(self, stages: Iterable[str]) -> List[str]:
        """按历史 ROI 降序；没有历史的阶段按传入顺序排后面。"""
        items = list(stages)
        if not self.history_enabled:
            return items
        return sorted(items, key=lambda s: (-self.roi(s), items.index(s)))

    # ---------------- 运行期 ----------------
    def start_run(self) -> None:
        self._run_start = time.monotonic()

    def remaining_global(self) -> Optional[float]:
        if not self.enabled or not self.total_seconds:
            return None
        return self.total_seconds - (time.monotonic() - self._run_start)

    def start_stage(self, stage: str) -> Optional[float]:
        """登记阶段开始，返回该阶段 deadline（monotonic）；None 表示不限。"""
        now = time.monotonic()
        self._stage_start[stage] = now
        caps = []
        limit = self.stage_seconds.get(stage) or 0.0
        if self.enabled and limit:
            caps.append(now + limit)
        rem = self.remaining_global()
        if rem is not None:
            caps.append(now + max(0.0, rem))
        deadline = min(caps) if caps else None
        if deadline is not None:
            self._deadlines[stage] = deadline
        return deadline

    def deadline(self, stage: str) -> Optional[float]:
        return self._deadlines.get(stage)

    def exhausted(self, stage: str = "") -> bool:
        if not self.enabled:
            return False
        rem = self.remaining_global()
        if rem is not None and rem <= 0:
            return True
        dl = self._deadlines.get(stage) if stage else None
        return bool(dl is not None and time.monotonic() >= dl)

    def plan_optional(self, stages: Iterable[str]) -> List[str]:
        """可选阶段排序并裁掉跑不完的尾部。

        - 按历史 ROI 降序；
        - 若全局剩余预算不足以覆盖下一阶段的历史耗时，则跳过该阶段及其后面的阶段。
        """
        ordered = self.order(stages)
        if not (self.enabled and self.total_seconds):
            return ordered
        rem = self.remaining_global() or 0.0
        keep: List[str] = []
        for stage in ordered:
            est = self.projected_seconds(stage)
            if est and rem < est * 0.5:      # 剩不到历史耗时一半，跑了也是半截
                break
            keep.append(stage)
            if est:
                rem -= est
        return keep

    def finish_stage(self, stage: str, useful: int = 0) -> None:
        started = self._stage_start.pop(stage, 0.0)
        self._deadlines.pop(stage, None)
        if not started or not self.history_enabled:
            return
        seconds = max(0.5, time.monotonic() - started)
        item = dict(self._data.get(stage) or {})
        prev_runs = int(item.get("runs") or 0)
        runs = prev_runs + 1
        item["runs"] = runs
        alpha = 0.4 if prev_runs >= 3 else (1.0 / runs)
        prev_sec = float(item.get("ema_seconds") or 0.0)
        prev_use = float(item.get("ema_useful") or 0.0)
        item["ema_seconds"] = round(seconds if prev_runs == 0 else
                                    prev_sec + alpha * (seconds - prev_sec), 2)
        item["ema_useful"] = round(float(useful) if prev_runs == 0 else
                                   prev_use + alpha * (float(useful) - prev_use), 3)
        item["last_seconds"] = round(seconds, 1)
        item["last_useful"] = int(useful)
        item["roi"] = round(item["ema_useful"] / item["ema_seconds"], 4) if item["ema_seconds"] else 0.0
        self._data[stage] = item

    def save(self) -> None:
        if not (self.history_enabled and self.path):
            return
        try:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"updated": int(time.time()), "stages": self._data},
                          f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.path)
        except Exception:  # noqa: BLE001
            pass

    def summary(self) -> str:
        if not self.history_enabled:
            return "阶段预算：未启用历史统计"
        parts = []
        for stage in _STAGES:
            item = self._data.get(stage) or {}
            if not item:
                continue
            parts.append(f"{stage}: 历史{float(item.get('ema_seconds') or 0):.0f}s/"
                         f"有效{int(float(item.get('ema_useful') or 0))}"
                         f"(ROI={float(item.get('roi') or 0):.2f})")
        return "阶段预算：" + ("；".join(parts) if parts else "暂无历史")
