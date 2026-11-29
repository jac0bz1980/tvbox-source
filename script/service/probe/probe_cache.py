"""探测结果缓存（csp/cms 通用）。

设计目标：
- 每次探测后把站点结果（含 probe_level / speed / 4k / is_av 等 additional）落盘；
- 下一次探测时，本次原始站点里没有的缓存站点直接沿用上次结果（不再发起请求）；
- 缓存条目带 last_probe 时间戳，超过 ttl_hours 的站点重新进入探测队列（定期刷新）；
- 本次探测到的站点按 key 覆盖缓存，未出现的条目保留，超过 max_age_hours 的条目清理。

缓存只记录"深测通过/保留"的站点（csp 经 UrlProbe、cms 经 CmsProbe），
因此被缓存的就是上次能进导出层的站点；已死站点不会被复活。
"""
from __future__ import annotations

import dataclasses
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from script.model.site_model import CspSite, CmsSite
from script.utils.log_helper import log_info, log_warn

CACHE_VERSION = 1


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _age_hours(ts: float, now: float) -> float:
    return max(0.0, (now - float(ts or 0)) / 3600.0)


def _site_to_dict(site: Any) -> Dict[str, Any]:
    try:
        return dataclasses.asdict(site)
    except Exception:  # noqa: BLE001
        return {}


def _site_from_dict(kind: str, data: Dict[str, Any]) -> Optional[Any]:
    cls = CspSite if kind == "csp" else CmsSite
    valid = {f.name for f in dataclasses.fields(cls)}
    try:
        obj = cls(**{k: v for k, v in data.items() if k in valid})
    except Exception as exc:  # noqa: BLE001
        log_warn(f"缓存站点反序列化失败 kind={kind} key={data.get('key')} err={exc}")
        return None
    if not isinstance(getattr(obj, "additional", None), dict):
        obj.additional = {}
    return obj


