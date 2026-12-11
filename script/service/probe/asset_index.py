"""
script/service/probe/asset_index.py

内容寻址的本地资源索引（第四十三批）。

解决的问题：jar / js / py / ext 里大量地址指向**同一份字节**，但 URL 不同
（raw 与 gh-proxy 镜像）、或 URL 相同而站名不同（114影视/114短剧共用 xcz.jar），
旧逻辑按 URL 命名落盘，于是同一内容被下载、落盘很多份。

索引口径：
- 唯一身份 = 文件内容的 sha256；
- 一个 sha256 只对应一个正式文件（`<sha256前8位>_<首个站名拼音>.<ext>`）；
- 记录 `urls`（这个内容见过的所有地址，含 `;md5;` 前的净地址）与 `sites`（引用它的站点）；
- 下载前可用 `;md5;` 或 URL 直接命中已有文件，省掉网络请求；
- 导出阶段按 JSON 实际引用做引用计数，连续 N 轮未被引用才删除（避免误删别的任务仍在用的文件）。

索引文件：`output/spider/index/assets.json`，路径都相对于 `output/`，方便整目录搬家。
并发：探针有子进程，所有"读-改-写"都套一层跨进程的文件锁（O_EXCL 锁文件）。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from typing import Dict, List, Optional, Set, Tuple
from urllib.parse import urlparse

from script.utils.log_helper import log_info, log_warn

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "../../../"))
OUTPUT_ROOT = os.path.join(BASE_DIR, "output")
INDEX_DIR = os.path.join(OUTPUT_ROOT, "spider", "index")
INDEX_FILE = os.path.join(INDEX_DIR, "assets.json")
LOCK_FILE = INDEX_FILE + ".lock"
LOCK_TIMEOUT = 20.0

_MD5_TAIL_RE = re.compile(r";md5;([0-9a-fA-F]{32})$")
_STATE_VERSION = 1

_thread_lock = threading.RLock()
_state: Dict[str, dict] = {}
_stamp: Tuple[float, int] = (0.0, 0)
_rebuilt = False


# --------------------------------------------------------------------------- #
# 基础工具
# --------------------------------------------------------------------------- #
def split_url_md5(raw: str) -> Tuple[str, str]:
    """拆出 `url;md5;xxx` 里的净 URL 与上游 md5（无则返回空串）。"""
    text = str(raw or "").strip()
    m = _MD5_TAIL_RE.search(text)
    if not m:
        return text, ""
    return text[:m.start()].strip(), m.group(1).lower()


def normalize_url(url: str) -> str:
    """判重用的 URL 归一化：去 `;md5;` 尾、去 query/fragment、host 小写。"""
    raw, _md5 = split_url_md5(url)
    if not raw:
        return ""
    try:
        p = urlparse(raw)
    except ValueError:
        return raw.split("?")[0].strip()
    if not p.scheme:
        return raw.split("?")[0].strip()
    host = (p.hostname or "").lower()
    port = f":{p.port}" if p.port else ""
    return f"{p.scheme.lower()}://{host}{port}{p.path}"


def filename_ext(url: str, ext_hint: str = "") -> str:
    """URL 后缀优先，取不到用 ext_hint；只接受 `.abc` 形态。"""
    ext = os.path.splitext(urlparse(str(url or "")).path)[1].lower()
    if re.match(r"^\.[A-Za-z0-9]{1,8}$", ext):
        return ext
    hint = str(ext_hint or "").strip().lower()
    if hint and not hint.startswith("."):
        hint = "." + hint
    return hint if re.match(r"^\.[A-Za-z0-9]{1,8}$", hint) else ""


def host_slug(url: str) -> str:
    try:
        host = urlparse(str(url or "")).hostname or ""
    except ValueError:
        host = ""
    return re.sub(r"[^A-Za-z0-9]+", "", host).lower()[:40]


def file_hashes(path: str) -> Tuple[str, str]:
    """一次读完同时算 sha256 与 md5（大 jar 也只读一遍）。返回 (sha256, md5)。"""
    sha = hashlib.sha256()
    md5 = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            sha.update(chunk)
            md5.update(chunk)
    return sha.hexdigest(), md5.hexdigest()


def _rel_to_output(path: str) -> str:
    """绝对路径 → 相对 output 的 posix 路径；不在 output 内则原样存绝对路径。"""
    abs_p = os.path.abspath(path)
    try:
        rel = os.path.relpath(abs_p, OUTPUT_ROOT)
    except ValueError:
        return abs_p
    if rel.startswith(".."):
        return abs_p
    return rel.replace(os.sep, "/")


def _abs_path(rel: str) -> str:
    if os.path.isabs(rel):
        return rel
    return os.path.join(OUTPUT_ROOT, *rel.split("/"))


# --------------------------------------------------------------------------- #
# 跨进程文件锁
# --------------------------------------------------------------------------- #
class _FileLock:
    """用 O_EXCL 锁文件做跨进程互斥；持锁超过 60s 视为残留自动接管。"""

    def __init__(self, path: str = LOCK_FILE, timeout: float = LOCK_TIMEOUT):
        self.path = path
        self.timeout = timeout
        self.fd: Optional[int] = None

    def __enter__(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        deadline = time.time() + self.timeout
        while True:
            try:
                self.fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(self.fd, str(os.getpid()).encode())
                return self
            except FileExistsError:
                try:
                    if time.time() - os.path.getmtime(self.path) > 60:
                        os.unlink(self.path)   # 上次异常退出留下的锁
                        continue
                except OSError:
                    pass
                if time.time() > deadline:
                    log_warn(f"[asset_index] 等锁超时({self.timeout}s)，跳过索引互斥继续执行")
                    return self
                time.sleep(0.05)

    def __exit__(self, *exc):
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None
        try:
            os.unlink(self.path)
        except OSError:
            pass
        return False


def sha_lock(sha256: str) -> "_FileLock":
    """同一内容（sha256 前8位）跨进程串行锁，避免并发各写一份。"""
    return _FileLock(f"{LOCK_FILE}.{str(sha256 or '')[:8]}", timeout=30)


def find_local_copy(final_dir: str, sha256: str, size: int = -1) -> str:
    """在 final_dir 里按 `<sha8>_` 前缀找同内容文件（索引没来得及登记时兜底）。"""
    prefix = str(sha256 or "")[:8].lower()
    if not prefix:
        return ""
    try:
        names = os.listdir(final_dir)
    except OSError:
        return ""
    for n in names:
        if not n.lower().startswith(prefix + "_"):
            continue
        p = os.path.join(final_dir, n)
        try:
            if size >= 0 and os.path.getsize(p) != size:
                continue
            if file_hashes(p)[0] == sha256:
                return p
        except OSError:
            continue
    return ""


def _rebuild_from_disk() -> None:
    """
    索引文件缺失时（例如 CI 每轮从仓库拉取代码、index 不入库），
    按 output/spider/{jar,js,py} 及其 ext 子目录里已有的资源文件重建索引，
    让跨轮内容去重仍然生效，而不必把索引本身提交进仓库。
    """
    global _rebuilt
    if _rebuilt:
        return
    _rebuilt = True
    dirs = [
        os.path.join(OUTPUT_ROOT, "spider", "jar"),
        os.path.join(OUTPUT_ROOT, "spider", "js"),
        os.path.join(OUTPUT_ROOT, "spider", "py"),
    ]
    seen = 0
    for d in dirs:
        if not os.path.isdir(d):
            continue
        for root_dir, _dirs, files in os.walk(d):
            if os.path.basename(root_dir) == "cache":
                _dirs[:] = []
                continue
            for name in files:
                if name.startswith(".") or name.endswith(".tmp"):
                    continue
                p = os.path.join(root_dir, name)
                try:
                    if os.path.getsize(p) <= 0:
                        continue
                    sha, md5_hex = file_hashes(p)
                except Exception:  # noqa: BLE001
                    continue
                rel = _rel_to_output(p)
                if not rel or not rel.startswith("spider/") or rel in _state["entries"]:
                    continue
                _state["entries"][sha] = {
                    "path": rel, "size": os.path.getsize(p),
                    "ext": os.path.splitext(name)[1].lower(),
                    "sha256": sha, "md5": md5_hex,
                    "urls": [], "sites": [],
                    "first_seen": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "last_ref": time.strftime("%Y-%m-%d"), "miss": 0,
                }
                _state["md5"][md5_hex] = sha
                seen += 1
    if seen:
        log_info(f"[asset_index] 索引缺失，按磁盘已有资源重建 {seen} 条")
        _save_locked()


# --------------------------------------------------------------------------- #
# 索引读写（调用方需已持锁，或走对外函数）
# --------------------------------------------------------------------------- #
def _empty_state() -> Dict[str, dict]:
    return {"version": _STATE_VERSION, "entries": {}, "md5": {}, "urls": {}}


def _load_locked() -> Dict[str, dict]:
    global _state, _stamp
    try:
        st = os.stat(INDEX_FILE)
        cur = (st.st_mtime, st.st_size)
    except OSError:
        cur = (0.0, 0)
    if _state and cur == _stamp:
        return _state
    if not os.path.isfile(INDEX_FILE):
        _state = _empty_state()
        _stamp = cur
        _rebuild_from_disk()
        return _state
    try:
        with open(INDEX_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict) or not isinstance(data.get("entries"), dict):
            raise ValueError("索引结构异常")
        data.setdefault("md5", {})
        data.setdefault("urls", {})
        data["version"] = _STATE_VERSION
        _state = data
    except Exception as e:  # noqa: BLE001
        log_warn(f"[asset_index] 读取索引失败，按空索引继续: {e}")
        _state = _empty_state()
    _stamp = cur
    return _state


def _save_locked() -> None:
    global _stamp
    if not _state:
        return
    try:
        os.makedirs(INDEX_DIR, exist_ok=True)
        tmp = INDEX_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_state, f, ensure_ascii=False)
        os.replace(tmp, INDEX_FILE)
        st = os.stat(INDEX_FILE)
        _stamp = (st.st_mtime, st.st_size)
    except Exception as e:  # noqa: BLE001
        log_warn(f"[asset_index] 写入索引失败（忽略）: {e}")


def _entry_path(entry: dict) -> str:
    return _abs_path(str(entry.get("path") or ""))


def _existing(entry: Optional[dict]) -> str:
    if not entry:
        return ""
    p = _entry_path(entry)
    return p if os.path.isfile(p) else ""


def _touch(entry: dict, url: str, site_name: str) -> None:
    nu = normalize_url(url)
    if nu:
        urls = entry.setdefault("urls", [])
        if nu not in urls and len(urls) < 20:
            urls.append(nu)
    name = str(site_name or "").strip()
    if name:
        sites = entry.setdefault("sites", [])
        if name not in sites and len(sites) < 50:
            sites.append(name)
    entry["last_ref"] = time.strftime("%Y-%m-%d")
    entry["miss"] = 0


# --------------------------------------------------------------------------- #
# 对外查询
# --------------------------------------------------------------------------- #
def lookup_sha(sha256: str) -> str:
    """按内容 sha256 找已存在的正式文件；没有返回空串。"""
    if not sha256:
        return ""
    with _thread_lock, _FileLock():
        st = _load_locked()
        return _existing(st["entries"].get(sha256))


def lookup_url(url: str) -> str:
    """按 URL（含不带 query 的归一化地址）找已有文件。"""
    nu = normalize_url(url)
    if not nu:
        return ""
    with _thread_lock, _FileLock():
        st = _load_locked()
        sha = st["urls"].get(nu)
        return _existing(st["entries"].get(sha)) if sha else ""


def lookup_md5(md5_hex: str) -> str:
    """按上游 `;md5;` 指纹找已有文件（下载前就能判重）。"""
    md5_hex = str(md5_hex or "").strip().lower()
    if not md5_hex:
        return ""
    with _thread_lock, _FileLock():
        st = _load_locked()
        sha = st["md5"].get(md5_hex)
        return _existing(st["entries"].get(sha)) if sha else ""


def touch(sha256: str, url: str = "", site_name: str = "") -> None:
    """给已注册内容补记一次引用（站点/URL 变化时用）。"""
    if not sha256:
        return
    with _thread_lock, _FileLock():
        st = _load_locked()
        entry = st["entries"].get(sha256)
        if not entry:
            return
        _touch(entry, url, site_name)
        nu = normalize_url(url)
        if nu:
            st["urls"][nu] = sha256
        _save_locked()


# --------------------------------------------------------------------------- #
# 注册
# --------------------------------------------------------------------------- #
def register_file(path: str, ext: str, sha256: str, md5_hex: str,
                  url: str = "", site_name: str = "") -> Tuple[str, bool]:
    """把已落盘的文件登记为"这个内容的唯一副本"。返回 (正式路径, 是否复用已有副本)。

    同内容已有副本时**不复制**，直接返回副本路径（调用方应把新下载的临时文件删掉）。
    """
    abs_p = os.path.abspath(path)
    sha256 = str(sha256 or "").strip()
    if not sha256 or not os.path.isfile(abs_p):
        return "", False
    with _thread_lock, _FileLock():
        st = _load_locked()
        hit = st["entries"].get(sha256)
        existing = _existing(hit) if hit else ""
        if existing:
            _touch(hit, url, site_name)
            nu = normalize_url(url)
            if nu:
                st["urls"][nu] = sha256
            if md5_hex:
                st["md5"].setdefault(md5_hex.lower(), sha256)
            _save_locked()
            return existing, True
        entry = {
            "path": _rel_to_output(abs_p),
            "size": os.path.getsize(abs_p),
            "ext": os.path.splitext(abs_p)[1].lower() or str(ext or ""),
            "sha256": sha256,
            "md5": str(md5_hex or "").lower(),
            "urls": [],
            "sites": [],
            "first_seen": time.strftime("%Y-%m-%d %H:%M:%S"),
            "last_ref": time.strftime("%Y-%m-%d"),
            "miss": 0,
        }
        _touch(entry, url, site_name)
        st["entries"][sha256] = entry
        nu = normalize_url(url)
        if nu:
            st["urls"][nu] = sha256
        if md5_hex:
            st["md5"][str(md5_hex).lower()] = sha256
        _save_locked()
        return abs_p, False


# --------------------------------------------------------------------------- #
# 回收与统计
# --------------------------------------------------------------------------- #
_SPIDER_REF_RE = re.compile(r"""spider/[^"')\s,;]+""")


