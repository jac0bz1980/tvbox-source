"""
script/service/probe/asset_store.py

探针共用的"文件落盘"助手：下载到 cache、通过后搬到正式目录、ext 附属文件下载。
jar / js 两个探针都复用这里的逻辑，py 侧仍在 script_probe 内保持原样。
"""
from __future__ import annotations

import os
import re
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


_JS_TOKEN_RE = re.compile(
    r"(?:\bfunction\b|\bvar\b|\blet\b|\bconst\b|\bclass\b|\bexport\b|\bimport\b|=>|module\.exports|require\s*\()"
)
_M3U8_RE = re.compile(r"^\s*#extm3u", re.I)
_TS_SEG_RE = re.compile(r"#extinf\s*:|segment_\d+\.ts", re.I)


def js_content_problem(text: str) -> str:
    """判断内容能否当 js 驱动/规则执行；返回问题描述，空串表示通过。

    线上真实故障（2026-12 现场）：
    1. 订阅把网页 JSON / HTML 写在 .js 地址上，node 报 `Unexpected token ':'`；
    2. 驱动地址被上游换成了 m3u8 播放列表（`#EXTM3U` 开头），落盘成
       `xxx_drpy2.min.js` 后 V8 把 `#EXTM3U` 当私有字段，报
       `Private field '#EXTM3U' must be declared in an enclosing class`，
       从报错文本完全看不出其实是“下载到的不是 JS”。
    所以除了 HTML/JSON，还必须拦 m3u8 / 二进制 / 完全无 JS 代码特征的内容。
    """
    raw = text or ""
    head = raw.lstrip("\ufeff \t\r\n")[:4000]
    if not head:
        return "内容为空"
    low = head.lower()
    if low.startswith(("<!doctype", "<html", "<head", "<body", "<?xml")):
        return "内容是 HTML 页面"
    if low.startswith(("{", "[")) and ('"sites"' in low or '"spider"' in low or '"lives"' in low):
        return "内容是订阅 JSON"
    if _M3U8_RE.match(head) or _TS_SEG_RE.search(head):
        return "内容是 m3u8/ts 播放列表，不是 js 驱动"
    if "\x00" in head[:2048]:
        return "内容是二进制（含 NUL 字节）"
    # 一段真正能执行的驱动/规则必然出现 function/var/const/=> 之类的记号；
    # 纯文本（播放列表、纯域名、错误页正文）在这里就会被挡住。
    if not _JS_TOKEN_RE.search(raw[:8000]):
        return "未见 js 代码特征（function/var/const/=>/export）"
    return ""


def looks_like_js(text: str) -> bool:
    """判断下载回来的内容是否像 js 驱动 / drpy 规则。"""
    return not js_content_problem(text)


def file_looks_like_js(path: str) -> bool:
    """按落盘文件判断是否为 js；读不到时按"不是"处理，强制重新下载。"""
    if not path or not os.path.isfile(path):
        return False
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            text = f.read(200_000)
    except OSError:
        return False
    return looks_like_js(text)


def looks_like_rule_json(text: str) -> bool:
    head = (text or "").lstrip("\ufeff \t\r\n")
    return head.startswith(("{", "[")) and '"sites"' in head[:4000]


def validate_content(path: str, validator=None) -> tuple[bool, str]:
    """按形态校验落盘内容。validator(text)->(ok, msg)；未提供则不校验。"""
    if not validator or not path or not os.path.isfile(path):
        return True, ""
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            text = f.read(200_000)
    except OSError as e:
        return False, f"读取失败: {e}"
    try:
        ok, msg = validator(text)
    except Exception as e:  # noqa: BLE001
        return False, f"校验异常: {e}"
    return bool(ok), str(msg or "")


