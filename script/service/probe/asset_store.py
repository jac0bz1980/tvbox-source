"""
script/service/probe/asset_store.py

探针共用的"文件落盘"助手：下载到 cache、通过后搬到正式目录、ext 附属文件下载。
jar / js 两个探针都复用这里的逻辑，py 侧仍在 script_probe 内保持原样。
"""
from __future__ import annotations

import os
import shutil
import traceback
from typing import Iterable, List, Optional, Tuple
from urllib.parse import urlparse

from script.service.probe import download_helper
from script.utils.log_helper import log_info, log_warn


def ensure_dir(path: str) -> None:
    os.makedirs(path, exist_ok=True)


def clear_dir(path: str) -> None:
    """清空目录内容，保留目录本身。"""
    ensure_dir(path)
    for name in os.listdir(path):
        full = os.path.join(path, name)
        try:
            if os.path.isfile(full):
                os.unlink(full)
            elif os.path.isdir(full):
                shutil.rmtree(full)
        except Exception as e:  # noqa: BLE001
            log_warn(f"[asset] 清理失败 {full}, err={e}")


def is_http(url: str) -> bool:
    return isinstance(url, str) and url.strip().lower().startswith(("http://", "https://"))


def safe_path(directory: str, filename: str) -> str:
    """在目录内生成不重名的落地路径。"""
    ensure_dir(directory)
    base, ext = os.path.splitext(filename)
    idx = 0
    while True:
        name = f"{base}{ext}" if idx == 0 else f"{base}_{idx}{ext}"
        full = os.path.join(directory, name)
        if not os.path.exists(full):
            return full
        idx += 1


def filename_of(url: str, fallback: str = "asset") -> str:
    name = os.path.basename(urlparse(url).path) or fallback
    return name


def download_file(url: str, save_dir: str, filename: str = "", timeout: float = 15.0,
                  reuse_ttl: float = 0) -> Tuple[Optional[str], str, str]:
    """下载到指定目录。返回 (local_path | None, debug_msg, traceback_str)。

    走 download_helper：按 host 限流 + 退避重试 + 404 记忆，
    避免 GitHub raw 的 503 "Backend.max_conn reached" 把可用资源判死。

    reuse_ttl > 0 时：目标文件已存在且 mtime 在 TTL 内 → 直接复用，**不发请求**
    （jar / js 驱动 / ext 附属文件跨轮复用，几千站点时能省掉绝大部分下载）。
    """
    tb = ""
    name = filename or filename_of(url)
    path = os.path.join(save_dir, name)
    if reuse_ttl > 0 and os.path.isfile(path) and download_helper.is_fresh(path, reuse_ttl):
        try:
            size = os.path.getsize(path)
        except OSError:
            size = 0
        if size > 0:
            return path, f"♻复用已有文件 {path} ({size} B)", tb
    try:
        data, status, msg = download_helper.fetch_bytes(url, timeout=timeout)
        if data is None:
            return None, f"❌下载失败 {url}: {msg} (status={status})", tb
        ensure_dir(save_dir)
        # 同名且大小一致 → 复用已有文件，不重复落新名字（避免 _1/_2 越攒越多）
        if os.path.exists(path) and os.path.getsize(path) == len(data):
            return path, f"= {path} ({len(data)} B，内容未变)", tb
        try:
            with open(path, "wb") as f:
                f.write(data)
        except PermissionError:
            # 目标被别的进程占用时，退化为加序号的新文件
            path = safe_path(save_dir, name)
            with open(path, "wb") as f:
                f.write(data)
        return path, f"✅{url} -> {path} ({os.path.getsize(path)} B)", tb
    except Exception as e:  # noqa: BLE001
        tb = traceback.format_exc()
        return None, f"❌下载失败 {url}: {e}", tb