class ProbeCache:
    """csp/cms 探测结果缓存。"""

    def __init__(self, path: str | os.PathLike, ttl_hours: int = 24,
                 max_age_hours: int = 168, enabled: bool = True):
        self.path = Path(path)
        self.ttl_hours = max(1, int(ttl_hours or 24))
        self.max_age_hours = max(self.ttl_hours, int(max_age_hours or 168))
        self.enabled = bool(enabled)
        self._data: Dict[str, Dict[str, Any]] = {}
        self._refresh_ids: set[str] = set()
        self._attempt_ids: set[str] = set()
        self._loaded = False
        self.stats = {"reused_csp": 0, "reused_cms": 0, "expired_csp": 0, "expired_cms": 0,
                      "updated": 0, "removed": 0}
        if self.enabled:
            self._load()

    # ---------------- 读写 ----------------
    def _load(self) -> None:
        self._loaded = True
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            log_warn(f"探测缓存读取失败，忽略旧缓存 path={self.path} err={exc}")
            return
        if int(raw.get("version") or 0) != CACHE_VERSION:
            log_warn(f"探测缓存版本不匹配，重建 path={self.path} version={raw.get('version')}")
            return
        entries = raw.get("sites") or {}
        if isinstance(entries, dict):
            self._data = {k: v for k, v in entries.items() if isinstance(v, dict)}
        log_info(f"探测缓存加载：{len(self._data)} 条 path={self.path}")

    def _save(self) -> None:
        if not self.enabled:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        now = time.time()
        # 清理超过 max_age 的条目（以 last_probe_ts 计）
        stale = [k for k, v in self._data.items()
                 if _age_hours(v.get("last_probe_ts"), now) > self.max_age_hours]
        for k in stale:
            self._data.pop(k, None)
        self.stats["removed"] += len(stale)
        payload = {
            "version": CACHE_VERSION,
            "updated_at": _now_iso(),
            "ttl_hours": self.ttl_hours,
            "max_age_hours": self.max_age_hours,
            "count": len(self._data),
            "sites": self._data,
        }
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        try:
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str),
                           encoding="utf-8")
            os.replace(tmp, self.path)
        except Exception as exc:  # noqa: BLE001
            log_warn(f"探测缓存写入失败 path={self.path} err={exc}")
            try:
                tmp.unlink(missing_ok=True)
            except Exception:  # noqa: BLE001
                pass

    # ---------------- 探测前：拆分本轮 / 缓存 / 过期 ----------------
    @staticmethod
    def _keys(items: Iterable[Any]) -> set[str]:
        return {str(getattr(it, "key", "") or "") for it in items if getattr(it, "key", "")}

    def _reuse(self, entry: Dict[str, Any], kind: str, age: float) -> Optional[Any]:
        site = _site_from_dict(kind, entry.get("site") or {})
        if site is None:
            return None
        site.additional["from_cache"] = True
        site.additional["cache_last_probe"] = entry.get("last_probe") or ""
        site.additional["cache_age_hours"] = round(age, 2)
        site.additional["probe_cached"] = True
        return site

    def split(self, csp_list: List[Any], cms_list: List[Any]
              ) -> Tuple[List[Any], List[Any], List[Any], List[Any]]:
        """返回 (csp_to_probe, cms_to_probe, csp_reuse, cms_reuse)。

        - 本轮已有同 key 站点：以本轮为准（探测后覆盖缓存）；
        - 缓存中缺的站点：未过期 → reuse（沿用旧结果）；已过期 → 插入 to_probe 重新探测；
        - 已过期条目重新探测后若仍存活，absorb 会刷新时间戳。
        """
        if not self.enabled or not self._data:
            return csp_list, cms_list, [], []
        now = time.time()
        cur_csp = self._keys(csp_list)
        cur_cms = self._keys(cms_list)
        probe_csp, probe_cms = list(csp_list), list(cms_list)
        reuse_csp: List[Any] = []
        reuse_cms: List[Any] = []

        for cache_id, entry in self._data.items():
            kind = str(entry.get("kind") or "")
            if kind not in ("csp", "cms"):
                continue
            key = str(entry.get("key") or "")
            current = cur_csp if kind == "csp" else cur_cms
            if not key or key in current:
                continue
            age = _age_hours(entry.get("last_probe_ts"), now)
            site = self._reuse(entry, kind, age)
            if site is None:
                continue
            if age > self.ttl_hours:
                site.additional["cache_refresh"] = True
                site.additional["from_cache"] = False
                site.additional["probe_cached"] = False
                (probe_csp if kind == "csp" else probe_cms).append(site)
                self._refresh_ids.add(cache_id)
                self.stats[f"expired_{kind}"] += 1
            else:
                (reuse_csp if kind == "csp" else reuse_cms).append(site)
                self.stats[f"reused_{kind}"] += 1

        return probe_csp, probe_cms, reuse_csp, reuse_cms

    # ---------------- 探测前：记录本轮实际探测过的 key ----------------
    def begin(self, csp_list: List[Any], cms_list: List[Any]) -> None:
        """记录本轮将要探测的站点；absorb 时这些 key 未存活就从缓存删除，避免死站被复用复活。"""
        if not self.enabled:
            return
        self._attempt_ids = {f"csp:{k}" for k in self._keys(csp_list)}
        self._attempt_ids |= {f"cms:{k}" for k in self._keys(cms_list)}

    # ---------------- 探测后：本轮结果覆盖缓存 ----------------
    def absorb(self, csp_list: List[Any], cms_list: List[Any]) -> None:
        if not self.enabled:
            return
        now = time.time()
        now_str = _now_iso()
        for kind, items in (("csp", csp_list), ("cms", cms_list)):
            for site in items:
                key = str(getattr(site, "key", "") or "")
                if not key:
                    continue
                site.additional.pop("from_cache", None)
                site.additional.pop("cache_age_hours", None)
                site.additional.pop("cache_refresh", None)
                site.additional["probe_cached"] = False
                cache_id = f"{kind}:{key}"
                old = self._data.get(cache_id) or {}
                self._data[cache_id] = {
                    "kind": kind,
                    "key": key,
                    "first_seen": old.get("first_seen") or now_str,
                    "last_probe": now_str,
                    "last_probe_ts": now,
                    "probe_count": int(old.get("probe_count") or 0) + 1,
                    "site": _site_to_dict(site),
                }
                self.stats["updated"] += 1
        # 过期后重新探测、但本轮已死的站点：删除缓存，避免以后每次都被重新入队
        seen_ids = {f"csp:{str(getattr(s, 'key', '') or '')}" for s in csp_list}
        seen_ids |= {f"cms:{str(getattr(s, 'key', '') or '')}" for s in cms_list}
        for cache_id in list((self._refresh_ids | self._attempt_ids) - seen_ids):
            if self._data.pop(cache_id, None) is not None:
                self.stats["removed"] += 1
        self._refresh_ids.clear()
        self._attempt_ids.clear()

    def save(self) -> None:
        if self.enabled:
            self._save()

    def summary(self) -> str:
        return (f"缓存：沿用 csp={self.stats['reused_csp']} cms={self.stats['reused_cms']}，"
                f"过期重测 csp={self.stats['expired_csp']} cms={self.stats['expired_cms']}，"
                f"更新={self.stats['updated']}，清理={self.stats['removed']}，"
                f"总条目={len(self._data)}")