def mirror_urls(url: str) -> List[str]:
    """给 raw.githubusercontent 类地址生成可用镜像，用于"内容形态不符/下载失败"时替补。

    2026-12 现场：`https://tvbox.catvod.com/js/drpy2.min.js` 返回 m3u8，
    同一份驱动在 github raw / jsdelivr 上依然是正常 JS；只有主地址单点失效时，
    镜像能把这批源救回来，而不是直接判 D。
    """
    u = (url or "").strip()
    if not u.lower().startswith(("http://", "https://")):
        return []
    out: List[str] = []
    parsed = urlparse(u)
    host = (parsed.hostname or "").lower()
    if host == "raw.githubusercontent.com":
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) >= 4:
            owner, repo, branch = parts[0], parts[1], parts[2]
            rest = "/".join(parts[3:])
            out.append(f"https://cdn.jsdelivr.net/gh/{owner}/{repo}@{branch}/{rest}")
            out.append(f"https://gh-proxy.com/{u}")
            out.append(f"https://ghfast.top/{u}")
    elif host == "gh-proxy.com" or host == "ghfast.top":
        rest = parsed.path.lstrip("/")
        if rest.lower().startswith("https://") or rest.lower().startswith("http://"):
            inner = rest
            out.extend(x for x in mirror_urls(inner) if x != u)
    elif host == "cdn.jsdelivr.net" and parsed.path.startswith("/gh/"):
        # gh/{owner}/{repo}@{branch}/{path} → raw
        seg = parsed.path[len("/gh/"):]
        if "@" in seg:
            repo_part, rest = seg.split("@", 1)
            segs = repo_part.split("/", 1)
            if len(segs) == 2 and "/" in rest:
                branch, rest_path = rest.split("/", 1)
                out.append(f"https://raw.githubusercontent.com/{segs[0]}/{segs[1]}/{branch}/{rest_path}")
    # 去重、去掉自身
    seen = {u}
    uniq: List[str] = []
    for cand in out:
        if cand not in seen:
            seen.add(cand)
            uniq.append(cand)
    return uniq[:3]


def download_file(url: str, save_dir: str, filename: str = "", timeout: float = 15.0,
                  reuse_ttl: float = 0, validator=None,
                  mirrors: bool = False) -> Tuple[Optional[str], str, str]:
    """下载到指定目录。返回 (local_path | None, debug_msg, traceback_str)。

    走 download_helper：按 host 限流 + 退避重试 + 404 记忆，
    避免 GitHub raw 的 503 "Backend.max_conn reached" 把可用资源判死。

    reuse_ttl > 0 时：目标文件已存在且 mtime 在 TTL 内 → 直接复用，**不发请求**
    （jar / js 驱动 / ext 附属文件跨轮复用，几千站点时能省掉绝大部分下载）。

    validator(text) -> (ok, msg)：下载后按内容形态校验；不通过时删除坏文件并返回
    `bad_content`，避免把 JSON/HTML 当 js 驱动喂给 node。

    mirrors=True：内容形态不符时再按 mirror_urls() 试镜像（只用于 js 驱动这类
    可以被多地址替代的资源；jar 不要开，镜像站未必存同名包）。
    """
    tb = ""
    name = filename or filename_of(url)
    path = os.path.join(save_dir, name)

    def _check(p: str) -> Tuple[Optional[str], str]:
        ok, msg = validate_content(p, validator)
        if ok:
            return p, ""
        try:
            os.remove(p)
        except OSError:
            pass
        return None, f"❌内容形态不符 {url}: {msg}"

    def _write(data: bytes, p: str) -> str:
        ensure_dir(save_dir)
        try:
            with open(p, "wb") as f:
                f.write(data)
            return p
        except PermissionError:
            # 目标被别的进程占用时，退化为加序号的新文件
            alt = safe_path(save_dir, name)
            with open(alt, "wb") as f:
                f.write(data)
            return alt

    if reuse_ttl > 0 and os.path.isfile(path) and download_helper.is_fresh(path, reuse_ttl):
        try:
            size = os.path.getsize(path)
        except OSError:
            size = 0
        if size > 0:
            p, bad = _check(path)
            if p is None:
                return None, bad, tb
            return path, f"♻复用已有文件 {path} ({size} B)", tb
    try:
        data, status, msg = download_helper.fetch_bytes(url, timeout=timeout)
        bad_reason = ""
        if data is not None:
            ensure_dir(save_dir)
            # 同名且大小一致 → 复用已有文件，不重复落新名字（避免 _1/_2 越攒越多）
            if os.path.exists(path) and os.path.getsize(path) == len(data):
                p, bad = _check(path)
                if p is not None:
                    return path, f"= {path} ({len(data)} B，内容未变)", tb
                bad_reason = bad
            else:
                p = _write(data, path)
                p, bad = _check(p)
                if p is not None:
                    return p, f"✅{url} -> {p} ({os.path.getsize(p)} B)", tb
                bad_reason = bad
        else:
            bad_reason = f"❌下载失败 {url}: {msg} (status={status})"

        if mirrors:
            for murl in mirror_urls(url):
                log_warn(f"[asset] 主地址不可用，尝试镜像 {murl[:100]}")
                mdata, mstatus, mmsg = download_helper.fetch_bytes(
                    murl, timeout=timeout, skip_known_404=False)
                if mdata is None:
                    continue
                p = _write(mdata, path)
                p, _bad = _check(p)
                if p is not None:
                    return p, f"✅镜像 {murl[:80]} -> {p} ({os.path.getsize(p)} B)", tb
        return None, bad_reason or f"❌下载失败 {url}", tb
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


