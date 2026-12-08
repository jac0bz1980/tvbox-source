"""ParseProbe 跨轮判定记忆：地区可用性 + gated 投票。

两个持久化用途（都只影响"原因归因"和"抗瞬态"，不改变判活阈值）：

1. 地区/样本可用性：同一解析器域名 + 同一平台样本，连续 N 轮都没有任何媒体活动，
   说明更可能是"这台机器打不开该平台"（IP/地区限制、样本失效），而不是解析器坏。
   连续 3 轮仍无媒体时把原因从 ``browser_no_media`` 改成 ``region_blocked``，
   状态仍为 unverified（绝不判死）。出流一次即清零。
2. gated 投票：某些解析器长期是 gated_key / gated_login，偶尔一次上游 5xx 会把它
   翻成 blocked/dead。最近 3 轮一致为同一 gated 原因、本轮只是瞬态失败时，沿用
   历史结论并标记 ``parse_vote=carried``。

存储是单个 JSON 文件，写坏只会退化成"没有记忆"，不会影响探测本身。
"""
from __future__ import annotations

import json
import os
import threading
import time
from typing import Any, Dict, List, Optional

# 连续多少轮无媒体才认定"这台机器打不开"
REGION_BLOCK_ROUNDS = 3
# gated 投票保留最近几轮结论
VOTE_HISTORY = 3

# 视为"页面确实没有媒体活动"的原因（不含超时/网络错误：那是没测完）
NO_MEDIA_REASONS = {
    "browser_no_media",
    "browser_no_video",
    "no_media",
    "video_content_type",
    "empty_page",
    "html_body",
}

# 视为瞬态失败、可以被历史 gated 结论覆盖的原因
TRANSIENT_REASONS = {
    "server",
    "http_5xx",
    "timeout",
    "browser_timeout",
    "probe_timeout",
    "network",
    "network_failed",
    "other",
    "no_url",
    "dns",
}

GATED_REASONS = {"gated_login", "gated_key"}


class ParseVerdictStore:
    """JSON 文件支撑的轻量记忆，线程安全，写入失败自动忽略。"""

    def __init__(self, path: str, enabled: bool = True):
        self.path = path or ""
        self.enabled = bool(enabled) and bool(path)
        self._lock = threading.Lock()
        self._data: Dict[str, Any] = {"region": {}, "votes": {}}
        self._dirty = False
        self._load()

    # ---------- 持久化 ----------
    def _load(self) -> None:
        if not self.enabled or not os.path.exists(self.path):
            return
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                if isinstance(data.get("region"), dict):
                    self._data["region"] = data["region"]
                if isinstance(data.get("votes"), dict):
                    self._data["votes"] = data["votes"]
        except Exception:
            # 坏文件当作没有记忆，不阻塞探测
            self._data = {"region": {}, "votes": {}}

    def save(self) -> None:
        if not self.enabled or not self._dirty:
            return
        with self._lock:
            # 订阅源会不断换域名：限制条目数，避免记忆文件无限膨胀
            votes = self._data.get("votes") or {}
            if len(votes) > 800:
                for k in list(votes.keys())[:len(votes) - 800]:
                    votes.pop(k, None)
            region = self._data.get("region") or {}
            if len(region) > 800:
                for k in list(region.keys())[:len(region) - 800]:
                    region.pop(k, None)
            payload = json.dumps(self._data, ensure_ascii=False)
            self._dirty = False
        try:
            os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
            tmp = f"{self.path}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(payload)
            os.replace(tmp, self.path)
        except Exception:
            pass

    # ---------- 地区可用性 ----------
    @staticmethod
    def region_key(host: str, platform: str) -> str:
        return f"{host}|{platform or 'any'}"

    def region_count(self, host: str, platform: str, ttl_days: float = 7.0) -> int:
        """累计轮数；超过 ttl_days 没有新观测就自动过期（保证平台恢复后能被重新测到）。"""
        if not host:
            return 0
        with self._lock:
            row = self._data["region"].get(self.region_key(host, platform)) or {}
        try:
            count = int(row.get("count") or 0)
        except Exception:
            return 0
        last = str(row.get("last") or "")
        if count and last and ttl_days:
            try:
                ts = time.mktime(time.strptime(last, "%Y-%m-%d %H:%M:%S"))
                if time.time() - ts > ttl_days * 86400:
                    return 0
            except Exception:
                pass
        return count

    def region_bump(self, host: str, platform: str) -> int:
        """记一次"该 host 在该平台没有任何媒体活动"，返回累计轮数。"""
        if not self.enabled or not host:
            return 0
        if platform not in ("qq", "qiyi", "youku", "mgtv", "bilibili"):
            # 非官方平台样本（CMS 页等）不具备"地区可用性"含义
            return 0
        key = self.region_key(host, platform)
        with self._lock:
            row = self._data["region"].setdefault(key, {})
            row["count"] = int(row.get("count") or 0) + 1
            row["last"] = time.strftime("%Y-%m-%d %H:%M:%S")
            self._dirty = True
            return int(row["count"])

    def region_reset(self, host: str) -> None:
        """出流一次即清零该 host 的所有平台计数。"""
        if not self.enabled or not host:
            return
        with self._lock:
            drop = [k for k in self._data["region"] if k.split("|", 1)[0] == host]
            for k in drop:
                self._data["region"].pop(k, None)
            if drop:
                self._dirty = True

    # ---------- gated 投票 ----------
    def vote_get(self, url: str) -> List[str]:
        with self._lock:
            row = self._data["votes"].get(url) or []
        return [str(x) for x in row if isinstance(x, str)]

    def vote_add(self, url: str, reason: str) -> None:
        if not self.enabled or not url or not reason:
            return
        with self._lock:
            row = list(self._data["votes"].get(url) or [])
            row.append(reason)
            self._data["votes"][url] = row[-VOTE_HISTORY:]
            self._dirty = True

    def consistent_gated(self, url: str) -> Optional[str]:
        """最近 2 轮以上都是同一个 gated 原因时返回该原因。

        调用发生在"本轮还没落票"的时刻，所以 2 条历史 + 本轮瞬态 = 3 轮观测，
        门槛按 2 条历史算，避免要等满 3 轮才生效。
        """
        hist = self.vote_get(url)
        if len(hist) < 2:
            return None
        tail = hist[-2:]
        first = tail[0]
        if first in GATED_REASONS and all(x == first for x in tail):
            return first
        return None
