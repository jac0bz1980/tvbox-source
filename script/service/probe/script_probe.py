"""
script/service/probe/script_probe.py

ScriptProbe —— py / js 脚本源"真测活"探针（基于 vendored spider-doctor 运行时）。

职责边界：
- 判定：交给 spider_doctor.core.pipeline.probe_site（FongMi 契约四级链路 + search）
- 文件：py 脚本 → output/spider/py/cache，通过后搬到 output/spider/py
        js 脚本 → output/spider/js/cache，通过后搬到 output/spider/js
        js 通过后，ext 里的 .json/.js 附属文件下载到 output/spider/js/ext
- 工程：每源一个子进程 + join(timeout)/terminate，外层线程池控并发
- 业务：只打标不剔除（导出层按 probe_level 过滤）
- 收尾：py 爬虫运行时 cwd 固定为 output/cache/spider_py_work，写出的 cache_*.json 都落在这里；
        run() 结束时清空该目录内容（目录保留），不再向项目根目录写缓存文件

站点附加信息（additional）：
    probe_kind       py / js
    probe_grade      A/B/C/D（展示用，判据是 probe_level）
    probe_steps      {home/category/detail/play/search: ok|fail|nt}
    probe_bits       {u, b, sig}   可用层/浏览层位图，sig 形如 "DPS:111 HC:00"
    probe_usable     detail+play+search 是否全通过
    probe_degraded   可用但浏览层不全（首页/分类挂了但能搜能播）
    probe_ms         {level: 毫秒}
    probe_errors     {level: 错误文本}，保留页面/运行时真实异常，便于区分探测 bug 与源失效
    probe_notes      {level: 跳过/成功说明}
    probe_parser_required  还需要 parser（未解析成功）才能验证播放
    probe_parser_resolved  官方页是否已被 parser 解析出直链
    probe_play_kind  direct / html / parse / jx / cloud / p2p / stream
    probe_report     完整 SiteReport（dict，便于排查）
    probe_level      0..730（U*100+B*10，见 score.py）
    probe_status     ok / a|b|c|d / file_download_fail / driver_not_js / timeout / skip / error
    probe_msg        一行摘要
    probe_traceback  下载/加载异常堆栈
    probe_driver_not_js      驱动地址可访问但返回的不是 JS（m3u8/HTML/JSON），已删坏缓存
    probe_driver_fallback    主驱动失效时实际使用的备用驱动 URL（配 drpy2_fallback 时）
    probe_parser_unconfirmed 只被"声明型"解析器解析成功（未验活），仅证明可解析，不改评分
    probe_anti_bot           某一步返回 HTML 被当 JSON 解析（平台风控/验证页）
    probe_rule_missing       ext 规则 URL 404（下载回 404 页面）
    probe_unsupported_runtime 规则依赖 drpy-core-lite 等本项目未提供的运行时
"""
from __future__ import annotations

import contextlib
import copy
import hashlib
import io
import os
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import fields, is_dataclass
import multiprocessing as mp
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from script.model.site_model import CspSite
from script.service.probe import asset_store, download_helper, js_flavor, score
from script.service.probe.base_probe import BaseProbe
from script.utils.log_helper import log_info, log_warn

# 项目根目录，和 config_loader 保持一致
BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "../../../"))
SPIDER_PY_FINAL_ROOT = os.path.join(BASE_DIR, "output/spider/py")
SPIDER_PY_CACHE_ROOT = os.path.join(SPIDER_PY_FINAL_ROOT, "cache")
SPIDER_JS_ROOT = os.path.join(BASE_DIR, "output/spider/js")
SPIDER_JS_CACHE_ROOT = os.path.join(SPIDER_JS_ROOT, "cache")
SPIDER_JS_EXT_ROOT = os.path.join(SPIDER_JS_ROOT, "ext")
# py 爬虫运行时的工作目录（CatVod 风格脚本会把 cache_*.json 写到 cwd）：
# 统一放 output/cache，不再污染项目根目录；每轮探测结束清空内容（目录保留）。
# 4K 阶段在主进程直接调 PyRuntime，script/vendor/base/spider.py 也把缓存绝对路径固定到该目录。
PY_RUNTIME_CACHE_DIR = os.path.join(BASE_DIR, "output/cache/spider_py_work")

# 视为"可落盘"的等级（py 脚本搬到 output/spider/py；js 一律下载即落盘）
GOOD_GRADES = ("A", "B")

# js cache 跨轮复用：同名同大小直接复用，超过该天数的旧缓存才清掉
JS_CACHE_TTL_DAYS = 7

# py cache 跨轮复用：同一 URL 24 小时内只下一次（文件名带 URL 指纹，天然去重）
PY_CACHE_TTL_SECONDS = 24 * 3600

# py cache 过期清理天数（略大于复用窗口，留一轮余量）
PY_CACHE_TTL_DAYS = 2

# py 运行时缓存目录归 output/cache 管理（不再从项目根目录做兜底清理）


# ---------------------------------------------------------------- 运行时缓存清理

def clean_spider_runtime_cache() -> int:
    """清空 py 爬虫运行时缓存目录里的临时文件，保留持久化站点目录。

    探测前把子进程 cwd 切到该目录，脚本写出的 cache_*.json / did 等全部落在 output/cache；
    本轮探测结束清理这些临时文件，但 `sites/` 下是 PyLocal/PyNet 的持久化 KV/缓存，
    不能删，否则跨轮缓存和 local 状态会失效。
    """
    if not os.path.isdir(PY_RUNTIME_CACHE_DIR):
        return 0
    removed = 0
    for name in os.listdir(PY_RUNTIME_CACHE_DIR):
        if name == "sites":
            continue
        full_path = os.path.join(PY_RUNTIME_CACHE_DIR, name)
        try:
            if os.path.isdir(full_path):
                import shutil
                shutil.rmtree(full_path, ignore_errors=True)
            else:
                os.unlink(full_path)
            removed += 1
        except Exception as e:  # noqa: BLE001
            log_warn(f"[ScriptProbe] 清理运行时缓存失败 {full_path}: {e}")
    if removed:
        log_info(f"[ScriptProbe] 已清空运行时缓存目录 {PY_RUNTIME_CACHE_DIR}（{removed} 项）")
    return removed


# ---------------------------------------------------------------- 文件助手

def _prune_cache_dir(cache_dir: str, ttl_days: int = JS_CACHE_TTL_DAYS) -> int:
    """只删过期的 cache 文件（js 驱动跨轮复用：drpy2.min.js 这类公共驱动不必每轮重下）。"""
    removed = 0
    if ttl_days <= 0 or not os.path.isdir(cache_dir):
        return 0
    cutoff = time.time() - ttl_days * 86400
    for name in os.listdir(cache_dir):
        full_path = os.path.join(cache_dir, name)
        try:
            if os.path.isfile(full_path) and os.path.getmtime(full_path) < cutoff:
                os.unlink(full_path)
                removed += 1
        except Exception:  # noqa: BLE001
            pass
    if removed:
        log_info(f"[ScriptProbe] js cache 过期清理 {removed} 个（TTL={ttl_days}天）")
    return removed


def _py_cache_path(url: str, fallback_key: str) -> str:
    """稳定的 py cache 路径：URL 指纹 + 原始文件名，同一 URL 跨轮可复用。"""
    asset_store.ensure_dir(SPIDER_PY_CACHE_ROOT)
    name = os.path.basename(urlparse(url).path) or f"{fallback_key}.py"
    if not name.lower().endswith(".py"):
        name = f"{fallback_key}.py"
    safe = "".join(c if c.isalnum() or c in "._-" else "_" for c in name)[:80] or "script.py"
    return os.path.join(SPIDER_PY_CACHE_ROOT, f"{download_helper.url_fingerprint(url)}_{safe}")