# 驱动里的相对 import："from './x.js'" / 'import("./x.js")' / "from'./x.js'"（压缩后可能无空格）
_SIBLING_IMPORT = re.compile(r"""(?:from\s*|import\s*\(\s*)['"](\.{1,2}/[^'")]+\.js)['"]""")
_SIBLING_SCAN_BYTES = 20000


def fetch_sibling_js(driver_path: str, api_url: str, max_files: int = 4,
                     timeout: float = 10.0) -> List[dict]:
    """把 ESM 驱动的“同目录兄弟依赖”下到驱动所在目录。

    drpy2 3.9.52+ 的 ESM 驱动首行是
    `import { cheerio, 模板 } from "./drpy-core-lite.min.js"`，订阅里只有驱动 URL。
    TVBox 客户端本地装了整个 lib 目录所以没事；探针只下驱动本体时，缺兄弟文件 →
    init 立刻抛错 → 站点被判 D（源其实是好的）。

    runner 侧还有内置 lib 兜底（相对 import 缺失时按文件名回退），
    这里再补一手"版本匹配"的真实文件：优先用驱动同目录的同名文件，天然对齐版本。
    任何失败都只记结果，不抛异常、不阻断探测。
    """
    results: List[dict] = []
    if not driver_path or not os.path.isfile(driver_path) or not is_http(api_url):
        return results
    try:
        with open(driver_path, "r", encoding="utf-8", errors="ignore") as f:
            head = f.read(_SIBLING_SCAN_BYTES)
    except OSError:
        return results
    names: List[str] = []
    for m in _SIBLING_IMPORT.finditer(head):
        spec = m.group(1)
        if spec.startswith("../") or spec.startswith("//"):
            continue
        name = os.path.basename(spec)
        if name and name not in names and name != os.path.basename(driver_path):
            names.append(name)
    if not names:
        return results
    save_dir = os.path.dirname(driver_path)
    base = api_url.split("?")[0].rsplit("/", 1)[0]
    for name in names[:max_files]:
        target = os.path.join(save_dir, name)
        if os.path.isfile(target) and os.path.getsize(target) > 0:
            results.append({"name": name, "ok": True, "msg": "已有"})
            continue
        url = f"{base}/{name}"
        path, msg, _tb = download_file(
            url, save_dir, filename=name, timeout=timeout, reuse_ttl=0,
            validator=lambda t: (True, "js") if not js_content_problem(t)
            else (False, js_content_problem(t)),
            mirrors=True,
        )
        results.append({"name": name, "ok": bool(path), "msg": msg[:120]})
        if not path:
            log_warn(f"[asset] 兄弟依赖下载失败 {name}: {msg[:120]}")
    return results
