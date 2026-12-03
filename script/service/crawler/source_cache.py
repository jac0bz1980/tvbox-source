"""订阅源 last-good 原文缓存（JSONL）。

只缓存“成功拉到并成功解析”的订阅原文，用于订阅站临时 502/超时/被墙时兜底。
缓存按 URL 一条记录，写入采用脏记录追加 + 行数膨胀后压缩，和 probe_cache 的
JSONL 策略保持一致。
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Dict, Set

from script.utils.log_helper import log_info, log_warn


class SourceCache:
    """订阅源原文 last-good 缓存。"""

    def __init__(self, path: str | os.PathLike, ttl_hours: int = 168,
                 enabled: bool = True, max_age_hours: int = 720):
        self.path = Path(path)
        self.ttl_hours = max(1, int(ttl_hours or 168))
        self.max_age_hours = max(self.ttl_hours, int(max_age_hours or 720))
        self.enabled = bool(enabled)
        self._data: Dict[str, Dict[str, Any]] = {}
        self._dirty: Set[str] = set()
        self._removed = False
        self._line_count = 0
        if self.enabled:
            self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            with self.path.open("r", encoding="utf-8") as f:
                for line_no, line in enumerate(f, start=1):
                    self._line_count = line_no
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except Exception:  # noqa: BLE001
                        continue
                    if not isinstance(rec, dict) or not rec.get("url"):
                        continue
                    url = str(rec.get("url"))
                    self._data[url] = rec
            log_info(f"订阅源 last-good 缓存加载：{len(self._data)} 条 path={self.path}")
        except Exception as exc:  # noqa: BLE001
            log_warn(f"订阅源 last-good 缓存读取失败 path={self.path} err={exc}")

    def get(self, url: str) -> str:
        if not self.enabled:
            return ""
        rec = self._data.get(url)
        if not rec:
            return ""
        try:
            age = max(0.0, (time.time() - float(rec.get("ts") or 0.0)) / 3600.0)
        except (TypeError, ValueError):
            return ""
        if age > self.ttl_hours:
            return ""
        text = rec.get("text")
        if not isinstance(text, str):
            return ""
        log_warn(f"订阅源 last-good 命中，复用缓存 url={url} age={age:.1f}h")
        return text

    def put(self, url: str, text: str) -> None:
        if not self.enabled or not url or not text:
            return
        self._data[url] = {
            "url": url,
            "ts": time.time(),
            "text": text,
        }
        self._dirty.add(url)

    def _json_line(self, rec: Dict[str, Any]) -> str:
        return json.dumps(rec, ensure_ascii=False, separators=(",", ":"), default=str)

    def _rewrite(self) -> None:
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with tmp.open("w", encoding="utf-8") as f:
                for rec in sorted(self._data.values(), key=lambda x: str(x.get("url") or "")):
                    f.write(self._json_line(rec))
                    f.write("\n")
            os.replace(tmp, self.path)
            self._line_count = len(self._data)
        except Exception as exc:  # noqa: BLE001
            log_warn(f"订阅源 last-good 缓存写入失败 path={self.path} err={exc}")
            try:
                tmp.unlink(missing_ok=True)
            except Exception:  # noqa: BLE001
                pass

    def save(self) -> None:
        if not self.enabled:
            return
        now = time.time()
        stale = [
            url for url, rec in self._data.items()
            if (now - float(rec.get("ts") or 0.0)) / 3600.0 > self.max_age_hours
        ]
        for url in stale:
            self._data.pop(url, None)
            self._dirty.discard(url)
            self._removed = True
        if not self._dirty and not self._removed:
            return
        if (not self.path.exists() or self._removed
                or self._line_count > max(100, len(self._data) * 2)):
            self._rewrite()
        else:
            try:
                with self.path.open("a", encoding="utf-8") as f:
                    for url in sorted(self._dirty):
                        rec = self._data.get(url)
                        if rec is None:
                            continue
                        f.write(self._json_line(rec))
                        f.write("\n")
                        self._line_count += 1
            except Exception as exc:  # noqa: BLE001
                log_warn(f"订阅源 last-good 缓存追加失败 path={self.path} err={exc}")
                self._rewrite()
        self._dirty.clear()
        self._removed = False