def _download_py_file(url: str, site_key: str) -> Tuple[Optional[str], str, str]:
    """下载 py 脚本到 cache（限流 + 退避重试 + 24h 复用）。

    返回 (local_path | None, debug_msg, traceback_str)。
    失败只打一行摘要，完整堆栈通过 traceback_str 挂到站点 additional 里，
    避免一轮几百条 WARN 把日志刷爆。
    """
    debug_msg = f"[PyDownload] key={site_key} url={url}"
    save_path = _py_cache_path(url, site_key)
    if download_helper.is_fresh(save_path, PY_CACHE_TTL_SECONDS):
        debug_msg += f" | ♻复用cache: {os.path.basename(save_path)} ({os.path.getsize(save_path)} B)"
        return save_path, debug_msg, ""

    data, status, msg = download_helper.fetch_bytes(url, timeout=15, retries=2)
    if data is None:
        debug_msg += f" | ❌下载失败 status={status} {msg}"
        return None, debug_msg, ""

    try:
        with open(save_path, "wb") as f:
            f.write(data)
    except OSError as e:  # noqa: BLE001
        debug_msg += f" | ❌写入cache失败: {e}"
        return None, debug_msg, traceback.format_exc()

    size = os.path.getsize(save_path)
    if size <= 0:
        try:
            os.unlink(save_path)
        except OSError:
            pass
        debug_msg += " | 文件写入后大小为0字节，丢弃"
        return None, debug_msg, ""

    debug_msg += f" | ✅已写入cache: {os.path.basename(save_path)}, size={size}"
    return save_path, debug_msg, ""


# ---------------------------------------------------------------- 判定助手

def _normalize_ext(ext: Any) -> str:
    """ext 可能是 str / dict / list / None；统一成 FongMi init 收的 JSON 字符串。"""
    if ext is None:
        return ""
    if isinstance(ext, str):
        return ext.strip()
    try:
        import json

        return json.dumps(ext, ensure_ascii=False)
    except TypeError:
        return str(ext)


def _enter_runtime_cache_dir() -> None:
    """把当前进程 cwd 切到 output/cache/spider_py_work，隔离 py 爬虫写出的缓存文件。"""
    try:
        os.makedirs(PY_RUNTIME_CACHE_DIR, exist_ok=True)
        os.chdir(PY_RUNTIME_CACHE_DIR)
    except Exception as e:  # noqa: BLE001
        log_warn(f"[ScriptProbe] 切换运行时缓存目录失败 {PY_RUNTIME_CACHE_DIR}: {e}")


def _select_mp_context():
    """Linux 用 forkserver，避免“线程池里 fork”继承锁；Windows 用 spawn。"""
    if os.name == "nt":
        return mp.get_context("spawn")
    try:
        return mp.get_context("forkserver")
    except ValueError:
        return mp.get_context("spawn")


_PROCESS_CONTEXT = _select_mp_context()


def _plain_snapshot(value, depth: int = 0):
    """把 SiteReport / StepResult 转成可 pickle、可 JSON 的普通结构。

    源脚本有时会把生成器/自定义对象塞进 detail / play 返回，沿用到
    play_candidates_all 或 StepResult.sample；直接 asdict 再 conn.send 会
    `cannot pickle 'generator'`。这里对生成器先物化（限 2000 项），未知对象
    转字符串，保证父进程一定能收到结果。
    """
    if depth > 12:
        return str(value)[:200]
    if value is None or isinstance(value, (str, int, float, bool, bytes)):
        return value
    if is_dataclass(value) and not isinstance(value, type):
        return {
            f.name: _plain_snapshot(getattr(value, f.name), depth + 1)
            for f in fields(value)
        }
    if isinstance(value, dict):
        return {
            _plain_snapshot(k, depth + 1): _plain_snapshot(v, depth + 1)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_plain_snapshot(v, depth + 1) for v in value]
    if hasattr(value, "__next__") and hasattr(value, "__iter__"):
        out = []
        try:
            for i, item in enumerate(value):
                if i >= 2000:
                    break
                out.append(_plain_snapshot(item, depth + 1))
        except Exception:  # noqa: BLE001
            pass
        return out
    # Path / 自定义对象等：只保留可读文本，避免再次触发不可序列化。
    try:
        return str(value)[:500]
    except Exception:  # noqa: BLE001
        return ""


def _site_worker(site_dict: dict, timeout: float, search_word: str, do_search: bool, conn,
                 search_words: list[str] | None = None) -> None:
    """子进程：单源真测活。任何异常都转成结果回传，不打断批处理。

    stdout/stderr 只在子进程内捕获：成功时丢弃，失败时随错误一起回传最后 2000 字符，
    避免源脚本的调试 print 把主日志刷爆。
    """
    _enter_runtime_cache_dir()
    output = io.StringIO()
    try:
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            from script.vendor.spider_doctor.core.config_loader import SiteDef
            from script.vendor.spider_doctor.core.pipeline import probe_site

            site = SiteDef(**site_dict)

            def _progress(partial_rep):
                # 只回传轻量快照；完整 play_candidates_all 可能很大，超时恢复
                # 只需要步骤状态和播放/页面 URL。
                conn.send(("partial", {
                    "key": partial_rep.key,
                    "name": partial_rep.name,
                    "kind": partial_rep.kind,
                    "api": partial_rep.api,
                    "ext": partial_rep.ext,
                    "steps": [_plain_snapshot(s) for s in partial_rep.steps],
                    "load_error": partial_rep.load_error,
                    "load_ms": partial_rep.load_ms,
                    "play_url": partial_rep.play_url,
                    "play_page_url": partial_rep.play_page_url,
                    "play_mode": partial_rep.play_mode,
                    "play_parser": partial_rep.play_parser,
                    "play_headers": _plain_snapshot(partial_rep.play_headers),
                    "sniff_required": partial_rep.sniff_required,
                    "media_direct": partial_rep.media_direct,
                }))

            rep = probe_site(site, timeout=timeout, search_word=search_word,
                             do_search=do_search, progress_cb=_progress,
                             search_words=search_words)
        conn.send(("ok", _plain_snapshot(rep), ""))
    except Exception as e:  # noqa: BLE001
        tail = output.getvalue()[-2000:]
        conn.send(("err", f"{type(e).__name__}: {e}\n{traceback.format_exc()}", tail))
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _batch_worker(site_dicts: list, timeout: float, search_word: str, do_search: bool,
                  conn, search_words: list[str] | None = None) -> None:
    """子进程：一次跑一小批源，逐个回传结果。

    Windows 只能 spawn，单站一个进程时 519ms 的启动+导入开销要乘上几百次
    （实测 390 站里 202s 纯启动）。这里把 6 个站塞进一个进程，导入只做一次；
    每站仍独立调用 `probe_site`、独立回传，判定口径与单站进程完全一致。
    """
    _enter_runtime_cache_dir()
    from script.vendor.spider_doctor.core.config_loader import SiteDef
    from script.vendor.spider_doctor.core.pipeline import probe_site

    for i, site_dict in enumerate(site_dicts):
        conn.send(("start", i))
        output = io.StringIO()
        try:
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
                site = SiteDef(**site_dict)
                rep = probe_site(site, timeout=timeout, search_word=search_word,
                                 do_search=do_search, search_words=search_words)
            conn.send(("item", i, "ok", _plain_snapshot(rep), ""))
        except Exception as e:  # noqa: BLE001
            tail = output.getvalue()[-2000:]
            conn.send(("item", i, "err",
                       f"{type(e).__name__}: {e}\n{traceback.format_exc()}", tail))
    try:
        conn.send(("batch_done", len(site_dicts)))
    except Exception:  # noqa: BLE001
        pass
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


