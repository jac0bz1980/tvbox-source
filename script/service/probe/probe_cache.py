"""探测结果缓存（csp/cms 通用，JSONL 存储）。

设计目标：
- 每次探测后把站点结果（含 probe_level / speed / 4k / is_av 等 additional）落盘；
- 下一次探测时，本次原始站点里没有的缓存站点沿用上次结果（不再发起请求）；
- 缓存条目带 last_probe 时间戳，超过 ttl_hours 的站点重新进入探测队列（定期刷新）；
- 本次探测到的站点按 key 覆盖缓存，未出现的条目保留，超过 max_age_hours 的条目清理。

存储格式：
- output/cache/probe_cache.jsonl，一行一个站点记录；
- 首次运行会自动读取旧的 probe_cache.json 并迁移，之后只写 JSONL；
- 为保证低配机器负担可控，缓存写入前会剔除 probe_report / play_candidates_all /
  jar_check 等只用于排查的明细；play_lines 只保留紧凑线路池（flag/url），
  供分层测速刷新和 4K 最后兜底复用。

缓存复用分两种：
1. 本轮原始列表里没有、但缓存结果可用的站点，按 ttl_hours 兜底；
2. 本轮仍存在、key 归一化后一致且 type/api/jar/ext 指纹未变的站点，按
   same_site_ttl_hours 复用上一轮核心结果（同站点热缓存），跳过 ScriptProbe/CMS 深测；
   指纹变化或超过 TTL 时重新探测。

已死、超时、无效的缓存条目不会通过"缺失站点兜底"重新复活。
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from script.model.site_model import CspSite, CmsSite
from script.utils.log_helper import log_info, log_warn

CACHE_VERSION = 2
# v3：js runner 修复了 drpy2 模板预取与 detail 参数解包，旧缓存里的
# home/detail=nt 已经不能代表新探测结果；同站点热缓存按版本失效，强制复测。
CACHE_PROBE_VERSION = "jsonl-v5"   # v5：nt 中性化计分（level 语义变更，旧条目需重算）
# 4K 判定算法版本：不 bump 核心 probe_version，只让旧 4K 结果失效并强制刷新 4K 层。
K4_PROBE_VERSION = "title-lastgood-v2"

# 分层结果失败后的重试间隔；避免一次网络抖动把站点锁死到完整 TTL。
LAYER_RETRY_HOURS = 6.0

# 仅用于排查/调试、复用与导出都不需要的字段：不写入热缓存，避免缓存膨胀。
# play_lines 只保留紧凑线路池（flag/url），测速分层刷新和 4K fallback 需要它。
_HEAVY_ADDITIONAL_KEYS = (
    "probe_report",
    "play_candidates_all",
    "jar_check",
)

# 只在单轮工作流内有意义、不应回写到缓存的临时标记。
_TRANSIENT_ADDITIONAL_KEYS = (
    "from_cache",
    "cache_last_probe",
    "cache_age_hours",
    "cache_refresh",
    "probe_cached",
    "cache_need_speed",
    "cache_need_4k",
    "cache_core_age",
    "cache_speed_age",
    "cache_4k_age",
)

# 明确失败、不能作为可用结果复用的状态。
_BAD_PROBE_STATUS = frozenset(
    {"timeout", "timeout_partial", "invalid", "exception", "error", "failed", "sniff_failed"}
)

# 失败负缓存分类：永久类（重测也没用）走长 TTL，瞬态类走短退避。
_PERMANENT_FAIL_STATUS = frozenset(
    {"invalid", "failed", "driver_not_js", "file_not_found", "file_download_fail"}
)
_TRANSIENT_FAIL_STATUS = frozenset(
    {"timeout", "timeout_partial", "exception", "error", "sniff_failed"}
)


def _classify_fail(site: Any, level: int) -> str:
    """返回 fail_kind：permanent / transient / 空（不算失败或不该负缓存）。"""
    add = _additional(site)
    status = str(add.get("probe_status") or "").strip().lower()
    msg = str(add.get("probe_msg") or "").lower()
    if status == "driver_not_js" or add.get("probe_driver_not_js"):
        return "permanent"
    if status in _PERMANENT_FAIL_STATUS:
        return "permanent"
    if status in _TRANSIENT_FAIL_STATUS:
        return "transient"
    if level <= 0 and ("404" in msg or "no such file" in msg):
        return "permanent"
    if level <= 0 and ("timeout" in msg or "超时" in msg):
        return "transient"
    return ""


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _age_hours(ts: float, now: float) -> float:
    return max(0.0, (now - float(ts or 0)) / 3600.0)


def _additional(site: Any) -> Dict[str, Any]:
    if isinstance(site, dict):
        add = site.get("additional")
    else:
        add = getattr(site, "additional", None)
    return add if isinstance(add, dict) else {}


def _has_speed_result(site: Any) -> bool:
    add = _additional(site)
    return any(k in add for k in ("speed_status", "speed_kbps", "video_ok"))


def _has_k4_result(site: Any) -> bool:
    add = _additional(site)
    return any(k in add for k in ("4k_status", "is_4k", "4k_lines"))


_SPEED_CONCLUSIVE = frozenset({"ok", "below_threshold", "no_media"})
_SPEED_REPLACE = frozenset({"ok", "below_threshold"})
_K4_CONCLUSIVE = frozenset({"ok", "label_only", "none", "no_media"})


def _status_of(site: Any, layer: str) -> str:
    add = _additional(site)
    key = "speed_status" if layer == "speed" else "4k_status"
    return str(add.get(key) or "").strip().lower()


def _speed_usable(site: Any) -> bool:
    add = _additional(site)
    return "speed_kbps" in add or add.get("video_ok") is True


def _k4_confirmed(site: Any) -> bool:
    add = _additional(site)
    return add.get("is_4k") is True or str(add.get("4k_status") or "").lower() == "ok"


def _layer_conclusive(site: Any, layer: str) -> bool:
    """本次结果是否足以推进该层 TTL。失败/超时/样本不足都不能推进。"""
    add = _additional(site)
    status = _status_of(site, layer)
    if layer == "speed":
        if status not in _SPEED_CONCLUSIVE:
            return False
        return status != "ok" or "speed_kbps" in add
    return status in _K4_CONCLUSIVE


def _layer_payload(site: Any, layer: str) -> Dict[str, Any]:
    """提取一层可恢复字段；用于 last-good 回填。"""
    add = _additional(site)
    if layer == "speed":
        keys = [k for k in add if k.startswith("speed_") or k == "video_ok"]
    else:
        keys = [k for k in add if k == "is_4k" or k.startswith("4k_")
                or k in ("max_width", "max_height", "max_kbps", "has_4k_label")]
    return {k: add.get(k) for k in keys}


def _restore_layer(target_add: Dict[str, Any], old_site: Any, layer: str,
                   reason: str = "") -> bool:
    """把上次成功的分层字段回填到本次站点，返回是否发生过回填。"""
    old_payload = _layer_payload(old_site, layer)
    if not old_payload:
        return False
    for key, value in old_payload.items():
        if key.startswith(f"{layer}_refresh_"):
            continue
        target_add[key] = value
    target_add[f"{layer}_refresh_failed"] = True
    target_add[f"{layer}_refresh_reason"] = reason[:120]
    target_add[f"{layer}_refresh_at"] = _now_iso()
    return True


def _strip_k4_fields(add: Dict[str, Any]) -> Dict[str, Any]:
    """旧版 4K 结果不可信：保留审计痕迹，但清掉所有参与导出/复用的字段。"""
    if not isinstance(add, dict):
        return {}
    legacy_status = add.get("4k_status")
    legacy_source = add.get("4k_source")
    if legacy_status is not None:
        add["legacy_4k_status"] = legacy_status
    if legacy_source is not None:
        add["legacy_4k_source"] = legacy_source
    for key in list(add.keys()):
        if key == "is_4k" or key.startswith("4k_") or key in (
                "max_width", "max_height", "max_kbps", "has_4k_label"):
            add.pop(key, None)
    add["4k_cache_stale"] = True
    return add


def _compact_play_lines(lines: Any, limit: int = 8) -> List[Dict[str, Any]]:
    """缓存只保留测速/4K 需要的线路字段，避免 play_lines 整体被剔除。"""
    if not isinstance(lines, list):
        return []
    out: List[Dict[str, Any]] = []
    for line in lines[:limit]:
        if not isinstance(line, dict):
            continue
        url = str(line.get("url") or "").strip()
        if not url:
            continue
        out.append({"flag": str(line.get("flag") or ""), "url": url})
    return out


def _migrate_k4_record(rec: Dict[str, Any]) -> bool:
    """旧 4K 算法结果失效，只清理 4K 层，不动核心探测缓存。"""
    if str(rec.get("k4_version") or "") == K4_PROBE_VERSION:
        return False
    site = rec.get("site") or {}
    add = site.get("additional") if isinstance(site, dict) else {}
    if isinstance(add, dict):
        _strip_k4_fields(add)
    rec["site"] = site
    rec["last_4k_ts"] = 0.0
    rec["last_4k_attempt_ts"] = 0.0
    rec["k4_version"] = K4_PROBE_VERSION
    return True


def _layer_ts(entry: Dict[str, Any], key: str, fallback: float) -> float:
    value = entry.get(key)
    try:
        return float(value)
    except (TypeError, ValueError):
        return fallback


def _normalize_key(key: Any) -> str:
    """缓存键统一：去空白 + casefold，避免大小写重复条目。"""
    return str(key or "").strip().casefold()


def _site_to_dict(site: Any) -> Dict[str, Any]:
    """转换为可落盘的紧凑字典，剔除调试大字段。"""
    try:
        data = dataclasses.asdict(site)
    except Exception:  # noqa: BLE001
        return {}
    additional = data.get("additional")
    if isinstance(additional, dict):
        for key in _HEAVY_ADDITIONAL_KEYS + _TRANSIENT_ADDITIONAL_KEYS:
            additional.pop(key, None)
        lines = _compact_play_lines(additional.get("play_lines"))
        if lines:
            additional["play_lines"] = lines
        else:
            additional.pop("play_lines", None)
    return data


def _site_fingerprint(kind: str, site_data: Dict[str, Any]) -> str:
    """站点配置指纹：key/type/api/jar/ext 等变化时不再视为同一结果。"""
    body = dict(site_data or {})
    body.pop("additional", None)
    body["kind"] = kind
    body["key"] = _normalize_key(body.get("key"))
    try:
        raw = json.dumps(body, ensure_ascii=False, sort_keys=True, default=str)
    except Exception:  # noqa: BLE001
        raw = repr(body)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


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
    """csp/cms 探测结果缓存（JSONL）。"""

    def __init__(self, path: str | os.PathLike, ttl_hours: int = 24,
                 max_age_hours: int = 168, enabled: bool = True,
                 same_site_ttl_hours: int = 0,
                 speed_ttl_hours: int = 0, k4_ttl_hours: int = 0,
                 video_only_cms: bool = True,
                 negative_permanent_hours: int = 168,
                 negative_backoff_hours: int = 3):
        self.path = Path(path)
        self.ttl_hours = max(1, int(ttl_hours or 24))
        self.max_age_hours = max(self.ttl_hours, int(max_age_hours or 168))
        self.same_site_ttl_hours = max(0, int(same_site_ttl_hours or 0))
        self.speed_ttl_hours = max(0, int(speed_ttl_hours or 0))
        self.k4_ttl_hours = max(0, int(k4_ttl_hours or 0))
        # 失败负缓存：永久类失败（404/非要等）压 7 天再测，瞬态失败（超时/5xx）退避几小时。
        # 目的：必死站点不再每轮重跑，同时避免一次网络抖动把站点锁死。
        self.negative_permanent_hours = max(0, int(negative_permanent_hours or 0))
        self.negative_backoff_hours = max(0, int(negative_backoff_hours or 0))
        self.video_only_cms = bool(video_only_cms)
        self.enabled = bool(enabled)
        self._data: Dict[str, Dict[str, Any]] = {}
        self._refresh_ids: set[str] = set()
        self._attempt_ids: set[str] = set()
        self._dirty: set[str] = set()
        self._removed = False
        self._line_count = 0
        self._loaded = False
        self.stats = {"reused_csp": 0, "reused_cms": 0, "expired_csp": 0, "expired_cms": 0,
                      "updated": 0, "removed": 0}
        if self.enabled:
            self._load()

    # ---------------- 读写 ----------------
    def _legacy_path(self) -> Path:
        """旧 JSON 路径：probe_cache.json。"""
        return self.path.with_suffix(".json")

    def _load(self) -> None:
        self._loaded = True
        if not self.path.exists():
            legacy = self._legacy_path()
            if legacy.exists():
                self._load_legacy(legacy)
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
                    except Exception as exc:  # noqa: BLE001
                        log_warn(f"缓存行解析失败，已跳过 line={line_no} err={exc}")
                        continue
                    if not isinstance(rec, dict) or rec.get("_meta"):
                        continue
                    kind = str(rec.get("kind") or "")
                    if kind not in ("csp", "cms"):
                        continue
                    key = str(rec.get("key") or "")
                    if not key:
                        continue
                    key_norm = _normalize_key(rec.get("key_norm") or key)
                    cache_id = f"{kind}:{key_norm}"
                    rec["id"] = cache_id
                    rec["key_norm"] = key_norm
                    rec.setdefault("v", CACHE_VERSION)
                    rec.setdefault("probe_version", CACHE_PROBE_VERSION)
                    rec.setdefault("site_hash", _site_fingerprint(kind, rec.get("site") or {}))
                    site = rec.get("site") or {}
                    core_ts = float(rec.get("last_probe_ts") or 0.0)
                    rec["last_speed_ts"] = _layer_ts(
                        rec, "last_speed_ts",
                        core_ts if _has_speed_result(site) else 0.0,
                    )
                    rec["last_4k_ts"] = _layer_ts(
                        rec, "last_4k_ts",
                        core_ts if _has_k4_result(site) else 0.0,
                    )
                    rec["last_speed_attempt_ts"] = _layer_ts(
                        rec, "last_speed_attempt_ts", rec["last_speed_ts"])
                    rec["last_4k_attempt_ts"] = _layer_ts(
                        rec, "last_4k_attempt_ts", rec["last_4k_ts"])
                    if _migrate_k4_record(rec):
                        self._removed = True
                    self._data[cache_id] = rec
        except Exception as exc:  # noqa: BLE001
            log_warn(f"探测缓存读取失败，忽略旧缓存 path={self.path} err={exc}")
            return
        log_info(f"探测缓存加载：{len(self._data)} 条 path={self.path}")

    def _load_legacy(self, legacy: Path) -> None:
        """兼容旧版单 JSON：读取后转换为内存记录，下一次 save 写成 JSONL。"""
        try:
            raw = json.loads(legacy.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            log_warn(f"旧版探测缓存读取失败，忽略 path={legacy} err={exc}")
            return
        entries = raw.get("sites") or {}
        if not isinstance(entries, dict):
            return
        now = time.time()
        for old_id, entry in entries.items():
            if not isinstance(entry, dict):
                continue
            kind = str(entry.get("kind") or "")
            if kind not in ("csp", "cms"):
                continue
            key = str(entry.get("key") or "")
            if not key:
                continue
            key_norm = _normalize_key(key)
            cache_id = f"{kind}:{key_norm}"
            site = entry.get("site") or {}
            core_ts = float(entry.get("last_probe_ts") or 0.0)
            self._data[cache_id] = {
                "v": CACHE_VERSION,
                "id": cache_id,
                "kind": kind,
                "key": key,
                "key_norm": key_norm,
                "first_seen": entry.get("first_seen") or _now_iso(),
                "last_probe": entry.get("last_probe") or "",
                "last_probe_ts": core_ts,
                "last_speed_ts": core_ts if _has_speed_result(site) else 0.0,
                "last_4k_ts": core_ts if _has_k4_result(site) else 0.0,
                "last_speed_attempt_ts": core_ts if _has_speed_result(site) else 0.0,
                "last_4k_attempt_ts": core_ts if _has_k4_result(site) else 0.0,
                "probe_count": int(entry.get("probe_count") or 0),
                "probe_version": CACHE_PROBE_VERSION,
                "site_hash": _site_fingerprint(kind, site),
                "site": site,
            }
            if _migrate_k4_record(self._data[cache_id]):
                self._removed = True
        log_info(f"旧版探测缓存迁移：{len(self._data)} 条 {legacy} -> {self.path}")

    @staticmethod
    def _json_line(rec: Dict[str, Any]) -> str:
        rec = dict(rec)
        rec["v"] = CACHE_VERSION
        rec["probe_version"] = CACHE_PROBE_VERSION
        rec.setdefault("k4_version", K4_PROBE_VERSION)
        rec["site"] = _site_to_dict_from_dict(rec.get("site") or {})
        return json.dumps(rec, ensure_ascii=False, separators=(",", ":"), default=str)

    def _rewrite(self) -> None:
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        try:
            with tmp.open("w", encoding="utf-8") as f:
                for rec in sorted(self._data.values(), key=lambda x: str(x.get("id") or "")):
                    f.write(self._json_line(rec))
                    f.write("\n")
            os.replace(tmp, self.path)
            self._line_count = len(self._data)
        except Exception as exc:  # noqa: BLE001
            log_warn(f"探测缓存写入失败 path={self.path} err={exc}")
            try:
                tmp.unlink(missing_ok=True)
            except Exception:  # noqa: BLE001
                pass

    def _save(self) -> None:
        if not self.enabled:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        now = time.time()
        stale = [k for k, v in self._data.items()
                 if _age_hours(v.get("last_probe_ts"), now) > self.max_age_hours]
        for k in stale:
            self._data.pop(k, None)
            self._dirty.discard(k)
            self._removed = True
        self.stats["removed"] += len(stale)

        if not self._dirty and not self._removed and self.path.exists():
            return
        # 增量追加脏记录；行数明显超过有效条目或发生删除时做一次压缩重写。
        if (not self.path.exists() or self._removed
                or self._line_count > max(1000, len(self._data) * 2)):
            self._rewrite()
        else:
            try:
                with self.path.open("a", encoding="utf-8") as f:
                    for cache_id in sorted(self._dirty):
                        rec = self._data.get(cache_id)
                        if rec is None:
                            continue
                        f.write(self._json_line(rec))
                        f.write("\n")
                        self._line_count += 1
            except Exception as exc:  # noqa: BLE001
                log_warn(f"探测缓存追加失败 path={self.path} err={exc}")
                self._rewrite()
        self._dirty.clear()
        self._removed = False

    # ---------------- 探测前：拆分本轮 / 缓存 / 过期 ----------------
    @staticmethod
    def _keys(items: Iterable[Any]) -> set[str]:
        return {_normalize_key(getattr(it, "key", "") or "") for it in items
                if getattr(it, "key", "")}

    @staticmethod
    def _entry_is_reusable(entry: Dict[str, Any]) -> bool:
        # 探测算法版本变化（例如 js runner 修复）时，旧缓存不能再作为“缺失站点兜底”复用，
        # 否则列表里没出现的旧 drpy2 站点仍会带着错误的 detail=nt 复活。
        if str(entry.get("probe_version") or "") != CACHE_PROBE_VERSION:
            return False
        site = entry.get("site") or {}
        add = site.get("additional") if isinstance(site, dict) else {}
        if not isinstance(add, dict):
            return False
        status = str(add.get("probe_status") or "").strip().lower()
        if status in _BAD_PROBE_STATUS:
            return False
        level = add.get("probe_level")
        try:
            level_int = int(level)
        except (TypeError, ValueError):
            return False
        return level_int > 0

    def _reuse(self, entry: Dict[str, Any], kind: str, age: float) -> Optional[Any]:
        site = _site_from_dict(kind, entry.get("site") or {})
        if site is None:
            return None
        site.additional["from_cache"] = True
        site.additional["cache_last_probe"] = entry.get("last_probe") or ""
        site.additional["cache_age_hours"] = round(age, 2)
        site.additional["probe_cached"] = True
        return site

    def _mark_layer_refresh(self, entry: Dict[str, Any], site: Any, kind: str,
                            now: float) -> None:
        """给热缓存站点打上“只刷新某一层”的标记，工作流据此跳过已新鲜的层。"""
        add = site.additional
        age = _age_hours(entry.get("last_probe_ts"), now)
        if self.speed_ttl_hours > 0 and not (self.video_only_cms and kind != "cms"):
            speed_age = _age_hours(entry.get("last_speed_ts"), now)
            # csp 默认不参与测速（video_only_cms=true）；只有 CMS 或本来有测速/播放素材的
            # 站点才值得为它补一次 speed 层，避免把 1500+ 个 csp 空转进 VideoProbe。
            old_site = entry.get("site") or {}
            if (kind == "cms" or _has_speed_result(old_site)
                    or _additional(site).get("play_url")
                    or _additional(site).get("sniff_url")):
                attempt_age = _age_hours(entry.get("last_speed_attempt_ts"), now)
                if speed_age > self.speed_ttl_hours and attempt_age >= LAYER_RETRY_HOURS:
                    add["cache_need_speed"] = True
                    add["cache_speed_age"] = round(speed_age, 2)
        level = 0
        try:
            level = int(add.get("probe_level") or 0)
        except (TypeError, ValueError):
            level = 0
        if self.k4_ttl_hours > 0 and level >= 700:
            k4_age = _age_hours(entry.get("last_4k_ts"), now)
            attempt_age = _age_hours(entry.get("last_4k_attempt_ts"), now)
            if k4_age > self.k4_ttl_hours and attempt_age >= LAYER_RETRY_HOURS:
                add["cache_need_4k"] = True
                add["cache_4k_age"] = round(k4_age, 2)
        add["cache_core_age"] = round(age, 2)

    def _reuse_current(self, item: Any, kind: str, now: float) -> Optional[Any]:
        """同站点热缓存：key + 指纹 + 版本都一致时，直接复用旧结果。

        失败负缓存：指纹一致但结果不可用时，只要还没到 fail_until，也直接复用
        （保留上次失败结论，不再发请求）；到点后自动重新入队重测。
        """
        if self.same_site_ttl_hours <= 0 and self.negative_permanent_hours <= 0:
            return None
        key = _normalize_key(getattr(item, "key", "") or "")
        if not key:
            return None
        entry = self._data.get(f"{kind}:{key}")
        if not entry:
            return None
        if str(entry.get("probe_version") or "") != CACHE_PROBE_VERSION:
            return None
        site_hash = _site_fingerprint(kind, _site_to_dict(item))
        if str(entry.get("site_hash") or "") != site_hash:
            return None
        if self._entry_is_reusable(entry):
            if self.same_site_ttl_hours <= 0:
                return None
            age = _age_hours(entry.get("last_probe_ts"), now)
            if age > self.same_site_ttl_hours:
                return None
            reused = self._reuse(entry, kind, age)
            if reused is not None:
                self._mark_layer_refresh(entry, reused, kind, now)
            return reused
        # ---- 失败负缓存：到点前不再重测 ----
        try:
            fail_until = float(entry.get("fail_until_ts") or 0.0)
        except (TypeError, ValueError):
            fail_until = 0.0
        if fail_until <= now:
            return None
        site = _site_from_dict(kind, entry.get("site") or {})
        if site is None:
            return None
        site.additional["from_cache"] = True
        site.additional["probe_cached"] = True
        site.additional["cache_negative"] = True
        site.additional["cache_negative_until"] = datetime.fromtimestamp(
            fail_until, tz=timezone.utc).astimezone().isoformat(timespec="seconds")
        site.additional["cache_last_probe"] = entry.get("last_probe") or ""
        site.additional["cache_age_hours"] = round(
            _age_hours(entry.get("last_probe_ts"), now), 2)
        self.stats[f"negative_{kind}"] = self.stats.get(f"negative_{kind}", 0) + 1
        return site

    def split(self, csp_list: List[Any], cms_list: List[Any]
              ) -> Tuple[List[Any], List[Any], List[Any], List[Any]]:
        """返回 (csp_to_probe, cms_to_probe, csp_reuse, cms_reuse)。

        复用顺序：
        1. 本轮已有同 key 且指纹/版本/年龄都命中 → 同站点热缓存，跳过核心探测；
        2. 缓存中有、本轮没有的站点 → 缺失站点兜底复用；
        3. 失败/超时/0 分条目、指纹变化、版本变化 → 重新探测。

        注意：同站点热缓存只跳过核心探测；被复用的站点仍会进入导出，但不会重新
        跑视频测速/4K，因此旧 speed/4k 字段会随缓存一起保留。
        """
        if not self.enabled or not self._data:
            return csp_list, cms_list, [], []
        now = time.time()
        cur_csp = self._keys(csp_list)
        cur_cms = self._keys(cms_list)
        probe_csp: List[Any] = []
        probe_cms: List[Any] = []
        reuse_csp: List[Any] = []
        reuse_cms: List[Any] = []

        # 1) 本轮已有站点：能做热缓存就复用，否则重新探测。
        for item in csp_list:
            reused = self._reuse_current(item, "csp", now)
            if reused is None:
                probe_csp.append(item)
            else:
                reuse_csp.append(reused)
                self.stats["reused_csp"] += 1
        for item in cms_list:
            reused = self._reuse_current(item, "cms", now)
            if reused is None:
                probe_cms.append(item)
            else:
                reuse_cms.append(reused)
                self.stats["reused_cms"] += 1

        # 2) 本轮没有、缓存里有的站点：按 ttl 做缺失兜底。
        for cache_id, entry in self._data.items():
            kind = str(entry.get("kind") or "")
            if kind not in ("csp", "cms"):
                continue
            key = _normalize_key(entry.get("key_norm") or entry.get("key"))
            current = cur_csp if kind == "csp" else cur_cms
            if not key or key in current:
                continue
            if not self._entry_is_reusable(entry):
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
                self._mark_layer_refresh(entry, site, kind, now)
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

    def _commit_layer(self, old_site: Any, site: Any, layer: str,
                      same_hash: bool) -> bool:
        """合并本次分层结果；返回是否应推进该层 TTL。

        旧结果已成功时，本次失败/样本不足只记 refresh 状态，不覆盖 last-good。
        """
        new_status = _status_of(site, layer)
        old_confirmed = _speed_usable(old_site) if layer == "speed" else _k4_confirmed(old_site)
        if same_hash and old_confirmed:
            replace_statuses = _SPEED_REPLACE if layer == "speed" else frozenset({"ok"})
            if new_status not in replace_statuses:
                _restore_layer(site.additional, old_site, layer,
                               reason=new_status or "no_result")
                return False
        return _layer_conclusive(site, layer)

    # ---------------- 探测后：本轮结果覆盖缓存 ----------------
    def absorb(self, csp_list: List[Any], cms_list: List[Any]) -> None:
        if not self.enabled:
            return
        now = time.time()
        now_str = _now_iso()
        for kind, items in (("csp", csp_list), ("cms", cms_list)):
            for site in items:
                key = str(getattr(site, "key", "") or "")
                key_norm = _normalize_key(key)
                if not key_norm:
                    continue
                if not isinstance(getattr(site, "additional", None), dict):
                    site.additional = {}
                site.additional.pop("from_cache", None)
                site.additional.pop("cache_age_hours", None)
                site.additional.pop("cache_refresh", None)
                site.additional["probe_cached"] = False
                cache_id = f"{kind}:{key_norm}"
                old = self._data.get(cache_id) or {}
                old_site = old.get("site") or {}
                site_hash = _site_fingerprint(kind, _site_to_dict(site))
                same_hash = str(old.get("site_hash") or "") == site_hash
                speed_commit = self._commit_layer(old_site, site, "speed", same_hash)
                k4_commit = self._commit_layer(old_site, site, "4k", same_hash)
                site_dict = _site_to_dict(site)
                add = site_dict.get("additional", {})
                level = add.get("probe_level")
                try:
                    level_int = int(level)
                except (TypeError, ValueError):
                    level_int = 0
                rec = {
                    "v": CACHE_VERSION,
                    "id": cache_id,
                    "kind": kind,
                    "key": key,
                    "key_norm": key_norm,
                    "first_seen": old.get("first_seen") or now_str,
                    "last_probe": now_str,
                    "last_probe_ts": now,
                    "last_speed_ts": now if speed_commit else old.get("last_speed_ts", 0.0),
                    "last_speed_attempt_ts": now if _has_speed_result(site_dict)
                    else old.get("last_speed_attempt_ts", 0.0),
                    "last_4k_ts": now if k4_commit else old.get("last_4k_ts", 0.0),
                    "last_4k_attempt_ts": now if _has_k4_result(site_dict)
                    else old.get("last_4k_attempt_ts", 0.0),
                    "k4_version": K4_PROBE_VERSION,
                    "probe_count": int(old.get("probe_count") or 0) + 1,
                    "probe_version": CACHE_PROBE_VERSION,
                    "site_hash": site_hash,
                    "site": site_dict,
                }
                # 4K 因名额/阶段预算被顺延：不算“测过”，把 4K 层时间戳清零，
                # 让下一轮 split() 立刻重新纳入；已确认 4K 的站点保留 last-good，不受影响。
                if add.get("k4_deferred") and not _k4_confirmed(site_dict):
                    rec["last_4k_ts"] = 0.0
                    rec["last_4k_attempt_ts"] = 0.0
                if level_int >= 700:
                    rec["last_ok"] = now_str
                    rec.pop("fail_kind", None)
                    rec.pop("fail_until_ts", None)
                else:
                    rec["last_fail"] = now_str
                    fail_kind = _classify_fail(site, level_int)
                    # 永久失败压 7 天、瞬态失败退避几小时；到点后 split() 会重新入队
                    hours = (self.negative_permanent_hours if fail_kind == "permanent"
                             else self.negative_backoff_hours)
                    if fail_kind and hours > 0:
                        rec["fail_kind"] = fail_kind
                        rec["fail_until_ts"] = now + hours * 3600.0
                    else:
                        rec.pop("fail_kind", None)
                        rec.pop("fail_until_ts", None)
                self._data[cache_id] = rec
                self._dirty.add(cache_id)
                self.stats["updated"] += 1
        # 过期后重新探测、但本轮已死的站点：删除缓存，避免以后每次都被重新入队
        seen_ids = {f"csp:{_normalize_key(getattr(s, 'key', '') or '')}" for s in csp_list}
        seen_ids |= {f"cms:{_normalize_key(getattr(s, 'key', '') or '')}" for s in cms_list}
        for cache_id in list((self._refresh_ids | self._attempt_ids) - seen_ids):
            if self._data.pop(cache_id, None) is not None:
                self._dirty.discard(cache_id)
                self._removed = True
                self.stats["removed"] += 1
        self._refresh_ids.clear()
        self._attempt_ids.clear()

    def absorb_layers(self, sites: List[Any], layer: str) -> None:
        """只更新测速/4K 层时间戳，不改变核心深测的 last_probe/probe_count。"""
        if not self.enabled or layer not in ("speed", "4k"):
            return
        now = time.time()
        for site in sites:
            key = _normalize_key(getattr(site, "key", "") or "")
            kind = "cms" if isinstance(site, CmsSite) else "csp"
            if not key:
                continue
            cache_id = f"{kind}:{key}"
            entry = self._data.get(cache_id)
            if not entry:
                continue
            if not isinstance(getattr(site, "additional", None), dict):
                site.additional = {}
            old_site = entry.get("site") or {}
            commit = self._commit_layer(old_site, site, layer, same_hash=True)
            site_dict = _site_to_dict(site)
            entry["site"] = site_dict
            if layer == "speed":
                if commit:
                    entry["last_speed_ts"] = now
                entry["last_speed_attempt_ts"] = now
            else:
                if commit:
                    entry["last_4k_ts"] = now
                entry["last_4k_attempt_ts"] = now
                entry["k4_version"] = K4_PROBE_VERSION
            self._dirty.add(cache_id)

    def save(self) -> None:
        if self.enabled:
            self._save()

    def summary(self) -> str:
        reused = self.stats["reused_csp"] + self.stats["reused_cms"]
        tried = reused + self.stats["updated"]
        hit_rate = (reused / tried * 100.0) if tried else 0.0
        neg = self.stats.get("negative_csp", 0) + self.stats.get("negative_cms", 0)
        return (f"缓存：沿用 csp={self.stats['reused_csp']} cms={self.stats['reused_cms']}，"
                f"负缓存跳过={neg}，"
                f"过期重测 csp={self.stats['expired_csp']} cms={self.stats['expired_cms']}，"
                f"更新={self.stats['updated']}，清理={self.stats['removed']}，"
                f"命中率={hit_rate:.1f}%，总条目={len(self._data)}")


def _site_to_dict_from_dict(data: Dict[str, Any]) -> Dict[str, Any]:
    """对已经从缓存读出的 site 字典再次做瘦身，保证旧缓存迁移后也不带大字段。"""
    if not isinstance(data, dict):
        return {}
    data = dict(data)
    additional = data.get("additional")
    if isinstance(additional, dict):
        for key in _HEAVY_ADDITIONAL_KEYS + _TRANSIENT_ADDITIONAL_KEYS:
            additional.pop(key, None)
        lines = _compact_play_lines(additional.get("play_lines"))
        if lines:
            additional["play_lines"] = lines
        else:
            additional.pop("play_lines", None)
    return data
