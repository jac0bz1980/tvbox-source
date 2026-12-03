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
    probe_report     完整 SiteReport（dict，便于排查）
    probe_level      0..730（U*100+B*10，见 score.py）
    probe_status     ok / a|b|c|d / file_download_fail / timeout / skip / error
    probe_msg        一行摘要
    probe_traceback  下载/加载异常堆栈
"""
from __future__ import annotations

import contextlib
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
from script.service.probe import asset_store, download_helper, score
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


class ScriptProbe(BaseProbe):
    """py / js 脚本源真测活探针（打标，不剔除）。"""

    def __init__(self, exec_timeout: int = 30, workers: int = 4,
                 do_search: bool = True, search_word: str = "爱",
                 search_words: Optional[list[str]] = None,
                 enable_py: bool = True, enable_js: bool = False,
                 parser_resolver=None, retry_on_timeout: bool = True,
                 retry_timeout: int = 90):
        self.exec_timeout = exec_timeout
        self.workers = max(1, workers)
        self.do_search = do_search
        self.search_word = search_word
        self.search_words = [str(w).strip() for w in (search_words or []) if str(w).strip()]
        self.enable_py = enable_py
        self.enable_js = enable_js
        self.parser_resolver = parser_resolver
        # 低配机 CPU 排队会把正常源顶到超时；超时源单独用更长预算复测一次，
        # 只重试 timeout，不给 404/语法错误等永久失败浪费第二次。
        self.retry_on_timeout = bool(retry_on_timeout)
        self.retry_timeout = max(int(exec_timeout), int(retry_timeout or exec_timeout))
        # 同 URL 本轮只下一次（drpy2.min.js 这类驱动被上百站点共用，并发准备时会重复请求）
        self._dl_locks: Dict[str, threading.Lock] = {}
        self._dl_lock_guard = threading.Lock()

    def _url_lock(self, url: str) -> threading.Lock:
        with self._dl_lock_guard:
            lk = self._dl_locks.get(url)
            if lk is None:
                lk = threading.Lock()
                self._dl_locks[url] = lk
            return lk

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
        return {
            "key": site.key,
            "name": site.name or site.key,
            "type": 3,
            "api": api,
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
        play_url = rep.get("play_url") or ""
        play_page_url = rep.get("play_page_url") or ""
        play_mode = rep.get("play_mode") or ""
        play_parser = rep.get("play_parser") or ""
        parser_resolved = False
        # 子进程里没有解析器对象；官方平台页在父进程补一次“按 parses.flag 调解析器”。
        if not play_url and play_page_url and self.parser_resolver is not None:
            got = self.parser_resolver.resolve_any(play_page_url, timeout=self.exec_timeout)
            if got.get("ok") and got.get("url"):
                play_url = got["url"]
                play_mode = "official_parser"
                play_parser = got.get("parser", "")
                parser_resolved = True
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
        load_err = rep.get("load_error") or ""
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
                if download_helper.is_fresh(cache_file, JS_CACHE_TTL_DAYS * 86400):
                    local_path, msg, tb = cache_file, f"♻复用js cache: {os.path.basename(cache_file)}", ""
                    _bump("reuse", f"♻ {item.key} js 复用缓存 {_size_kb(cache_file)}")
                else:
                    with self._url_lock(api):
                        # 锁内再查一次：同 URL 的并发站点在等锁期间可能已被别的站点下好
                        if download_helper.is_fresh(cache_file, JS_CACHE_TTL_DAYS * 86400):
                            local_path, msg, tb = cache_file, f"♻复用js cache: {os.path.basename(cache_file)}", ""
                            _bump("reuse", f"♻ {item.key} js 复用缓存 {_size_kb(cache_file)}")
                        else:
                            log_info(f"[ScriptProbe] ⬇下载中 key={item.key} kind=js url={api[:70]}{'...' if len(api) > 70 else ''}")
                            local_path, msg, tb = asset_store.download_file(
                                api, SPIDER_JS_CACHE_ROOT,
                                filename=os.path.basename(cache_file),
                                timeout=15,
                                reuse_ttl=JS_CACHE_TTL_DAYS * 86400,
                            )
                            cost = time.perf_counter() - t0
                            if local_path:
                                if "♻" in msg:
                                    _bump("reuse", f"♻ {item.key} js 复用缓存 {_size_kb(local_path)}")
                                else:
                                    _bump("dl", f"✅ {item.key} js 已下载 {_size_kb(local_path)} ({cost:.1f}s)")
                if not local_path:
                    item.additional["probe_status"] = "file_not_found" if "404" in (msg or "") else "file_download_fail"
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

        def _job(t: Tuple[int, CspSite, dict, str, bool, str]):
            idx, site, sd, local_path, from_cache, kind = t
            rep, msg = self._run_with_retry(getattr(site, "key", ""), sd)
            return idx, site, rep, msg, local_path, from_cache, kind

        tested_ids: set = set()
        if tasks:
            done = 0
            ok_cnt = fail_cnt = 0
            probe_t0 = time.perf_counter()
            with ThreadPoolExecutor(max_workers=self.workers) as ex:
                futures = [ex.submit(_job, t) for t in tasks]
                for fut in as_completed(futures):
                    done += 1
                    try:
                        idx, site, rep, msg, local_path, from_cache, kind = fut.result()
                    except Exception as e:  # noqa: BLE001
                        log_warn(f"[ScriptProbe] 探测任务异常: {type(e).__name__}: {e}")
                        fail_cnt += 1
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
                        continue
                    ok_cnt += 1

                    tested_ids.add(id(site))
                    grade = self._mark(site, rep, msg, kind)

                    # 落盘：py → output/spider/py（仅通过），js → output/spider/js（下载成功即落盘）
                    # js 落盘与判定解耦：drpy 这类站点 api 是"驱动"、ext 才是真正的规则脚本，
                    # 桌面引擎对它只有结构级能力，若按 grade 卡落盘，js 目录会长期空空如也。
                    if from_cache and local_path and os.path.isfile(local_path):
                        if kind == "js":
                            final = asset_store.copy_to_final(
                                local_path, SPIDER_JS_ROOT,
                                asset_store.filename_of(
                                    (getattr(site, "api", "") or "").strip(), os.path.basename(local_path)),
                            )
                            if final:
                                site.additional["js_path"] = final
                        elif grade in GOOD_GRADES:
                            # 复制而非移动：cache 保留，24h 内同 URL 下一轮免下载
                            final = asset_store.copy_to_final(
                                local_path, SPIDER_PY_FINAL_ROOT, os.path.basename(local_path))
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
                        )
                        site.additional["probe_ext"] = ext_files
                        site.additional["probe_ext_status"] = (
                            "none" if not http_links else
                            ("ok" if any(f.get("ok") for f in ext_files) else "fail")
                        )

                    log_info(f"[ScriptProbe] {site.key} {site.additional['probe_msg']}")
                    out[idx] = site
                    if done % 20 == 0 or done == len(tasks):
                        log_info(f"[ScriptProbe] 探测进度 {done}/{len(tasks)}：完成={ok_cnt} 失败={fail_cnt} "
                                 f"耗时={time.perf_counter() - probe_t0:.1f}s")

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