class ScriptProbe(BaseProbe):
    """py / js 脚本源真测活探针（打标，不剔除）。"""

    def __init__(self, exec_timeout: int = 30, workers: int = 4,
                 do_search: bool = True, search_word: str = "爱",
                 search_words: Optional[list[str]] = None,
                 enable_py: bool = True, enable_js: bool = False,
                 parser_resolver=None, retry_on_timeout: bool = True,
                 retry_timeout: int = 90, batch_size: int = 6,
                 drpy2_fallback: str = "", source_dedupe: bool = True):
        self.exec_timeout = exec_timeout
        self.workers = max(1, workers)
        self.do_search = do_search
        self.search_word = search_word
        self.search_words = [str(w).strip() for w in (search_words or []) if str(w).strip()]
        self.enable_py = enable_py
        self.enable_js = enable_js
        self.parser_resolver = parser_resolver
        # drpy2 主地址被上游换成 m3u8/HTML 时的备用驱动（空=不启用）。
        # 2026-12 现场：tvbox.catvod.com/js/drpy2.min.js 返回 m3u8，4 个官方平台源直接 D。
        self.drpy2_fallback = (drpy2_fallback or "").strip()
        # 低配机 CPU 排队会把正常源顶到超时；超时源单独用更长预算复测一次，
        # 只重试 timeout，不给 404/语法错误等永久失败浪费第二次。
        self.retry_on_timeout = bool(retry_on_timeout)
        self.retry_timeout = max(int(exec_timeout), int(retry_timeout or exec_timeout))
        # 批处理打包大小：1 = 恢复"每站一个子进程"的老行为；Windows 上默认 6，
        # 把 spawn+import 的 ~519ms 摊到 6 个站上。环境变量可临时 A/B，不改 config.ini。
        try:
            env_batch = int(os.environ.get("TVBOX_SCRIPT_BATCH", "0") or 0)
        except Exception:  # noqa: BLE001
            env_batch = 0
        self.batch_size = max(1, env_batch or int(batch_size or 6))
        # 同 URL 本轮只下一次（drpy2.min.js 这类驱动被上百站点共用，并发准备时会重复请求）
        self._dl_locks: Dict[str, threading.Lock] = {}
        self._dl_lock_guard = threading.Lock()
        # 源级去重：同一份驱动 + 同一份 ext 的站点行为完全一致，只真测活一次，
        # 其余站点克隆探测结论（key/name 等展示字段仍各自保留）。
        # 关闭时退回"每站各测一次"的老行为，便于 A/B 对比准确率。
        self.source_dedupe = bool(source_dedupe)
        self._sha_cache: Dict[str, str] = {}
        self._sha_lock = threading.Lock()
        # 阶段预算 deadline（monotonic）：到点后未派发的分片标 budget_skipped，不判死
        self.deadline: Optional[float] = None

    def set_deadline(self, deadline: Optional[float]) -> None:
        self.deadline = deadline

    def _budget_over(self) -> bool:
        return self.deadline is not None and time.monotonic() >= self.deadline

    def _url_lock(self, url: str) -> threading.Lock:
        with self._dl_lock_guard:
            lk = self._dl_locks.get(url)
            if lk is None:
                lk = threading.Lock()
                self._dl_locks[url] = lk
            return lk

    # ---------------- 源级去重 ----------------
    def _file_sha(self, path: str) -> str:
        """驱动文件的 sha256（带进程内缓存，同路径只算一次）。"""
        if not path:
            return ""
        with self._sha_lock:
            hit = self._sha_cache.get(path)
        if hit is not None:
            return hit
        digest = ""
        try:
            h = hashlib.sha256()
            with open(path, "rb") as f:
                for block in iter(lambda: f.read(1 << 20), b""):
                    h.update(block)
            digest = h.hexdigest()
        except OSError:
            digest = ""
        with self._sha_lock:
            self._sha_cache[path] = digest
        return digest

    def _source_key(self, task: Tuple[int, CspSite, dict, str, bool, str]) -> str:
        """把"行为等价"的站点归成一组：驱动内容 sha + ext 规则 + api query。

        站点 key/name/播放器展示字段不参与指纹，因为它们不影响脚本行为；
        api 的 query 可能带站点专属参数（?site=xx），必须保留；
        jar 只影响 csp_jar（脚本源不用），ext 内容不同就是不同规则，不能合并。
        """
        idx, site, site_dict, local_path, from_cache, kind = task
        sha = self._file_sha(local_path)
        api = str(site_dict.get("api") or "")
        query = api.split("?", 1)[1] if "?" in api else ""
        ext = _normalize_ext(getattr(site, "ext", "") or "")
        raw = "|".join((kind or "", sha, str(site_dict.get("jar") or ""), query,
                        ext, str(site_dict.get("searchable")), str(site_dict.get("api_base") or "")))
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()

    # ---------------- 站点识别 ----------------
    @staticmethod
    def _kind(site: Any) -> Optional[str]:
        api = (getattr(site, "api", "") or "").strip().lower()
        if not api:
            return None
        if api.endswith(".py"):
            return "py"
        if api.endswith(".js"):
            return "js"
        return None

    def _to_site_dict(self, site: CspSite, api_override: str = "") -> dict:
        api = api_override or (getattr(site, "api", "") or "").strip()
        original_api = (getattr(site, "api", "") or "").strip()
        return {
            "key": site.key,
            "name": site.name or site.key,
            "type": 3,
            "api": api,
            # 本地 cache 路径只用于读源码；相对 import 必须按原始 URL 解析
            "api_base": original_api if (api != original_api and original_api.startswith(("http://", "https://"))) else "",
            "ext": _normalize_ext(getattr(site, "ext", "")),
            "jar": getattr(site, "jar", "") or "",
            "searchable": getattr(site, "searchable", None),
        }

    # ---------------- 单源执行（子进程 + 超时） ----------------
    def _run_inline(self, site_dict: dict, timeout: float | None = None) -> Tuple[Optional[dict], str]:
        """进程不可用时的退化路径：本进程内直接跑（无超时保护）。"""
        run_timeout = self.exec_timeout if timeout is None else timeout
        prev_cwd = os.getcwd()
        _enter_runtime_cache_dir()
        try:
            from script.vendor.spider_doctor.core.config_loader import SiteDef
            from script.vendor.spider_doctor.core.pipeline import probe_site

            rep = probe_site(SiteDef(**site_dict), timeout=run_timeout,
                             search_word=self.search_word, do_search=self.do_search,
                             search_words=self.search_words)
            return _plain_snapshot(rep), ""
        except Exception as e:  # noqa: BLE001
            return None, f"{type(e).__name__}: {e}"
        finally:
            # 本进程内执行必须还原 cwd，避免影响后续导出等相对路径逻辑
            try:
                os.chdir(prev_cwd)
            except Exception:  # noqa: BLE001
                pass

    def _run_one(self, site_dict: dict, timeout: float | None = None) -> Tuple[Optional[dict], str]:
        run_timeout = self.exec_timeout if timeout is None else timeout
        parent_conn, child_conn = _PROCESS_CONTEXT.Pipe(duplex=False)
        p = _PROCESS_CONTEXT.Process(
            target=_site_worker,
            args=(site_dict, run_timeout, self.search_word, self.do_search, child_conn,
                  self.search_words),
        )
        try:
            p.start()
        except Exception as e:  # noqa: BLE001
            # Windows spawn 要求入口模块有 __main__ 保护；被当作库调用时会走到这里
            try:
                child_conn.close()
                parent_conn.close()
            except Exception:
                pass
            log_warn(f"[ScriptProbe] 子进程启动失败（{type(e).__name__}），退回进程内执行（无超时保护）")
            return self._run_inline(site_dict, timeout=run_timeout)
        child_conn.close()

        status: Optional[str] = None
        payload: Any = ""
        child_tail = ""
        partial: Optional[dict] = None
        deadline = time.monotonic() + run_timeout
        try:
            # 先收结果再 join：Pipe 由父进程主动读取，不会出现 Queue feeder 被塞满、
            # 子进程阻塞在 put、父进程阻塞在 join 的死锁。
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    status = "timeout"
                    payload = f"timeout>{run_timeout}s"
                    break
                if not parent_conn.poll(min(0.2, remaining)):
                    continue
                try:
                    recv = parent_conn.recv()
                except EOFError:
                    status = "err"
                    payload = "子进程提前关闭 Pipe"
                    break
                if not (isinstance(recv, tuple) and len(recv) >= 2):
                    status, payload = "err", "invalid child payload"
                    break
                kind = recv[0]
                if kind == "partial":
                    if isinstance(recv[1], dict):
                        partial = recv[1]
                    continue
                status, payload = kind, recv[1]
                child_tail = str(recv[2]) if len(recv) > 2 else ""
                break
        finally:
            try:
                parent_conn.close()
            except Exception:
                pass
            if p.is_alive():
                p.terminate()
                p.join(3)
                if p.is_alive():
                    try:
                        p.kill()
                    except Exception:
                        pass
                    p.join(2)
            else:
                p.join(1)

        if status == "timeout":
            if partial:
                partial["partial_timeout"] = True
                partial["partial_msg"] = str(payload)
                return partial, f"{payload}（保留已完成步骤）"
            return None, str(payload)
        if status != "ok":
            if status == "err" and partial:
                partial["partial_error"] = True
                partial["partial_msg"] = str(payload)
                return partial, f"{payload}（保留已完成步骤）"
            msg = str(payload)[:800]
            if child_tail:
                msg += f"\n--- child output ---\n{child_tail}"
            return None, msg
        return payload, ""

    def _run_chunk(self, chunk: list[tuple[int, dict]],
                   timeout: float | None = None) -> Dict[int, Tuple[Optional[dict], str]]:
        """把一小批源放进同一个子进程跑，返回 {chunk 内下标: (rep, msg)}。

        容错：整批硬上限 = 单站超时×站数 + 6s；若连续 `单站超时+6s` 没有任何回传，
        认定当前站卡死，杀进程。已回传的站保留结果，**尚未开始**的站按 timeout 交给
        调用方重派单站进程（只重派一次），所以不会因为一个坏源连坐掉后面几个。
        """
        run_timeout = float(self.exec_timeout if timeout is None else timeout)
        n = len(chunk)
        if n == 0:
            return {}
        if n == 1:
            rep, msg = self._run_one(chunk[0][1], timeout=run_timeout)
            return {chunk[0][0]: (rep, msg)}

        parent_conn, child_conn = _PROCESS_CONTEXT.Pipe(duplex=False)
        p = _PROCESS_CONTEXT.Process(
            target=_batch_worker,
            args=([sd for _, sd in chunk], run_timeout, self.search_word,
                  self.do_search, child_conn, self.search_words),
        )
        try:
            p.start()
        except Exception as e:  # noqa: BLE001
            try:
                parent_conn.close()
                child_conn.close()
            except Exception:  # noqa: BLE001
                pass
            log_warn(f"[ScriptProbe] 批量子进程启动失败（{type(e).__name__}），退回单站进程")
            return {i: self._run_one(sd, timeout=run_timeout) for i, sd in chunk}
        child_conn.close()

        results: Dict[int, Tuple[Optional[dict], str]] = {}
        order = [i for i, _ in chunk]
        stall_limit = run_timeout + 6.0
        hard_deadline = time.monotonic() + run_timeout * n + 6.0
        last_msg = time.monotonic()
        started: Optional[int] = None
        killed = ""
        try:
            while len(results) < n:
                now = time.monotonic()
                if now >= hard_deadline:
                    killed = f"batch_hard_timeout>{run_timeout * n:.0f}s"
                    break
                if now - last_msg >= stall_limit:
                    killed = f"batch_stall>{stall_limit:.0f}s"
                    break
                wait = max(0.0, min(0.2, min(hard_deadline, last_msg + stall_limit) - now))
                if not parent_conn.poll(wait):
                    continue
                try:
                    recv = parent_conn.recv()
                except EOFError:
                    killed = "child_pipe_closed"
                    break
                last_msg = time.monotonic()
                if not (isinstance(recv, tuple) and recv):
                    continue
                kind = recv[0]
                if kind == "start":
                    started = int(recv[1])
                    continue
                if kind == "item" and len(recv) >= 5:
                    _, pos, st, payload, tail = recv[:5]
                    pos = int(pos)
                    if st == "ok" and isinstance(payload, dict):
                        results[pos] = (payload, "")
                    else:
                        msg = str(payload)[:800]
                        if tail:
                            msg += f"\n--- child output ---\n{tail}"
                        results[pos] = (None, msg)
                    started = None
                elif kind == "batch_done":
                    break
        finally:
            try:
                parent_conn.close()
            except Exception:  # noqa: BLE001
                pass
            if p.is_alive():
                p.terminate()
                p.join(3)
                if p.is_alive():
                    try:
                        p.kill()
                    except Exception:  # noqa: BLE001
                        pass
                    p.join(2)
            else:
                p.join(1)

        for pos in order:
            if pos in results:
                continue
            # 只知道"正在跑哪个"，之后的一律视为未开始
            if started is not None and order.index(pos) > order.index(started):
                results[pos] = (None, "batch_not_started")
            else:
                results[pos] = (None, killed or "timeout>batch")
        return results

    # ---------------- 打标 ----------------
    def _run_with_retry(self, site_key: str, site_dict: dict) -> Tuple[Optional[dict], str]:
        """低配机超时复测：只对 timeout 增加一次更长预算，永久错误不重试。"""
        rep, msg = self._run_one(site_dict)
        if (rep is None and self.retry_on_timeout and self.retry_timeout > self.exec_timeout
                and "timeout" in (msg or "")):
            log_warn(f"[ScriptProbe] {site_key} 首次超时，"
                     f"按低配模式用 {self.retry_timeout}s 复测一次")
            rep, msg = self._run_one(site_dict, timeout=self.retry_timeout)
        return rep, msg

    def _mark(self, site: CspSite, rep: dict, extra_msg: str = "", kind: str = "") -> str:
        steps = rep.get("steps", []) or []
        play_url = rep.get("play_url") or ""
        play_page_url = rep.get("play_page_url") or ""
        play_mode = rep.get("play_mode") or ""
        play_parser = rep.get("play_parser") or ""
        parser_resolved = False
        parser_unconfirmed = False
        parser_error = ""
        # 子进程里没有解析器对象；官方平台页在父进程补一次“按 parses.flag 调解析器”。
        # 必须在 score.compute 之前做：否则解析成功只写 play_url，probe_steps/usable
        # 仍按旧 skipped 计算，会把本来能解析的官方页永久留在 unverified。
        if not play_url and play_page_url and self.parser_resolver is not None:
            try:
                got = self.parser_resolver.resolve_any(play_page_url, timeout=self.exec_timeout)
            except Exception as e:  # noqa: BLE001
                got = {}
                parser_error = f"{type(e).__name__}: {e}"[:300]
            if got.get("ok") and got.get("url"):
                # confirmed=False 表示这条解析器只是"声明了该平台"（没过 ParseProbe 验活）。
                # 它能证明"页面可解析"，但不能证明源可用：只落诊断字段，不改评分。
                if got.get("confirmed") is False:
                    parser_unconfirmed = True
                    parser_error = f"parser_unconfirmed:{got.get('parser', '')}"[:300]
                    site.additional["probe_parser_unconfirmed"] = True
                    site.additional["probe_parser_preview"] = str(got["url"])[:200]
                    if got.get("platform"):
                        site.additional["probe_parser_platform"] = str(got["platform"])[:40]
                else:
                    play_url = got["url"]
                    play_mode = "official_parser"
                    play_parser = got.get("parser", "")
                    parser_resolved = True
                    for s in steps:
                        if str(s.get("level") or "") == "play":
                            s["ok"] = True
                            s["skipped"] = None
                            s["error"] = None
                            s["detail"] = f"official_parser {play_parser}".strip()
                            sample = s.get("sample") if isinstance(s.get("sample"), dict) else {}
                            sample["play_mode"] = "official_parser"
                            sample["url"] = play_url[:200]
                            sample["parser"] = play_parser
                            s["sample"] = sample
                            break
                    else:
                        steps.append({
                            "level": "play", "ok": True, "ms": 0,
                            "detail": f"official_parser {play_parser}".strip(),
                            "sample": {"play_mode": "official_parser", "url": play_url[:200]},
                        })
                    rep["play_url"] = play_url
                    rep["play_mode"] = play_mode
                    rep["play_parser"] = play_parser
            else:
                if not parser_error:
                    # 之前只读 error/msg，reason 被丢掉，no_parser_for_platform /
                    # http_403 / no_generic_parser 全塌缩成一句 parser_no_url，
                    # 导致 B 层 17 条看起来一模一样、根因无法分辨。
                    reason = str(got.get("reason") or "").strip()
                    if not reason:
                        reason = str(got.get("error") or got.get("msg") or "parser_no_url")
                    tried = got.get("tried") or []
                    if tried:
                        tried_bits = []
                        for t in tried[:3]:
                            name = str(t.get("name") or "")[:24]
                            rs = str(t.get("reason") or "")[:32]
                            tried_bits.append(f"{name}={rs}" if rs else name)
                        reason = f"{reason} [{len(tried)} tried: {';'.join(tried_bits)}]"
                    generic_reason = str(got.get("generic_reason") or "").strip()
                    if generic_reason and generic_reason != reason:
                        reason = f"{reason} | generic={generic_reason}"
                    parser_error = reason[:300]
        info = score.compute(steps)
        grade = info["grade"]
        level = info["level"]

        done = [s for s in steps if not s.get("level") in (None,)]
        ms_map = {s.get("level"): int(s.get("ms") or 0) for s in done}
        total_ms = sum(ms_map.values())

        site.additional["probe_kind"] = kind or ("py" if (site.api or "").lower().endswith(".py") else "js")
        site.additional["probe_grade"] = grade
        site.additional["probe_steps"] = info["steps"]
        site.additional["probe_bits"] = {"u": info["u"], "b": info["b"], "sig": info["sig"]}
        site.additional["probe_usable"] = info["usable"]
        site.additional["probe_verified"] = info["verified"]
        site.additional["probe_partial"] = info["partial"]
        site.additional["probe_partial_reason"] = info.get("partial_reason", "")
        site.additional["probe_tier"] = info["tier"]
        site.additional["probe_degraded"] = info["degraded"]
        site.additional["probe_level"] = level
        site.additional["probe_ms"] = ms_map
        # 只保留可读的失败/跳过原因，probe_report 仍按重字段剔除。
        # 没有这些文本时，缓存里只剩 DPS/HC 位图，无法区分参数 bug、源失效和反爬。
        load_err = rep.get("load_error") or ""
        errors: dict[str, str] = {}
        notes: dict[str, str] = {}
        for s in steps:
            name = str(s.get("level") or "")
            if not name:
                continue
            err = str(s.get("error") or "").strip()
            skip = str(s.get("skipped") or "").strip()
            note = str(s.get("detail") or "").strip()
            if err:
                errors[name] = err[:400]
            elif skip:
                notes[name] = f"nt: {skip}"[:400]
            elif note:
                notes[name] = note[:400]
        if load_err:
            errors["load"] = load_err[:400]
        # home 未出 class 时带上驱动侧特征（pdfa 命中数 / 规则报错 / 首页原文），
        # 否则缓存里只剩“class 为空”，无法区分站点死掉和规则过期。
        home_diag = str(rep.get("home_diag") or "").strip()
        if home_diag:
            errors["home_diag"] = home_diag[:600]
        # 失败语义分档：把"平台反爬 / 规则结构失效 / 运行时依赖缺失"从"源真的不能用"里拆出来。
        # 否则 B/C/D 里混着三种完全不同的问题，看数字只会得出"都不行"的错误结论。
        if load_err and ("drpy-core-lite" in load_err or "drpy_core_lite" in load_err):
            site.additional["probe_unsupported_runtime"] = True
        _html_steps = [n for n, v in errors.items()
                       if "Unexpected token '<'" in v or "<!DOCTYPE" in v]
        if _html_steps:
            # 典型：bilibili 搜索接口 412 返回 HTML 风控页（需要 buvid3/SESSDATA），
            # 规则直接 JSON.parse 于是报 SyntaxError。属于平台反爬，不是源坏。
            site.additional["probe_anti_bot"] = True
            site.additional["probe_anti_bot_steps"] = ",".join(_html_steps)[:80]
        if home_diag and "-> 404" in home_diag:
            # ext 规则 URL 已 404，下载回来的 404 页面被当 JSON 解析
            site.additional["probe_rule_missing"] = True
        if str(errors.get("home") or "").strip() in ("class 为空", "home: class 为空"):
            site.additional["probe_empty_home"] = True
        # 规则自身写错（如 `burl is not defined` 应为 `purl`）在任何客户端都会同样报错，
        # 归为 rule_bug，避免被当成“探针不支持”而反复重试。
        _rule_bug = [
            f"{k}:{v}" for k, v in list(errors.items()) + list(notes.items())
            if "ReferenceError" in v or "is not defined" in v
        ]
        if _rule_bug:
            site.additional["probe_rule_bug"] = True
            errors["rule_bug"] = " | ".join(_rule_bug)[:400]
        if parser_error:
            errors["play_parser"] = parser_error
        if errors:
            site.additional["probe_errors"] = errors
        if notes:
            site.additional["probe_notes"] = notes
        if info["tier"] == "unverified":
            because = "play:" + (rep.get("play_mode") or "not_verified")
            site.additional["probe_unverified_reason"] = because
        site.additional["probe_report"] = rep
        site.additional["probe_status"] = (
            "timeout_partial" if rep.get("partial_timeout")
            else ("ok" if info["usable"] else ("partial" if info["partial"] else grade.lower()))
        )
        if rep.get("partial_timeout"):
            site.additional["probe_timeout"] = True
            site.additional["probe_partial_report"] = True
        if rep.get("partial_error"):
            site.additional["probe_partial_error"] = True
            site.additional["probe_partial_msg"] = rep.get("partial_msg", "")[:200]
        # ---- 第三层（视频测速）素材：pipeline 已回来的真实播放地址 + 线路列表 ----
        if play_url:
            site.additional["play_url"] = play_url
            play_headers = rep.get("play_headers") or {}
            if isinstance(play_headers, dict) and play_headers:
                site.additional["play_headers"] = {
                    str(k): str(v) for k, v in play_headers.items()
                    if str(k).strip() and isinstance(v, (str, int, float, bool))
                }
            kind = score.classify_play_kind(play_url)
            site.additional["play_kind"] = kind
            site.additional["media_direct"] = (
                True if parser_resolved
                else (bool(rep.get("media_direct", True)) and score.kind_measurable(kind))
            )
        if play_page_url:
            site.additional["play_page_url"] = play_page_url
        if play_mode:
            site.additional["play_mode"] = play_mode
        if play_parser:
            site.additional["play_parser"] = play_parser
        if play_page_url and self.parser_resolver is not None:
            site.additional["probe_parser_resolved"] = bool(parser_resolved)
        # play 只是页面/解析标记时，明确标出“需要 parser/嗅探”，
        # 避免后续导出把它当成已验证直链，也便于单独筛 B 层 parser 源。
        if play_mode in ("parse", "jx", "official_parser") or rep.get("sniff_required"):
            site.additional["probe_parser_required"] = True
            site.additional["probe_play_kind"] = play_mode or "parse"
        elif play_url:
            site.additional["probe_play_kind"] = score.classify_play_kind(play_url)
        play_tried = rep.get("play_tried") or []
        if play_tried:
            site.additional["play_tried"] = play_tried
        play_candidates_all = rep.get("play_candidates_all") or []
        if play_candidates_all:
            # 完整线路池：所有线路 + 全部剧集原始引用（含相对 ID/加密串）。
            # 4K 探测优先读这个字段，不再依赖 play_lines 的单条 sample。
            site.additional["play_candidates_all"] = play_candidates_all
        play_lines = rep.get("play_lines") or []
        if play_lines:
            site.additional["play_lines"] = play_lines
        elif play_candidates_all:
            site.additional["play_lines"] = [
                {
                    "flag": ln.get("flag") or "线路",
                    "url": ln.get("url") or ln.get("ep_raw") or "",
                    "ep_raw": ln.get("ep_raw") or ln.get("url") or "",
                    "eps": ln.get("eps") or [],
                    "line_index": ln.get("line_index") or 0,
                }
                for ln in play_candidates_all if isinstance(ln, dict)
            ]
        elif play_url:
            site.additional["play_lines"] = [{"flag": "sample", "url": play_url}]
        if rep.get("sniff_required") and not play_url:
            # 真正的待解析/嗅探页优先用 play 返回的 page_url，不能拿 detail 的首集 URL 顶替。
            site.additional["sniff_url"] = play_page_url or (
                play_lines[0]["url"] if play_lines else "")
        site.additional["probe_layers"] = {"deep": "ok" if info["usable"] else grade.lower()}
        site.additional["probe_msg"] = (
            f"{info['sig']} level={level} grade={grade} tier={info['tier']}"
            + (" usable" if info["usable"] else "")
            + (" partial" if info["partial"] else "")
            + (f" degraded" if info["degraded"] else "")
            + (f" nt={','.join(info['not_tested'])}" if info["not_tested"] else "")
            + (f" | {load_err[:200]}" if load_err else "")
            + (f" | {extra_msg}" if extra_msg else "")
        )
        if total_ms:
            site.additional["latency"] = round(total_ms / 1000.0, 3)
        return grade

    # ---------------- 主流程 ----------------
    def run(self, item_list: List[Any]) -> List[Any]:
        asset_store.ensure_dir(SPIDER_PY_CACHE_ROOT)
        # py cache 跨轮复用：文件名带 URL 指纹，24h 内同 URL 不再重复下载；
        # 只清超过 PY_CACHE_TTL_DAYS 的旧文件（原来每轮 _clear_cache_dir 全清，
        # 等于每轮把几百个 py 重新拉一遍，是 GitHub raw 503 的直接放大器）
        _prune_cache_dir(SPIDER_PY_CACHE_ROOT, PY_CACHE_TTL_DAYS)
        # js 驱动跨轮复用：不再每轮清空（drpy2.min.js 这类公共驱动一轮会被上百个站点引用，
        # 清空 = 每站各下一次）。只清过期文件，同名同大小由 asset_store.download_file 直接复用。
        asset_store.ensure_dir(SPIDER_JS_CACHE_ROOT)
        _prune_cache_dir(SPIDER_JS_CACHE_ROOT)
        asset_store.ensure_dir(SPIDER_JS_EXT_ROOT)
        # py 爬虫运行时缓存目录（output/cache/spider_py_work）：先建好，探测结束清空
        asset_store.ensure_dir(PY_RUNTIME_CACHE_DIR)
        download_helper.reset_stats()

        out: List[Optional[Any]] = [None] * len(item_list)
        tasks: List[Tuple[int, CspSite, dict, str, bool, str]] = []
        total = len(item_list)
        prep_lock = threading.Lock()
        prog = {"done": 0, "dl": 0, "reuse": 0, "fail": 0, "skip": 0,
                "pass_through": 0, "skip_local": 0, "skip_disabled": 0,
                "skip_js": 0, "skip_py": 0}

        def _bump(main_key: str, log_msg: str = "", sub_key: Any = "") -> None:
            """推进准备进度：完成一个站点计数；下载/复用/失败逐条打日志；每 25 个心跳一次。"""
            with prep_lock:
                prog["done"] += 1
                prog[main_key] = prog.get(main_key, 0) + 1
                sub_keys = (sub_key,) if isinstance(sub_key, str) else tuple(sub_key or ())
                for key in sub_keys:
                    if key:
                        prog[key] = prog.get(key, 0) + 1
                done = prog["done"]
                snap = dict(prog)
            if log_msg:
                log_info(f"[ScriptProbe] [{done}/{total}] {log_msg}")
            if done % 25 == 0 or done == total:
                log_info(f"[ScriptProbe] 准备进度 {done}/{total}：下载={snap['dl']} 复用={snap['reuse']} "
                         f"失败={snap['fail']} 本地/透传/跳过={snap['skip']}")

        def _size_kb(path: str) -> str:
            try:
                return f"{os.path.getsize(path) / 1024:.1f}KB"
            except OSError:
                return "?"

        def _prepare_inner(idx: int, item: Any) -> Optional[Tuple[int, CspSite, dict, str, bool, str]]:
            if not isinstance(item, CspSite):
                out[idx] = item
                _bump("skip", "", "pass_through")
                return None
            kind = self._kind(item)
            if kind is None:
                # 非脚本源（csp_jar 等）：透传，不参与脚本测活
                out[idx] = item
                _bump("skip", "", "pass_through")
                return None

            item.additional["probe_status"] = "error"
            item.additional["probe_level"] = 0
            item.additional["probe_kind"] = kind

            if kind == "js" and not self.enable_js:
                item.additional["probe_status"] = "skip"
                item.additional["probe_msg"] = "js 运行时未启用(spider_probe.enable_js=false)"
                # "没测"不等于"不能用"：去掉 probe_level，导出层按缺省放行，绝不因开关关闭而删站
                item.additional.pop("probe_level", None)
                out[idx] = item
                _bump("skip", "", ("skip_js", "skip_disabled"))
                return None

            if kind == "py" and not self.enable_py:
                item.additional["probe_status"] = "skip"
                item.additional["probe_msg"] = "py 运行时未启用(spider_probe.enable_py=false)"
                item.additional.pop("probe_level", None)
                out[idx] = item
                _bump("skip", "", ("skip_py", "skip_disabled"))
                return None

            api = (item.api or "").strip()
            local_path = ""
            from_cache = False   # 只有"下载到 cache"的脚本才需要落盘搬家

            if kind == "py" and api.lower().startswith(("http://", "https://")):
                t0 = time.perf_counter()
                log_info(f"[ScriptProbe] ⬇下载中 key={item.key} kind=py url={api[:70]}{'...' if len(api) > 70 else ''}")
                with self._url_lock(api):
                    local_path, msg, tb = _download_py_file(api, item.key)
                cost = time.perf_counter() - t0
                if not local_path:
                    item.additional["probe_status"] = "file_not_found" if "404" in (msg or "") else "file_download_fail"
                    item.additional["probe_msg"] = msg
                    item.additional["probe_traceback"] = tb
                    out[idx] = item
                    reason = (msg or "").split("|")[-1].strip() or (msg or "")
                    _bump("fail", f"❌ {item.key} py 下载失败({cost:.1f}s) {reason[:80]}")
                    return None
                from_cache = True
                if "♻" in msg:
                    _bump("reuse", f"♻ {item.key} py 复用缓存 {_size_kb(local_path)}")
                else:
                    _bump("dl", f"✅ {item.key} py 已下载 {_size_kb(local_path)} ({cost:.1f}s)")
            elif kind == "py":
                if not os.path.isfile(api):
                    item.additional["probe_status"] = "skip"
                    item.additional["probe_msg"] = f"本地py不存在: {api}"
                    item.additional.pop("probe_level", None)
                    out[idx] = item
                    _bump("skip", f"· {item.key} 本地py不存在，跳过", "skip_local")
                    return None
                local_path = api
                _bump("skip", "", "skip_local")
            elif kind == "js" and asset_store.is_http(api):
                # cache 名只跟 URL 走（不掺站点 key）：drpy2.min.js 这类驱动被上百个站点共用时，
                # 本轮只下一次、跨轮 TTL 内不再下载；落盘用 copy（cache 保留）。
                base = asset_store.filename_of(api, f"{item.key}.js")
                cache_file = os.path.join(
                    SPIDER_JS_CACHE_ROOT, f"{download_helper.url_fingerprint(api)}_{base}")
                t0 = time.perf_counter()

                def _cache_ok(path: str) -> bool:
                    """缓存快路径也要过内容校验。

                    2026-12 现场：上游把 drpy2.min.js 换成了 m3u8 播放列表，
                    旧版本只看 mtime 就复用缓存，坏内容被反复加载，
                    最终报成 `Private field '#EXTM3U' must be declared...`。
                    """
                    if not download_helper.is_fresh(cache_file, JS_CACHE_TTL_DAYS * 86400):
                        return False
                    if asset_store.file_looks_like_js(path):
                        return True
                    try:
                        os.remove(path)
                        log_warn(f"[ScriptProbe] {item.key} js 缓存不是 JS（形态不符），已删除待重下: "
                                 f"{os.path.basename(path)}")
                    except OSError:
                        pass
                    return False

                if _cache_ok(cache_file):
                    local_path, msg, tb = cache_file, f"♻复用js cache: {os.path.basename(cache_file)}", ""
                    _bump("reuse", f"♻ {item.key} js 复用缓存 {_size_kb(cache_file)}")
                else:
                    with self._url_lock(api):
                        # 锁内再查一次：同 URL 的并发站点在等锁期间可能已被别的站点下好
                        if _cache_ok(cache_file):
                            local_path, msg, tb = cache_file, f"♻复用js cache: {os.path.basename(cache_file)}", ""
                            _bump("reuse", f"♻ {item.key} js 复用缓存 {_size_kb(cache_file)}")
                        else:
                            log_info(f"[ScriptProbe] ⬇下载中 key={item.key} kind=js url={api[:70]}{'...' if len(api) > 70 else ''}")
                            local_path, msg, tb = asset_store.download_file(
                                api, SPIDER_JS_CACHE_ROOT,
                                filename=os.path.basename(cache_file),
                                timeout=15,
                                reuse_ttl=JS_CACHE_TTL_DAYS * 86400,
                                validator=lambda t: (
                                    (True, "js") if not asset_store.js_content_problem(t)
                                    else (False, asset_store.js_content_problem(t))
                                ),
                                mirrors=True,
                            )
                            cost = time.perf_counter() - t0
                            if local_path:
                                if "♻" in msg:
                                    _bump("reuse", f"♻ {item.key} js 复用缓存 {_size_kb(local_path)}")
                                elif "镜像" in msg:
                                    _bump("dl", f"🔁 {item.key} js 主地址失效，镜像命中 {_size_kb(local_path)}")
                                else:
                                    _bump("dl", f"✅ {item.key} js 已下载 {_size_kb(local_path)} ({cost:.1f}s)")
                # 驱动地址返回的不是 JS：若是 drpy2 且配了备用驱动，换一份已知可用的驱动再试。
                # 只替换"驱动本体"，站点 ext 规则不动，命中与否都写进 probe_msg，便于复核。
                if (not local_path) and self.drpy2_fallback and "内容形态不符" in (msg or "") \
                        and "drpy2" in os.path.basename(cache_file).lower():
                    log_warn(f"[ScriptProbe] {item.key} drpy2 主地址不是 JS，改用备用驱动 "
                             f"{self.drpy2_fallback[:80]}")
                    fb_name = f"fallback_{download_helper.url_fingerprint(self.drpy2_fallback)}_" \
                              f"{asset_store.filename_of(self.drpy2_fallback, 'drpy2.min.js')}"
                    fb_path, fb_msg, fb_tb = asset_store.download_file(
                        self.drpy2_fallback, SPIDER_JS_CACHE_ROOT,
                        filename=fb_name, timeout=15,
                        reuse_ttl=JS_CACHE_TTL_DAYS * 86400,
                        validator=lambda t: (
                            (True, "js") if not asset_store.js_content_problem(t)
                            else (False, asset_store.js_content_problem(t))
                        ),
                        mirrors=True,
                    )
                    if fb_path:
                        local_path, msg, tb = fb_path, f"✅备用驱动 {self.drpy2_fallback[:80]}", fb_tb
                        item.additional["probe_driver_fallback"] = self.drpy2_fallback[:200]
                        _bump("dl", f"🔁 {item.key} drpy2 用备用驱动 {_size_kb(fb_path)}")

                if not local_path:
                    if "内容形态不符" in (msg or ""):
                        # 驱动地址还能访问，但返回的不是 JS（m3u8/HTML/JSON）。
                        # 单列状态，避免和"文件没了/网络失败"混成一个 file_download_fail。
                        item.additional["probe_status"] = "driver_not_js"
                        item.additional["probe_driver_not_js"] = True
                        # 这是"已确认不可用"，不是"没测"：必须落 probe_level=0，
                        # 否则导出层按"缺 level 就放行"会把这批死源原样导出。
                        item.additional["probe_level"] = 0
                        item.additional["probe_grade"] = "D"
                        item.additional["probe_tier"] = "failed"
                    else:
                        item.additional["probe_status"] = (
                            "file_not_found" if "404" in (msg or "") else "file_download_fail")
                    item.additional["probe_msg"] = msg
                    item.additional["probe_traceback"] = tb
                    out[idx] = item
                    _bump("fail", f"❌ {item.key} js 下载失败 {msg}")
                    return None
                from_cache = True
            elif kind == "js":
                if not os.path.isfile(api):
                    item.additional["probe_status"] = "skip"
                    item.additional["probe_msg"] = f"本地js不存在: {api}"
                    item.additional.pop("probe_level", None)
                    out[idx] = item
                    _bump("skip", f"· {item.key} 本地js不存在，跳过", "skip_local")
                    return None
                local_path = api
                _bump("skip", "", "skip_local")

            # drpy2 的 ESM 驱动会 import 同目录的兄弟依赖（drpy-core-lite.min.js / 模板.js /
            # cheerio.min.js ...）。TVBox 客户端是把整个 lib 目录都装在本地，而订阅只给驱动 URL；
            # 只下驱动本体 → 远程预取一旦被限流就 init 崩，站点被误判。这里按驱动里的相对
            # import 把兄弟文件下到**同一缓存目录**，版本与驱动天然匹配；失败也不影响主流程
            # （runner 还有内置 lib 兜底）。
            if kind == "js" and asset_store.is_http(api):
                try:
                    siblings = asset_store.fetch_sibling_js(local_path, api)
                    if siblings:
                        item.additional["probe_js_siblings"] = siblings
                        _bump("dl", f"➕ {item.key} 兄弟依赖 {len(siblings)} 个")
                except Exception as exc:  # noqa: BLE001 - 兄弟依赖失败不阻断
                    log_warn(f"[ScriptProbe] {item.key} 兄弟依赖下载异常: "
                             f"{type(exc).__name__}: {exc}")

            return (idx, item, self._to_site_dict(item, local_path), local_path, from_cache, kind)

        def _prepare(idx: int, item: Any):
            try:
                return _prepare_inner(idx, item)
            except Exception as e:  # noqa: BLE001
                log_warn(f"[ScriptProbe] {getattr(item, 'key', '?')} 准备阶段异常: {type(e).__name__}: {e}")
                item.additional["probe_status"] = "error"
                item.additional.pop("probe_level", None)
                item.additional["probe_msg"] = f"准备阶段异常: {type(e).__name__}: {e}"
                out[idx] = item
                _bump("fail", f"❌ {getattr(item, 'key', '?')} 准备阶段异常")
                return None

        # 下载并发单独限 4（真正的 host 限流在 download_helper 里：raw=2），
        # 这样 py/js 下载不会因为串行而看起来"卡住"，也不会把 raw 打到 503
        prep_workers = max(2, min(4, self.workers))
        log_info(f"[ScriptProbe] 开始准备脚本源：共 {total} 个站点，"
                 f"下载并发={prep_workers}（host 限流 raw=2），逐条打印进度")
        if total:
            with ThreadPoolExecutor(max_workers=prep_workers) as prep_ex:
                for t in prep_ex.map(lambda p: _prepare(*p), list(enumerate(item_list))):
                    if t:
                        tasks.append(t)

        log_info(f"[ScriptProbe] 准备完成：下载={prog['dl']} 复用={prog['reuse']} 失败={prog['fail']} "
                 f"透传={prog['pass_through']} 本地={prog['skip_local']} "
                 f"开关跳过={prog['skip_disabled']}（js={prog['skip_js']} py={prog['skip_py']}）")
        log_info(f"[ScriptProbe] 待真测活={len(tasks)}（js跳过={prog['skip_js']} py跳过={prog['skip_py']}），"
                 f"并发={self.workers}，单源超时={self.exec_timeout}s，搜索级={self.do_search}")

        # ---- 源级去重：同一份驱动内容 + 同一份 ext 规则只真测活一次 ----
        # 443 个站点共用 b3b92c04_drpy2.js，但每个站的 ext 规则不同 → 按 (驱动 sha, ext) 归组；
        # 同组站点行为完全一致，探测结论直接克隆，key/name 仍各自保留。
        alias_map: Dict[int, List[int]] = {}
        rep_tasks = tasks
        if self.source_dedupe and tasks:
            groups: Dict[str, Tuple[int, Any]] = {}
            alias_rep: Dict[int, int] = {}
            rep_tasks = []
            for t in tasks:
                gkey = self._source_key(t)
                hit = groups.get(gkey)
                if hit is None:
                    groups[gkey] = (t[0], t[1])
                    rep_tasks.append(t)
                else:
                    alias_rep[t[0]] = hit[0]
            for aidx, ridx in alias_rep.items():
                alias_map.setdefault(ridx, []).append(aidx)
            log_info(f"[ScriptProbe] 源级去重：{len(tasks)} 站 → {len(rep_tasks)} 个唯一源"
                     f"（合并 {len(alias_rep)} 站，按驱动 sha + ext 规则归组）")

        def _fanout(rep_idx: int, rep_site: Any) -> None:
            """把代表站的探测结论克隆给同源站点（只复制 additional，展示字段各自保留）。"""
            for aidx in alias_map.get(rep_idx, ()):
                alias = item_list[aidx]
                if not isinstance(alias, CspSite):
                    continue
                src_add = getattr(rep_site, "additional", None)
                if isinstance(src_add, dict):
                    alias.additional.update(copy.deepcopy(src_add))
                    alias.additional["probe_shared"] = True
                    alias.additional["probe_shared_from"] = str(getattr(rep_site, "key", "") or "")
                    out[aidx] = alias


        def _is_slow(t) -> bool:
            """上一轮超时/接近超时的源单独跑，避免拖长整批。"""
            site = t[1]
            extra = getattr(site, "additional", None) or {}
            if str(extra.get("probe_status") or "") in ("timeout", "timeout_partial"):
                return True
            try:
                prev = float(extra.get("latency") or 0)
            except (TypeError, ValueError):
                prev = 0.0
            return prev > max(5.0, self.exec_timeout * 0.6)

        def _job(chunk):
            """跑一批：批内逐站回传；超时/未开始的站用单站进程补一次（含低配复测）。"""
            if self._budget_over():
                return [(t[0], t[1], None, "budget_skipped", t[3], t[4], t[5]) for t in chunk]
            pos_map = {i: t for i, t in enumerate(chunk)}
            reps = self._run_chunk([(i, t[2]) for i, t in enumerate(chunk)])
            out_rows = []
            for i, t in pos_map.items():
                idx, site, sd, local_path, from_cache, kind = t
                rep, msg = reps.get(i, (None, "batch_missing"))
                if rep is None:
                    site_key = getattr(site, "key", "")
                    if "batch_not_started" in (msg or ""):
                        # 同批有源把子进程拖死，本条根本没跑过：单站补跑（不算复测）
                        log_warn(f"[ScriptProbe] {site_key} 因同批卡死未执行，改单站补跑")
                        rep, msg = self._run_one(sd)
                    elif (self.retry_on_timeout and self.retry_timeout > self.exec_timeout
                            and "timeout" in (msg or "")):
                        log_warn(f"[ScriptProbe] {site_key} 批次内超时，"
                                 f"按低配模式用 {self.retry_timeout}s 单站复测一次")
                        rep, msg = self._run_one(sd, timeout=self.retry_timeout)
                    else:
                        rep, msg = self._run_one(sd)
                out_rows.append((idx, site, rep, msg, local_path, from_cache, kind))
            return out_rows

        tested_ids: set = set()
        if tasks:
            done = 0
            ok_cnt = fail_cnt = 0
            probe_t0 = time.perf_counter()
            # 分组：慢源/上轮超时源各自单站，其余按 batch_size 打包（只打包代表站）
            slow = [t for t in rep_tasks if _is_slow(t)]
            fast = [t for t in rep_tasks if not _is_slow(t)]
            # 同驱动批处理：把驱动文件 sha 相同的站点排在一起，再按 batch_size 打包。
            # 一个子进程连续跑同驱动站点时，runner 的 libcache/驱动本地缓存已经热了，
            # Node 模块解析不必每个站重走一遍（跨进程仍各自加载，见文档说明）。
            drv_groups: Dict[str, list] = {}
            for t in fast:
                dkey = self._file_sha(t[3]) or f"path:{t[3]}"
                drv_groups.setdefault(dkey, []).append(t)
            fast = [t for group in drv_groups.values() for t in group]
            chunks: list[list] = [[t] for t in slow]
            if self.batch_size > 1:
                for i in range(0, len(fast), self.batch_size):
                    chunks.append(fast[i:i + self.batch_size])
            else:
                chunks.extend([[t] for t in fast])
            log_info(f"[ScriptProbe] 真测活分片：{len(rep_tasks)} 个唯一源 → {len(chunks)} 个子进程"
                     f"（批量={self.batch_size}，单站慢源={len(slow)}，同驱动组={len(drv_groups)}），"
                     f"并发={self.workers}")
            with ThreadPoolExecutor(max_workers=self.workers) as ex:
                futures = [ex.submit(_job, c) for c in chunks]
                for fut in as_completed(futures):
                    try:
                        rows = fut.result()
                    except Exception as e:  # noqa: BLE001
                        log_warn(f"[ScriptProbe] 探测任务异常: {type(e).__name__}: {e}")
                        fail_cnt += 1
                        continue
                    for (idx, site, rep, msg, local_path, from_cache, kind) in rows:
                        done += 1
                        if rep is None and "budget_skipped" in (msg or ""):
                            site.additional["probe_status"] = "budget_skipped"
                            site.additional["probe_msg"] = "阶段预算到点，未派发"
                            site.additional["budget_skipped"] = True
                            tested_ids.add(id(site))
                            out[idx] = site
                            continue
                        if rep is None:
                            fail_cnt += 1
                            is_timeout = "timeout" in (msg or "")
                            site.additional["probe_status"] = "timeout" if is_timeout else "error"
                            site.additional["probe_msg"] = msg
                            site.additional["probe_grade"] = "D"
                            site.additional["probe_steps"] = {}
                            site.additional["probe_kind"] = kind
                            tested_ids.add(id(site))
                            log_warn(f"[ScriptProbe] {site.key} 失败: {msg}")
                            out[idx] = site
                            _fanout(idx, site)
                            continue
                        ok_cnt += 1

                        tested_ids.add(id(site))
                        grade = self._mark(site, rep, msg, kind)

                        # 落盘：py → output/spider/py（仅通过），js → output/spider/js（下载成功即落盘）
                        # js 落盘与判定解耦：drpy 这类站点 api 是"驱动"、ext 才是真正的规则脚本，
                        # 桌面引擎对它只有结构级能力，若按 grade 卡落盘，js 目录会长期空空如也。
                        if from_cache and local_path and os.path.isfile(local_path):
                            if kind == "js":
                                final, _reused = asset_store.store_asset(
                                    local_path, SPIDER_JS_ROOT,
                                    (getattr(site, "api", "") or "").strip(),
                                    getattr(site, "name", "") or site.key, ".js",
                                    meta=site.additional,
                                )
                                if final:
                                    site.additional["js_path"] = final
                            elif grade in GOOD_GRADES:
                                # 复制/复用而非移动：cache 保留，24h 内同 URL 下一轮免下载
                                final, _reused = asset_store.store_asset(
                                    local_path, SPIDER_PY_FINAL_ROOT,
                                    (getattr(site, "api", "") or "").strip(),
                                    getattr(site, "name", "") or site.key, ".py",
                                    meta=site.additional,
                                )
                                if final:
                                    site.additional["py_path"] = final
                                else:
                                    log_warn(f"[ScriptProbe] 落盘失败 {local_path} -> {SPIDER_PY_FINAL_ROOT}")

                        # js 的 ext 附属文件同样不受 grade 限制：ext 里可能就是真正的规则/配置
                        if kind == "js":
                            links = asset_store.split_links(getattr(site, "ext", ""))
                            http_links = [u for u in links if asset_store.is_http(u)]
                            ext_files = asset_store.download_ext_files(
                                getattr(site, "ext", ""), SPIDER_JS_EXT_ROOT, (), timeout=15,
                                site_name=getattr(site, "name", "") or site.key,
                            )
                            site.additional["probe_ext"] = ext_files
                            site.additional["probe_ext_status"] = (
                                "none" if not http_links else
                                ("ok" if any(f.get("ok") for f in ext_files) else "fail")
                            )
                            # 爬虫类型打标：drpy2 模板源只有 TVBox 系能跑，catvod 原生
                            # JS Spider 才是两个系列共通的（导出分级依赖这个标记）。
                            try:
                                flavor = js_flavor.classify_js_file(local_path)
                                js_flavor.apply_marks(site, flavor)
                                site.additional["js_cache"] = local_path
                            except Exception as exc:  # noqa: BLE001 - 打标失败不影响探测结论
                                log_warn(f"[ScriptProbe] {site.key} 爬虫类型打标失败: "
                                         f"{type(exc).__name__}: {exc}")

                        log_info(f"[ScriptProbe] {site.key} {site.additional['probe_msg']}")
                        out[idx] = site
                        _fanout(idx, site)
                        if done % 20 == 0 or done == len(rep_tasks):
                            log_info(f"[ScriptProbe] 探测进度 {done}/{len(rep_tasks)}：完成={ok_cnt} 失败={fail_cnt} "
                                     f"耗时={time.perf_counter() - probe_t0:.1f}s")

        # 兜底：代表站异常没回来时，别名站点至少继承失败态，不能留空
        for ridx, aliases in alias_map.items():
            if out[ridx] is None:
                continue
            for aidx in aliases:
                if out[aidx] is None:
                    alias = item_list[aidx]
                    if isinstance(alias, CspSite) and isinstance(
                            getattr(out[ridx], "additional", None), dict):
                        alias.additional.update(copy.deepcopy(out[ridx].additional))
                        alias.additional["probe_shared"] = True
                        out[aidx] = alias

        result = [x for x in out if x is not None]
        stat = {"A": 0, "B": 0, "C": 0, "D": 0}
        tested_stat = {"A": 0, "B": 0, "C": 0, "D": 0}
        pass_stat = {"A": 0, "B": 0, "C": 0, "D": 0}
        usable = degraded = 0
        tested_usable = 0
        for x in result:
            add = getattr(x, "additional", {}) or {}
            g = add.get("probe_grade")
            tested = id(x) in tested_ids
            if g in stat:
                stat[g] += 1
                (tested_stat if tested else pass_stat)[g] += 1
            if add.get("probe_usable"):
                usable += 1
                if tested:
                    tested_usable += 1
                if add.get("probe_degraded"):
                    degraded += 1
        log_info(f"[ScriptProbe] 完成：输入={len(item_list)} 输出={len(result)} "
                 f"合计 A={stat['A']} B={stat['B']} C={stat['C']} D={stat['D']} 可用={usable}")
        log_info(f"[ScriptProbe] 本轮真测活={len(tested_ids)} "
                 f"A={tested_stat['A']} B={tested_stat['B']} C={tested_stat['C']} D={tested_stat['D']} "
                 f"可用={tested_usable}；透传/缓存/跳过={len(result) - len(tested_ids)} "
                 f"A={pass_stat['A']} B={pass_stat['B']} C={pass_stat['C']} D={pass_stat['D']}")
        log_info(f"[ScriptProbe] 下载统计：{download_helper.stats_line()}")

        # 收尾：清空 py 爬虫运行时缓存目录 output/cache/spider_py_work（目录保留）
        clean_spider_runtime_cache()
        return result