def collect_refs(output_root: str = OUTPUT_ROOT) -> Set[str]:
    """扫导出 JSON，收集被引用的资源文件名（文件名带 sha 前缀，basename 即唯一键）。"""
    refs: Set[str] = set()
    for sub in ("tvbox", "moontv"):
        d = os.path.join(output_root, sub)
        if not os.path.isdir(d):
            continue
        for name in os.listdir(d):
            if not name.lower().endswith(".json"):
                continue
            try:
                with open(os.path.join(d, name), "r", encoding="utf-8", errors="ignore") as f:
                    text = f.read()
            except OSError:
                continue
            for m in _SPIDER_REF_RE.finditer(text):
                seg = m.group(0).lstrip("\"'(").split("?")[0].rstrip("/")
                base = seg.rsplit("/", 1)[-1]
                if base:
                    refs.add(base)
    return refs


def gc(output_root: str = OUTPUT_ROOT, rounds: int = 2) -> dict:
    """回收连续 rounds 轮未被任何导出 JSON 引用的内容副本；rounds<=0 只更新计数不删。"""
    rounds = int(rounds or 0)
    result = {"checked": 0, "removed": 0, "freed_bytes": 0, "kept": 0}
    refs = collect_refs(output_root)
    if not refs:
        # 没有任何导出 JSON（导出全失败/目录不对）时绝不累计 miss，避免误删所有资源
        log_warn("[asset_index] 未发现任何导出 JSON 引用，本轮跳过资源回收")
        return {"checked": 0, "removed": 0, "freed_bytes": 0, "kept": 0}
    with _thread_lock, _FileLock():
        st = _load_locked()
        entries = st["entries"]
        result["checked"] = len(entries)
        for sha, entry in list(entries.items()):
            base = os.path.basename(str(entry.get("path") or ""))
            if base and base in refs:
                entry["miss"] = 0
                entry["last_ref"] = time.strftime("%Y-%m-%d")
                result["kept"] += 1
                continue
            miss = int(entry.get("miss") or 0) + 1
            entry["miss"] = miss
            if rounds > 0 and miss >= rounds:
                p = _entry_path(entry)
                try:
                    if os.path.isfile(p):
                        os.remove(p)
                        result["removed"] += 1
                        result["freed_bytes"] += int(entry.get("size") or 0)
                except OSError as e:  # noqa: BLE001
                    log_warn(f"[asset_index] 回收失败 {p}: {e}")
                    continue
                entries.pop(sha, None)
            else:
                result["kept"] += 1
        if result["removed"] or any(int(e.get("miss") or 0) for e in entries.values()):
            _save_locked()
    if result["removed"]:
        log_info(f"[asset_index] 回收未引用资源 {result['removed']} 个，"
                 f"释放 {result['freed_bytes'] / 1048576:.1f} MB（连续 {rounds} 轮未引用）")
    return result


def stats() -> dict:
    """索引规模统计：唯一文件数、被多站共享数、总引用数、去重节省的体积。"""
    with _thread_lock, _FileLock():
        st = _load_locked()
        entries = list(st["entries"].values())
    unique = len(entries)
    shared = sum(1 for e in entries if len(e.get("sites") or []) > 1)
    refs = sum(max(len(e.get("sites") or []), len(e.get("urls") or []), 1) for e in entries)
    size = sum(int(e.get("size") or 0) for e in entries)
    saved = sum(int(e.get("size") or 0) * (max(len(e.get("sites") or []), 1) - 1) for e in entries)
    return {"unique": unique, "shared": shared, "refs": refs,
            "size_bytes": size, "saved_bytes": saved}
