"""
script/service/probe/ffprobe_helper.py

ffprobe 视频测速（替代原 ffmpeg_helper）—— 换掉 `ffmpeg -f null -` 抓 `speed=Nx` 的做法。

为什么换：
1. ffprobe 没有 speed= 指标，所以"测速"重新定义为：读固定窗口内的 packet（size/pts_time），
   用「字节数 / 墙钟耗时」算真实吞吐（KB/s），不再依赖「相对实时的倍速」这种与分辨率耦合的比值。
2. 原实现用 `select.select([proc.stderr], ...)` 读管道，在 Windows 上会抛 OSError(WinError 10038)
   然后 break → 样本不足 → 一律判失败。这里改用 `communicate(timeout)` 拿全量输出，跨平台一致。
3. 元数据（format/stream）用来做可播性判定与码率归一化，speed_ratio = 吞吐 / 内容码率。

对外入口：
    ffprobe_measure_speed(url, timeout_total, window_seconds, min_samples) -> SpeedResult
    media_open(url, timeout) -> dict          # 只有元数据（可播性 + ttfb + 分辨率）
    ffprobe_available() -> str | ""           # 可用则返回 ffprobe 路径

进程管理沿用原语义（供 SIGINT 统一回收）：
    register_proc / unregister_proc / terminate_all_proc / install_sigint_handler
    （terminate_all_ffmpeg 保留为兼容别名）
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import signal
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

# 全局保存所有正在运行的 ffprobe 子进程（仅主线程遍历销毁）
_PROCS: set = set()

_DEFAULT_CMD = os.environ.get("FFPROBE_BIN", "ffprobe")
_AVAILABLE: Optional[str] = None     # 缓存 shutil.which 结果（空串表示不可用）

# PATH 里找不到时的兜底位置（Windows 常见安装方式：winget / 手动解压 / chocolatey）
_EXTRA_CANDIDATES = (
    os.path.join(os.environ.get("LOCALAPPDATA", ""), "Microsoft", "WinGet", "Links", "ffprobe.exe"),
    r"C:\ffmpeg\bin\ffprobe.exe",
    r"C:\Program Files\ffmpeg\bin\ffprobe.exe",
    os.path.join(os.environ.get("USERPROFILE", ""), "ffmpeg", "bin", "ffprobe.exe"),
    r"C:\ProgramData\chocolatey\bin\ffprobe.exe",
    "/usr/bin/ffprobe",
    "/usr/local/bin/ffprobe",
)


def _resolve_cmd(cmd: str) -> str:
    """优先 PATH；找不到再看常见安装目录（Windows 的 winGet Link 常不在 PATH 里）。"""
    found = shutil.which(cmd) if cmd else ""
    if found:
        return found
    if os.path.isabs(cmd) and os.path.exists(cmd):
        return cmd
    base = os.path.splitext(os.path.basename(cmd or "ffprobe"))[0].lower()
    for cand in _EXTRA_CANDIDATES:
        if not cand or not os.path.exists(cand):
            continue
        if os.path.splitext(os.path.basename(cand))[0].lower() == base:
            return cand
    return ""

# HLS/直播源打开时容易把整个 playlist 读完，必须给上限，否则单站就可能吃满超时
PROBE_SIZE = "2M"
ANALYZE_DURATION = "3M"


# ---------------------------------------------------------------- 进程管理

def register_proc(proc: "subprocess.Popen") -> None:
    _PROCS.add(proc)


def unregister_proc(proc: "subprocess.Popen") -> None:
    _PROCS.discard(proc)


def terminate_all_proc() -> None:
    """强制终止全部 ffprobe 子进程（主线程调用）。"""
    import sys
    sys.stderr.write("收到中断信号，正在强制终止全部 ffprobe 子进程\n")
    for p in list(_PROCS):
        if p.poll() is None:
            try:
                p.terminate()
                p.wait(timeout=1.0)
            except Exception:  # noqa: BLE001
                try:
                    p.kill()
                    p.wait()
                except Exception:  # noqa: BLE001
                    pass
    _PROCS.clear()


# 兼容旧调用点（main.py / scheduler_workflow.py 仍可能引用旧名字）
terminate_all_ffmpeg = terminate_all_proc


def _sigint_handler(signum, frame):  # noqa: ARG001
    terminate_all_proc()
    raise KeyboardInterrupt()


def install_sigint_handler() -> bool:
    """在主线程显式注册全局 SIGINT 处理器。子线程调用会失败，返回 False。"""
    try:
        signal.signal(signal.SIGINT, _sigint_handler)
        return True
    except ValueError:
        return False


# ---------------------------------------------------------------- ffprobe 探测

def ffprobe_available(ffprobe_cmd: str = "") -> str:
    """返回可用的 ffprobe 路径；不可用返回空串（只探测一次并缓存）。"""
    global _AVAILABLE
    if ffprobe_cmd:
        return _resolve_cmd(ffprobe_cmd)
    if _AVAILABLE is None:
        _AVAILABLE = _resolve_cmd(_DEFAULT_CMD)
    return _AVAILABLE


def _run_ffprobe(args: List[str], timeout: float) -> tuple[int, str, str, float]:
    """跑一次 ffprobe，返回 (returncode, stdout, stderr, 墙钟秒数)。不抛异常。"""
    cmd_bin = ffprobe_available()
    if not cmd_bin:
        return -1, "", "ffprobe 不存在（PATH 里找不到，可用 FFPROBE_BIN 指定）", 0.0
    proc: Optional[subprocess.Popen] = None
    t0 = time.perf_counter()
    try:
        proc = subprocess.Popen(
            [cmd_bin] + args,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        register_proc(proc)
        out, err = proc.communicate(timeout=max(1.0, timeout))
        return proc.returncode, out or "", err or "", time.perf_counter() - t0
    except subprocess.TimeoutExpired:
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass
            try:
                proc.communicate(timeout=2)
            except Exception:  # noqa: BLE001
                pass
        return -2, "", f"ffprobe 超时>{timeout:.1f}s", time.perf_counter() - t0
    except Exception as e:  # noqa: BLE001
        return -3, "", f"{type(e).__name__}: {e}", time.perf_counter() - t0
    finally:
        if proc is not None:
            unregister_proc(proc)


def _json_loads(text: str) -> Dict[str, Any]:
    text = (text or "").strip()
    if not text:
        return {}
    start = text.find("{")
    if start < 0:
        return {}
    try:
        doc = json.loads(text[start:])
        return doc if isinstance(doc, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _http_args(url: str, headers: Optional[Dict[str, str]] = None) -> List[str]:
    """给 ffmpeg/ffprobe 的 HTTP 协议参数：UA / Referer / 跳过证书校验。

    m3u8 直链普遍有防盗链（缺 Referer 直接 403），不带这些头会把"可播"误判成"失败"。
    """
    args: List[str] = []
    hdrs = dict(headers or {})
    ua = hdrs.pop("User-Agent", hdrs.pop("user-agent", "")) or \
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0 Safari/537.36"
    args += ["-user_agent", ua]
    if hdrs:
        args += ["-headers", "\r\n".join(f"{k}: {v}" for k, v in hdrs.items()) + "\r\n"]
    if url.lower().startswith("https://"):
        args += ["-tls_verify", "0"]
    return args


def media_open(video_url: str, timeout: float = 12.0,
               probe_seconds: float = 3.0,
               ffprobe_cmd: str = "",
               headers: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """阶段 1：可播性 + 元数据 + ttfb。

    返回：{ok, ttfb_ms, protocol, duration, bitrate, width, height, codec, live, err}
    """
    res: Dict[str, Any] = {
        "ok": False, "ttfb_ms": 0, "protocol": "", "duration": 0.0,
        "bitrate": 0, "width": 0, "height": 0, "codec": "", "live": False, "err": "",
    }
    if not isinstance(video_url, str) or not video_url.lower().startswith(("http://", "https://")):
        res["err"] = "非 http(s) 地址"
        return res
    if ffprobe_cmd and not ffprobe_available(ffprobe_cmd):
        res["err"] = f"ffprobe 不存在: {ffprobe_cmd}"
        return res
    if not ffprobe_available():
        res["err"] = "ffprobe 不存在（PATH 里找不到，可用 FFPROBE_BIN 指定）"
        return res

    args = [
        "-v", "error", "-hide_banner",
        "-probesize", PROBE_SIZE, "-analyzeduration", ANALYZE_DURATION,
        "-read_intervals", f"%+{max(1.0, probe_seconds):.0f}",
    ] + _http_args(video_url, headers) + [
        "-show_entries",
        "format=format_name,duration,bit_rate:stream=codec_type,codec_name,width,height",
        "-of", "json",
        "-i", video_url,
    ]
    rc, out, err, elapsed = _run_ffprobe(args, timeout)
    res["ttfb_ms"] = int(elapsed * 1000)
    doc = _json_loads(out)
    if rc != 0 and not doc.get("streams"):
        res["err"] = (err or "").strip().splitlines()[-1][:180] if err else f"rc={rc}"
        return res

    fmt = doc.get("format") or {}
    res["protocol"] = str(fmt.get("format_name") or "")
    try:
        res["bitrate"] = int(fmt.get("bit_rate") or 0)
    except (TypeError, ValueError):
        res["bitrate"] = 0
    try:
        dur = float(fmt.get("duration") or 0)
    except (TypeError, ValueError):
        dur = 0.0
    res["duration"] = dur
    res["live"] = dur <= 1.0     # 直播/切片源通常没有总时长

    has_video = False
    for st in doc.get("streams") or []:
        if not isinstance(st, dict) or st.get("codec_type") != "video":
            continue
        has_video = True
        res["codec"] = str(st.get("codec_name") or "")
        try:
            res["width"] = int(st.get("width") or 0)
            res["height"] = int(st.get("height") or 0)
        except (TypeError, ValueError):
            pass
        break
    res["ok"] = has_video
    if not has_video:
        res["err"] = (err or "未读到视频流").strip().splitlines()[-1][:180]
    return res


@dataclass
class SpeedResult:
    """测速结果。ok=False 时 kbps/ratio 均为 0，reason 说明原因。"""
    ok: bool = False
    kbps: float = 0.0                    # 实测吞吐 KB/s（P50）
    kbps_p10: float = 0.0                # 保守值（10 分位）
    ratio: float = 0.0                   # 吞吐 / 内容码率
    ttfb_ms: int = 0
    stall_ratio: float = 0.0             # 1 - (已读 pts 跨度 / 墙钟)，>0 表示切片等待
    unstable: bool = False
    samples: List[float] = field(default_factory=list)
    bytes_total: int = 0
    elapsed: float = 0.0
    reason: str = ""
    meta: Dict[str, Any] = field(default_factory=dict)


def media_measure(video_url: str, timeout: float = 18.0,
                  window_seconds: float = 8.0,
                  min_samples: int = 6,
                  headers: Optional[Dict[str, str]] = None) -> SpeedResult:
    """单进程一次读窗口：同一趟同时拿元数据（分辨率/码率）与吞吐样本。

    旧实现是 media_open（进程 A）+ measure_window（进程 B），同一个 URL 要
    建两次连接、拉两遍播放列表、起两个 ffprobe 进程。ffprobe 一次
    `-show_entries stream=...:format=...:packet=...` 就能把三段一起吐出来，
    所以这里合并，省掉 open 阶段与重复握手。
    """
    res = SpeedResult()
    if not isinstance(video_url, str) or not video_url.lower().startswith(("http://", "https://")):
        res.reason = "非 http(s) 地址"
        return res
    if not ffprobe_available():
        res.reason = "ffprobe 不存在（PATH 里找不到，可用 FFPROBE_BIN 指定）"
        return res

    window = max(3, int(round(window_seconds)))
    args = [
        "-v", "error", "-hide_banner",
        "-probesize", PROBE_SIZE, "-analyzeduration", ANALYZE_DURATION,
        "-read_intervals", f"%+{window}",
    ] + _http_args(video_url, headers) + [
        "-select_streams", "v:0",
        "-show_entries",
        "stream=codec_type,codec_name,width,height:format=format_name,duration,bit_rate:"
        "packet=size,pts_time",
        "-of", "json",
        "-i", video_url,
    ]
    rc, out, err, elapsed = _run_ffprobe(args, timeout)
    res.elapsed = round(elapsed, 3)
    doc = _json_loads(out)

    fmt = doc.get("format") or {}
    streams = [s for s in (doc.get("streams") or []) if isinstance(s, dict)]
    # -select_streams v:0 已经筛过视频流；这里再兜一层，防止某些版本不回 codec_type
    stream = next((s for s in streams if s.get("codec_type") == "video"), {}) \
        or (streams[0] if streams else {}) or {}
    meta: Dict[str, Any] = {
        "ok": bool(stream), "ttfb_ms": int(elapsed * 1000), "protocol": str(fmt.get("format_name") or ""),
        "bitrate": 0, "width": 0, "height": 0,
        "codec": str(stream.get("codec_name") or ""), "live": True, "err": "",
    }
    try:
        meta["bitrate"] = int(fmt.get("bit_rate") or 0)
    except (TypeError, ValueError):
        pass
    try:
        meta["width"] = int(stream.get("width") or 0)
        meta["height"] = int(stream.get("height") or 0)
    except (TypeError, ValueError):
        pass
    try:
        duration = float(fmt.get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0.0
    meta["duration"] = duration
    meta["live"] = duration <= 1.0
    res.meta = meta

    packets = doc.get("packets") or []
    if not packets:
        # 已经读到视频流元数据、只是采样失败：常见于服务端不支持 Range（返回 200 全量）
        # 或首片过短，ffprobe 报 "partial file"。这类站点是可播的，不能判死。
        # 退化为"元数据口径"：kbps 用 format 声明码率，标记 degraded 供上层弱化权重。
        if stream and meta["bitrate"] > 0:
            res.ok = True
            res.kbps = round(meta["bitrate"] / 1000.0, 1)
            res.bytes_total = 0
            meta["degraded"] = True
            res.meta = meta
            res.reason = "meta_only(未读到 packet，按声明码率估算，服务端可能不支持 Range)"
            res.ratio = 1.0
            return res
        res.reason = (err or "未读到任何 packet").strip().splitlines()[-1][:180] \
            if err else "未读到任何 packet"
        return res

    buckets: Dict[int, int] = {}
    total = 0
    pts_min: Optional[float] = None
    pts_max: Optional[float] = None
    for p in packets:
        if not isinstance(p, dict):
            continue
        try:
            size = int(p.get("size") or 0)
        except (TypeError, ValueError):
            continue
        if size <= 0:
            continue
        total += size
        try:
            pts = float(p.get("pts_time"))
        except (TypeError, ValueError):
            pts = None
        if pts is not None:
            pts_min = pts if pts_min is None else min(pts_min, pts)
            pts_max = pts if pts_max is None else max(pts_max, pts)
            buckets[int(pts)] = buckets.get(int(pts), 0) + size

    res.bytes_total = total
    pts_span = (pts_max - pts_min) if (pts_min is not None and pts_max is not None) else 0.0
    if pts_span > 0:
        res.stall_ratio = round(max(0.0, min(1.0, 1.0 - pts_span / max(elapsed, 0.001))), 3)
    if buckets:
        seq = [buckets[k] for k in sorted(buckets)]
        if len(seq) > 2:
            seq = seq[1:-1]
        res.samples = [round(x / 1024.0, 1) for x in seq]
    else:
        span = max(elapsed - 1.0, 0.5)
        res.samples = [round(total / 1024.0 / span, 1)]

    wall = max(elapsed - 0.3, 0.2)
    res.kbps = round(total / 1024.0 / wall, 1)
    res.ok = res.kbps > 0 and bool(stream)
    if not stream:
        res.reason = (err or "未读到视频流").strip().splitlines()[-1][:180]
    if res.ok and len(res.samples) < max(1, min_samples):
        res.reason = f"样本偏少({len(res.samples)})，吞吐按墙钟均值口径"
    if pts_span > 0:
        res.ratio = round((res.kbps * 1024.0) / (total / pts_span), 2)
    elif meta["bitrate"]:
        res.ratio = round((res.kbps * 1024.0) / float(meta["bitrate"]), 2)
    return res


def _percentile(values: List[float], q: float) -> float:
    if not values:
        return 0.0
    vs = sorted(values)
    if len(vs) == 1:
        return vs[0]
    idx = max(0, min(len(vs) - 1, int(round((len(vs) - 1) * q))))
    return vs[idx]


def measure_window(video_url: str, timeout: float = 15.0, window_seconds: float = 8.0,
                   warmup_seconds: float = 1.0,
                   min_samples: int = 6,
                   headers: Optional[Dict[str, str]] = None,
                   meta_bitrate: float = 0.0) -> SpeedResult:
    """阶段 2：读窗口内的视频 packet，算**下载吞吐**。

    口径修正（重要）：以前用"每秒 pts 桶的字节数"当速度，那算出来的是**视频内容码率**，
    跟网速无关——1080p 源永远显示 ~500KB/s，低码率源永远 <150。现在按
    `总读取字节 / 实际墙钟耗时` 计算下载吞吐；pts 桶只用于稳定性展示。
    """
    res = SpeedResult()
    if not ffprobe_available():
        res.reason = "ffprobe 不存在"
        return res
    if not isinstance(video_url, str) or not video_url.lower().startswith(("http://", "https://")):
        res.reason = "非 http(s) 地址"
        return res

    # 读窗口必须覆盖配置的 window_seconds（旧实现写死 3s，导致 8s 窗口只出 2 个样本）
    window = max(3, int(round(window_seconds)))
    args = [
        "-v", "error", "-hide_banner",
        "-probesize", PROBE_SIZE, "-analyzeduration", ANALYZE_DURATION,
        "-read_intervals", f"%+{window}",
    ] + _http_args(video_url, headers) + [
        "-select_streams", "v:0",
        "-show_entries", "packet=size,pts_time",
        "-of", "json",
        "-i", video_url,
    ]
    rc, out, err, elapsed = _run_ffprobe(args, timeout)
    res.elapsed = round(elapsed, 3)
    if rc == -2:
        res.reason = err
        return res
    doc = _json_loads(out)
    packets = doc.get("packets") or []
    if not packets:
        res.reason = (err or "未读到任何 packet").strip().splitlines()[-1][:180] if err else "未读到任何 packet"
        return res

    buckets: Dict[int, int] = {}
    total = 0
    pts_min: Optional[float] = None
    pts_max: Optional[float] = None
    for p in packets:
        if not isinstance(p, dict):
            continue
        try:
            size = int(p.get("size") or 0)
        except (TypeError, ValueError):
            continue
        try:
            pts = float(p.get("pts_time"))
        except (TypeError, ValueError):
            pts = None
        if size <= 0:
            continue
        total += size
        if pts is not None:
            pts_min = pts if pts_min is None else min(pts_min, pts)
            pts_max = pts if pts_max is None else max(pts_max, pts)
            buckets[int(pts)] = buckets.get(int(pts), 0) + size

    res.bytes_total = total
    pts_span = (pts_max - pts_min) if (pts_min is not None and pts_max is not None) else 0.0
    if pts_span > 0:
        res.stall_ratio = round(max(0.0, min(1.0, 1.0 - pts_span / max(elapsed, 0.001))), 3)

    # 每 1 秒桶 → 内容码率样本（只用于稳定性展示，不再作为吞吐）
    if buckets:
        keys = sorted(buckets)
        seq = [buckets[k] for k in keys]
        if len(seq) > 2:
            seq = seq[1:-1]
        res.samples = [round(x / 1024.0, 1) for x in seq]
    else:
        span = max(elapsed - warmup_seconds, 0.5)
        res.samples = [round(total / 1024.0 / span, 1)]

    # ---- 真实下载吞吐：总字节 / 墙钟耗时（扣掉 ffprobe 进程启动的固定开销） ----
    wall = max(elapsed - 0.3, 0.2)
    res.kbps = round(total / 1024.0 / wall, 1)
    res.ok = res.kbps > 0
    if res.samples:
        res.kbps_p10 = _percentile(res.samples, 0.1)
        res.unstable = res.kbps > 0 and res.kbps_p10 < 0.6 * _percentile(res.samples, 0.5)
    if len(res.samples) < max(1, min_samples):
        # 样本少只影响稳定性判断，不再把"测到了但样本少"判成失败
        res.reason = f"样本偏少({len(res.samples)})，吞吐按墙钟均值口径"

    # 内容码率：优先用 pts 跨度推算，其次复用阶段 1 的 bitrate
    if pts_span > 0:
        content_bps = total / pts_span
    else:
        content_bps = float(meta_bitrate or 0)
    if content_bps > 0:
        res.ratio = round((res.kbps * 1024.0) / content_bps, 2)
    return res


def ffprobe_measure_speed(video_url: str, timeout_total: float = 20.0,
                          window_seconds: float = 8.0,
                          min_samples: int = 6,
                          warmup_seconds: float = 1.0,
                          ffprobe_cmd: str = "",
                          headers: Optional[Dict[str, str]] = None) -> SpeedResult:
    """对外唯一入口：优先单进程一次读窗口，读不到 packet 再退回两段式。

    预算分配（不引入新状态，只把"预算不够"造成的误判降下来）：
    - 单进程：0.6 × timeout_total（下限 6s）
    - 退回两段式时 open 预算 = min(12, max(6, timeout_total*0.55))，旧实现写死 6s，
      跨境 CDN 上光起播就要 5~8s，会直接把能播的源判成 open_fail。
    """
    if ffprobe_cmd:
        global _DEFAULT_CMD
        _DEFAULT_CMD = ffprobe_cmd
        globals()["_AVAILABLE"] = None

    merged_budget = max(6.0, timeout_total * 0.6)
    merged = media_measure(video_url, timeout=merged_budget,
                           window_seconds=window_seconds,
                           min_samples=min_samples, headers=headers)
    if merged.ok:
        return merged
    if merged.reason.startswith(("非 http", "ffprobe 不存在")):
        return merged

    # 退回两段式：只有"读了但没读到 packet / 没有视频流"时才值得再试一次，
    # 明确的地址/格式错误不再浪费第二个进程。
    open_timeout = min(12.0, max(6.0, timeout_total * 0.55))
    meta = media_open(video_url, timeout=open_timeout, headers=headers, probe_seconds=1.5)
    if not meta.get("ok") and meta.get("err"):
        # 打不开 → 不是慢，是不可播（保持既有 speed_status 语义：failed）
        r = SpeedResult(ok=False, reason=f"open_fail: {meta['err']}", meta=meta)
        r.ttfb_ms = int(meta.get("ttfb_ms") or 0)
        return r

    remain = max(5.0, timeout_total - open_timeout)
    r = measure_window(video_url, timeout=remain, window_seconds=window_seconds,
                       warmup_seconds=warmup_seconds, min_samples=min_samples,
                       headers=headers, meta_bitrate=float(meta.get("bitrate") or 0))
    r.ttfb_ms = int(meta.get("ttfb_ms") or 0)
    r.meta = meta
    if not r.ok and not r.reason:
        r.reason = merged.reason
    return r


# 旧名字兼容（外部脚本可能还在引用）
ffmpeg_measure_speed = ffprobe_measure_speed


def judge_speed(result: SpeedResult, min_kbps: float = 300.0,
                min_ratio: float = 0.8, max_ttfb_ms: int = 3000,
                max_stall: float = 0.5) -> tuple[bool, str]:
    """按方案口径判档：先看能不能开，再看吞吐，最后 ratio 兜底。

    返回 (是否达标, 原因)。
    """
    if not result.ok:
        return False, result.reason or "测速失败"
    if result.stall_ratio > max_stall:
        return False, f"切片等待过多 stall_ratio={result.stall_ratio}"
    # 有内容码率时以「实测/码率」倍率为准：1Mbps 的源跑满 130KB/s 也能流畅，
    # 不应被 300KB/s 的绝对阈值误杀；无倍率时仍用绝对吞吐兜底。
    if result.ratio:
        if result.ratio < min_ratio:
            return False, f"倍率不足 ratio={result.ratio:.2f}<{min_ratio:.2f}"
        if result.kbps < 100:
            return False, f"吞吐过低 kbps={result.kbps:.0f}<100"
    elif result.kbps < min_kbps:
        return False, f"吞吐不足 kbps={result.kbps:.0f}<{min_kbps:.0f}"
    if result.ttfb_ms and result.ttfb_ms > max_ttfb_ms and result.kbps < max(min_kbps, 100) * 2:
        return False, f"起播过慢 ttfb={result.ttfb_ms}ms"
    return True, ""
