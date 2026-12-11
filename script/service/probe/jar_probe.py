"""
script/service/probe/jar_probe.py

JarProbe —— csp_ jar 源的结构级检测探针（架构与 script_probe 一致）。

职责边界：
- 判定：script.vendor.spider_doctor.core.jar_static.static_check_jar
        （zip 内 .dex → dex 魔数 → dex 字符串表里的 Lcom/github/catvod/spider/<类名>;）
- 文件：网络 jar 先下到 output/spider/jar/cache，静态通过后**复制**到 output/spider/jar
- ext：通过的站点，ext 里指向 .json 的网络地址下载到 output/spider/jar/ext
- 工程：线程池并发（纯 IO，无子进程；单源下载超时由 requests 控制）
- 性能（本轮优化）：
    * cache 目录不再每轮清空，改为按 TTL（7 天）过期清理；命中 TTL 内的缓存**不发请求**
    * 同一 jar URL 在本轮 single-flight：只用一把 URL 锁下载一次，多个站点共享
    * sha256 按路径缓存，同一物理文件只算一次
    * (sha256, 类名) → 结论持久化缓存，且加锁避免同 key 并发重复解 dex
    * 只拷不搬：cache 保留给下一轮，正式目录用 copy
    * 下载失败的 URL 本轮负缓存（同一 URL 的其它站点不再重复等超时）
- 业务：默认只打标不剔除（strict=True 才按 jar_check.ok 剔除）
      "无法判定"（类名解析不出/未启用/下载失败）一律 **不写 probe_level**（放行但不给分），
      不再伪造 700 —— 否则导出按阈值过滤时等于把没测的站点当成满分。

站点附加信息（additional）：
    probe_kind       jar
    probe_level      700（静态通过）/ 0（静态不通过）/ 缺失（无法判定）
    probe_status     ok / invalid / download_fail / skip
    probe_steps      {home: ok/nt, category/detail/play/search: nt}（jar 需 Android 运行时，只做静态）
    jar_check        {ok, class, jar_url, size, sha256, detail, static, cache_path, final_path}
    jar_ext          [{"url","path","ok","msg"}]  通过的站点下载的 ext 附属文件
    jar_status       ok / fail / skip / download_fail
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Optional, Tuple

from script.model.site_model import CspSite
from script.service.probe import asset_index, asset_store, score
from script.service.probe.base_probe import BaseProbe
from script.utils.log_helper import log_info, log_warn
from script.vendor.spider_doctor.core.jar_static import static_check_jar

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "../../../"))
JAR_ROOT = os.path.join(BASE_DIR, "output/spider/jar")
JAR_CACHE_ROOT = os.path.join(JAR_ROOT, "cache")
JAR_FINAL_ROOT = JAR_ROOT
JAR_EXT_ROOT = os.path.join(JAR_ROOT, "ext")
# 结论缓存：(sha256, 类名) → jar_check 结果，避免同一物理 jar 被十几个站点重复解 dex
JAR_RESULT_CACHE_FILE = os.path.join(JAR_ROOT, "probe_cache.json")

# jar cache 跨轮复用天数：jar 内容变化极少，7 天内同 URL 不再下载
JAR_CACHE_TTL_DAYS = 7


def _sha1_short(text: str, n: int = 12) -> str:
    return hashlib.sha1(text.encode("utf-8", "ignore")).hexdigest()[:n]


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


class JarProbe(BaseProbe):
    """jar 源：下载 → 结构校验 → 通过后落盘 + ext 附属文件。"""

    def __init__(self, timeout: int = 30, workers: int = 4, enable_jar: bool = True,
                 strict: bool = False, ext_suffixes: Tuple[str, ...] = (".json",)):
        self.timeout = max(int(timeout), 10)     # 3s 级超时对 CDN 明显不够，最矮 10s
        self.workers = max(1, workers)
        self.enable_jar = enable_jar
        self.strict = strict
        self.ext_suffixes = ext_suffixes
        self._cache_lock = threading.Lock()
        self._result_cache: Dict[str, dict] = {}
        # 下载 single-flight / 结论锁 / sha 备忘
        self._url_locks: Dict[str, threading.Lock] = {}
        self._url_paths: Dict[str, str] = {}
        self._url_failed: Dict[str, Tuple[str, str]] = {}
        self._sha_by_path: Dict[str, str] = {}
        self._check_locks: Dict[str, threading.Lock] = {}
        self._load_result_cache()

    # ---------------- 结论缓存 ----------------
    def _load_result_cache(self) -> None:
        try:
            if os.path.isfile(JAR_RESULT_CACHE_FILE):
                with open(JAR_RESULT_CACHE_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    self._result_cache = data
        except Exception as e:  # noqa: BLE001
            log_warn(f"[JarProbe] 读取结论缓存失败（忽略）: {e}")

    def _save_result_cache(self) -> None:
        try:
            asset_store.ensure_dir(JAR_ROOT)
            tmp = JAR_RESULT_CACHE_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self._result_cache, f, ensure_ascii=False)
            os.replace(tmp, JAR_RESULT_CACHE_FILE)
        except Exception as e:  # noqa: BLE001
            log_warn(f"[JarProbe] 写入结论缓存失败（忽略）: {e}")

    # ---------------- cache 生命周期 ----------------
    @staticmethod
    def _prune_cache_dir(cache_dir: str, ttl_days: int = JAR_CACHE_TTL_DAYS) -> int:
        """只删过期 jar cache（原来每轮 clear_dir 等于每轮把几百个 jar 重新拉一遍）。"""
        removed = 0
        if ttl_days <= 0 or not os.path.isdir(cache_dir):
            return 0
        cutoff = time.time() - ttl_days * 86400
        for name in os.listdir(cache_dir):
            full = os.path.join(cache_dir, name)
            try:
                if os.path.isfile(full) and os.path.getmtime(full) < cutoff:
                    os.unlink(full)
                    removed += 1
            except Exception:  # noqa: BLE001
                pass
        if removed:
            log_info(f"[JarProbe] jar cache 过期清理 {removed} 个（TTL={ttl_days}天）")
        return removed

    # ---------------- 站点识别 ----------------
    @staticmethod
    def is_jar_site(item: Any) -> bool:
        """type=3、api 非 .py/.js、jar 非空 → jar 站点。"""
        api = (getattr(item, "api", "") or "").strip().lower()
        if api.endswith(".py") or api.endswith(".js"):
            return False
        jar = getattr(item, "jar", "") or ""
        return isinstance(jar, str) and bool(jar.strip())

    @staticmethod
    def jar_url_of(item: Any) -> str:
        jar_raw = getattr(item, "jar", "") or ""
        return jar_raw.split(";md5;")[0].strip() if isinstance(jar_raw, str) else ""

    @staticmethod
    def class_of(item: Any) -> str:
        api = (getattr(item, "api", "") or "").strip()
        return api[len("csp_"):].strip() if api.startswith("csp_") else ""

    # ---------------- 单 URL 取文件（single-flight + TTL） ----------------
    def _url_lock(self, url: str) -> threading.Lock:
        with self._cache_lock:
            lk = self._url_locks.get(url)
            if lk is None:
                lk = threading.Lock()
                self._url_locks[url] = lk
            return lk

    def _get_jar_file(self, jar_url: str, cls: str, md5_hint: str = "") -> Tuple[Optional[str], str]:
        """同一 URL 本轮只下载一次；TTL 内缓存直接复用。返回 (path|None, msg)。

        下载前先查内容索引：URL（含 `;md5;` 指纹）命中已有正文文件就完全不发请求
        —— 这是"raw 与 gh-proxy 同一份 jar 只下一份"的第一道闸。
        """
        with self._cache_lock:
            hit = self._url_paths.get(jar_url)
            failed = self._url_failed.get(jar_url)
        if hit and os.path.isfile(hit):
            return hit, "♻同轮已下载"
        if failed is not None:
            return None, failed[0]
        idx_hit = (asset_index.lookup_md5(md5_hint) if md5_hint else "") \
            or asset_index.lookup_url(jar_url)
        if idx_hit and os.path.isfile(idx_hit):
            with self._cache_lock:
                self._url_paths[jar_url] = idx_hit
            return idx_hit, "♻内容索引复用"
        with self._url_lock(jar_url):
            with self._cache_lock:
                hit = self._url_paths.get(jar_url)
                failed = self._url_failed.get(jar_url)
            if hit and os.path.isfile(hit):
                return hit, "♻同轮已下载"
            if failed is not None:
                return None, failed[0]

            # cache 名只跟 URL 走（不掺类名），同一物理 jar 绝对只有一份
            base = asset_store.filename_of(jar_url, "asset.jar")
            if not base.lower().endswith(".jar"):
                base = f"{base}.jar"
            name = f"{_sha1_short(jar_url)}_{base}"
            path, msg, tb = asset_store.download_file(
                jar_url, JAR_CACHE_ROOT, filename=name, timeout=self.timeout,
                reuse_ttl=JAR_CACHE_TTL_DAYS * 86400,
            )
            if not path:
                with self._cache_lock:
                    self._url_failed[jar_url] = (msg, tb)
                return None, msg
            with self._cache_lock:
                self._url_paths[jar_url] = path
            return path, msg

    def _sha256_of(self, path: str) -> str:
        with self._cache_lock:
            hit = self._sha_by_path.get(path)
        if hit:
            return hit
        try:
            sha = _sha256_file(path)
        except Exception as e:  # noqa: BLE001
            log_warn(f"[JarProbe] sha256 计算失败 {path}: {e}")
            return ""
        with self._cache_lock:
            self._sha_by_path[path] = sha
        return sha

    def _check_key_lock(self, key: str) -> threading.Lock:
        with self._cache_lock:
            lk = self._check_locks.get(key)
            if lk is None:
                lk = threading.Lock()
                self._check_locks[key] = lk
            return lk

    # ---------------- 打标 ----------------
    @staticmethod
    def _mark(item: Any, ok: bool, steps: dict, extra: str = "") -> None:
        info = score.compute(steps)
        item.additional["probe_kind"] = "jar"
        item.additional["probe_steps"] = info["steps"]
        item.additional["probe_level"] = score.LEVEL_USABLE if ok else 0
        item.additional["probe_grade"] = "A" if ok else "D"
        item.additional["probe_usable"] = bool(ok)
        item.additional["probe_degraded"] = False   # jar 只有静态判定，不适用浏览层概念
        item.additional["probe_bits"] = {"u": info["u"], "b": info["b"], "sig": info["sig"], "static": True}
        item.additional["probe_status"] = "ok" if ok else "invalid"
        if extra:
            item.additional["probe_msg"] = f"{info['sig']} level={item.additional['probe_level']} | {extra}"

    @staticmethod
    def _mark_unknown(item: Any, status: str, msg: str, check: Optional[dict] = None) -> None:
        """无法判定（类名缺失 / 未启用 / 下载失败）：放行但不给分，probe_level 置空。"""
        item.additional["probe_kind"] = "jar"
        item.additional["jar_status"] = status
        item.additional["probe_status"] = status
        item.additional["probe_msg"] = msg
        item.additional.pop("probe_level", None)
        item.additional.pop("probe_usable", None)
        item.additional.pop("probe_grade", None)
        if check is not None:
            item.additional["jar_check"] = check

    # ---------------- 单源执行 ----------------
    def _run_one(self, item: CspSite) -> None:
        jar_url = self.jar_url_of(item)
        jar_raw = str(getattr(item, "jar", "") or "")
        _raw_url, md5_hint = asset_index.split_url_md5(jar_raw)
        cls = self.class_of(item)

        if not cls:
            self._mark_unknown(item, "skip", "jar: 类名无法解析，跳过静态检测（不剔除）", {
                "ok": None, "skipped": True, "static": True,
                "detail": f"api 非 csp_Xxx 形式，无法确定类名: {item.api!r}",
            })
            return

        # 1) 取 jar（网络→cache，同 URL 本轮只下一次；本地→直接用，不搬动用户文件）
        if asset_store.is_http(jar_url):
            local_path, msg = self._get_jar_file(jar_url, cls, md5_hint)
            if not local_path:
                self._mark_unknown(item, "download_fail", f"jar: 下载失败（保留，不打分）{msg[:120]}", {
                    "ok": None, "static": True, "jar_url": jar_url, "class": cls, "detail": msg,
                })
                log_warn(f"[JarProbe] {item.key} jar 下载失败: {msg[:120]}")
                return
            from_cache = True
        elif os.path.isfile(jar_url):
            local_path, from_cache = jar_url, False
            msg = "本地文件"
        else:
            self._mark_unknown(item, "skip", "jar: jar 无法定位（非 http 且非本地文件），跳过", {
                "ok": None, "skipped": True, "static": True,
                "detail": f"jar 无法定位（非 http 且非本地文件）: {jar_url!r}",
            })
            return

        # 2) 静态校验（(sha256, 类名) → 结论缓存；同 key 加锁避免并发重复解 dex）
        sha256 = self._sha256_of(local_path) if os.path.isfile(local_path) else ""
        cache_key = f"{sha256}:{cls}" if sha256 else ""
        rep: Optional[dict] = None
        if cache_key:
            with self._cache_lock:
                cached = self._result_cache.get(cache_key)
            if isinstance(cached, dict) and cached.get("ok") is not None:
                rep = dict(cached)
                rep["cached"] = True

        if rep is None and cache_key:
            with self._check_key_lock(cache_key):
                with self._cache_lock:
                    cached = self._result_cache.get(cache_key)
                if isinstance(cached, dict) and cached.get("ok") is not None:
                    rep = dict(cached)
                    rep["cached"] = True
                if rep is None:
                    rep = self._static_check(local_path, cls, jar_url)
                    if rep.get("ok") is not None:
                        with self._cache_lock:
                            self._result_cache[cache_key] = dict(rep)
        if rep is None:
            rep = self._static_check(local_path, cls, jar_url)

        rep["static"] = True
        rep["from_cache"] = from_cache
        rep["cache_path"] = local_path
        if sha256:
            rep.setdefault("sha256", sha256)

        if rep.get("ok"):
            item.additional["jar_status"] = "ok"
            # 3) 通过 → 按内容登记到正式目录（cache 保留，下一轮免下载）
            final, reused = asset_store.store_asset(
                local_path, JAR_FINAL_ROOT, jar_url,
                getattr(item, "name", "") or item.key, ".jar",
                md5_hint=md5_hint, meta=rep,
            )
            if final:
                rep["final_path"] = final
                rep["dedup_reused"] = bool(reused)
                # 落盘即记账：导出阶段（[other] rewrite_local_path!=false）据此把 jar 改成本地路径
                item.additional["jar_path"] = final
            # 4) ext 附属文件（只给通过的站点下载；内容索引/ TTL 命中则复用）
            ext_files = asset_store.download_ext_files(
                getattr(item, "ext", ""), JAR_EXT_ROOT, self.ext_suffixes,
                timeout=self.timeout, site_name=getattr(item, "name", "") or item.key,
            )
            if ext_files:
                item.additional["jar_ext"] = ext_files
            item.additional["jar_check"] = rep
            self._mark(item, True, {"home": "ok", "category": "nt", "detail": "nt",
                                    "play": "nt", "search": "nt"},
                       f"jar静态通过 class={cls} size={rep.get('size')} sha256={str(rep.get('sha256'))[:12]}"
                       + (" cached" if rep.get("cached") else ""))
            log_info(f"✅jar通过 key={item.key} class={cls} size={rep.get('size')} "
                     f"sha256={str(rep.get('sha256'))[:12]} final={rep.get('final_path')} "
                     f"ext={len(ext_files)} cached={bool(rep.get('cached'))}")
        else:
            item.additional["jar_status"] = "fail"
            item.additional["jar_check"] = rep
            self._mark(item, False, {"home": "fail", "category": "nt", "detail": "nt",
                                     "play": "nt", "search": "nt"},
                       f"jar静态未通过 class={cls} detail={rep.get('detail')}")
            log_warn(f"⚠jar未通过 key={item.key} class={cls} detail={rep.get('detail')}")

    def _static_check(self, local_path: str, cls: str, jar_url: str) -> dict:
        try:
            return static_check_jar(local_path, cls, timeout=self.timeout)
        except Exception as e:  # noqa: BLE001
            return {"jar_url": jar_url, "class": cls, "ok": False,
                    "detail": f"{type(e).__name__}: {e}"}

    # ---------------- 主流程 ----------------
    def run(self, item_list: List[Any]) -> List[Any]:
        asset_store.ensure_dir(JAR_CACHE_ROOT)
        self._prune_cache_dir(JAR_CACHE_ROOT)
        asset_store.ensure_dir(JAR_FINAL_ROOT)
        asset_store.ensure_dir(JAR_EXT_ROOT)

        out: List[Optional[Any]] = [None] * len(item_list)
        tasks: List[Tuple[int, CspSite]] = []
        disabled = 0
        total = len(item_list)

        for idx, item in enumerate(item_list):
            if not isinstance(item, CspSite) or not self.is_jar_site(item):
                out[idx] = item
                continue
            if not self.enable_jar:
                self._mark_unknown(item, "skip", "jar: 静态检测未启用（跳过，不剔除）", {
                    "ok": None, "skipped": True,
                    "detail": "jar 静态检测未启用(spider_probe.enable_jar=false)",
                })
                disabled += 1
                out[idx] = item
                continue
            tasks.append((idx, item))

        log_info(f"[JarProbe] 待检测 jar 站点={len(tasks)}（禁用跳过={disabled}），并发={self.workers}，"
                 f"cache TTL={JAR_CACHE_TTL_DAYS}天，结论缓存={len(self._result_cache)} 条")

        if tasks:
            done = 0
            t0 = time.perf_counter()
            with ThreadPoolExecutor(max_workers=min(self.workers, len(tasks))) as ex:
                futures = {ex.submit(self._run_one, item): item for _idx, item in tasks}
                for fut in as_completed(futures):
                    item = futures[fut]
                    done += 1
                    try:
                        fut.result()
                    except Exception as e:  # noqa: BLE001
                        log_warn(f"[JarProbe] 任务异常 key={getattr(item, 'key', '?')} "
                                 f"{type(e).__name__}: {e}")
                        self._mark_unknown(item, "skip", f"jar: 任务异常 {type(e).__name__}: {e}")
                    if done % 25 == 0 or done == len(tasks):
                        log_info(f"[JarProbe] 进度 {done}/{len(tasks)} 耗时={time.perf_counter() - t0:.1f}s")

        for idx, item in tasks:
            out[idx] = item

        self._save_result_cache()

        result = [x for x in out if x is not None]
        if self.strict:
            keep = []
            dropped = 0
            for x in result:
                rep = (getattr(x, "additional", {}) or {}).get("jar_check") or {}
                if rep.get("static") and rep.get("ok") is False:
                    dropped += 1
                    continue
                keep.append(x)
            result = keep
            if dropped:
                log_warn(f"[JarProbe] strict 模式剔除 jar 校验失败站点：{dropped}")

        st: Dict[str, int] = {}
        for x in result:
            extra = getattr(x, "additional", {}) or {}
            s = extra.get("jar_status")
            if not s:
                # 没跑 jar 检测的站点（type != 3 / 非 csp 形式）单独记 not_jar，
                # 旧口径一律落 "?" 会让人误以为"状态未知"，实际是"不适用"
                s = "not_jar" if not self.is_jar_site(x) else "?"
            st[s] = st.get(s, 0) + 1
        log_info(f"[JarProbe] 完成：输入={total} 输出={len(result)} 状态={dict(sorted(st.items()))} "
                 f"结论缓存={len(self._result_cache)} 条")
        return result