def copy_to_final(src: str, final_dir: str, filename: str = "") -> Optional[str]:
    """把 cache 里的文件**复制**到正式目录（保留 cache 供下一轮复用）。

    与 move_to_final 的区别：move 会把 cache 搬走，导致下一轮同 URL 又要重下；
    jar / js 驱动这类"一个物理文件被多个站点共用"的资源应当复制。
    """
    if not src or not os.path.isfile(src):
        return None
    ensure_dir(final_dir)
    dst = os.path.join(final_dir, filename or os.path.basename(src))
    if os.path.abspath(src) == os.path.abspath(dst):
        return dst
    try:
        if os.path.exists(dst) and os.path.getsize(dst) == os.path.getsize(src):
            return dst
    except OSError:
        pass
    try:
        shutil.copyfile(src, dst)
        return dst
    except Exception as e:  # noqa: BLE001
        log_warn(f"[asset] 复制到正式目录失败 {src} -> {dst}: {e}")
        return dst if os.path.exists(dst) else None


def move_to_final(src: str, final_dir: str, filename: str = "") -> Optional[str]:
    """把 cache 内的文件搬到正式目录（同名覆盖）。"""
    if not src or not os.path.isfile(src):
        return None
    ensure_dir(final_dir)
    dst = os.path.join(final_dir, filename or os.path.basename(src))
    # 目标已存在且大小一致 → 直接复用，不去覆盖（Windows 上覆盖被占用的文件会失败）
    try:
        if os.path.exists(dst) and os.path.getsize(dst) == os.path.getsize(src):
            os.remove(src)
            return dst
    except OSError:
        pass
    try:
        os.replace(src, dst)
        return dst
    except Exception as e:  # noqa: BLE001
        # Windows 上 os.replace 遇到目标文件被占用（例如上一轮仍被其它进程打开）会报 WinError 5；
        # 退化路径：先复制覆盖再删源文件，实在不行就沿用已存在的同名文件
        try:
            shutil.copyfile(src, dst)
            try:
                os.remove(src)
            except Exception:  # noqa: BLE001
                pass
            return dst
        except Exception as e2:  # noqa: BLE001
            if os.path.exists(dst):
                log_warn(f"[asset] 覆盖同名文件失败（沿用已有文件）{dst}: {e2}")
                try:
                    os.remove(src)
                except Exception:  # noqa: BLE001
                    pass
                return dst
            log_warn(f"[asset] 移动失败 {src} -> {dst}: {e}")
            return None


def split_links(raw: object) -> List[str]:
    """ext 支持 逗号 / 分号 分隔的多链接；非字符串返回空。"""
    if not isinstance(raw, str) or not raw.strip():
        return []
    text = raw.replace(";", ",")
    return [x.strip() for x in text.split(",") if x.strip()]


def download_ext_files(ext_raw: object, save_dir: str, suffixes: Iterable[str],
                       timeout: float = 15.0, limit: int = 5,
                       reuse_ttl: float = 7 * 86400) -> List[dict]:
    """下载 ext 里的网络文件，返回 [{"url","path","ok","msg"}]，不抛异常。

    suffixes 为空元组时表示"不做后缀过滤"（任何 http 链接都下），
    因为不少站点的 ext 是不带 .js/.json 后缀的接口地址。
    reuse_ttl>0：同名文件在 TTL 内直接复用（同一 ext 被几十个站点引用时只下一次）。
    """
    want = tuple(s.lower() for s in suffixes)
    results: List[dict] = []
    links = [u for u in split_links(ext_raw) if is_http(u)]
    if want:
        picked = [u for u in links if urlparse(u).path.lower().endswith(want)][:limit]
    else:
        picked = links[:limit]
    for url in picked:
        path, msg, _tb = download_file(url, save_dir, timeout=timeout, reuse_ttl=reuse_ttl)
        results.append({"url": url, "path": path or "", "ok": bool(path), "msg": msg})
        if path and "♻" in msg:
            continue   # 复用不打日志，避免上千条刷屏
        if path:
            log_info(f"[asset] ext 附属文件已下载: {msg}")
        else:
            log_warn(f"[asset] ext 附属文件下载失败: {msg}")
    return results
