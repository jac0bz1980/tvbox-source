"""可选的无头浏览器嗅探器（Playwright）。

用途：
- parse type=0 的 WebView/嗅探类解析器，单靠 HTTP 正则无法证明能出流；
- VideoProbe / T4Probe / FourKProbe 的正则嗅探失败时，用真实浏览器加载播放页，
  捕获 m3u8 / mp4 / flv 请求或 video/source 地址，作为兜底。

设计约束：
- Playwright 是可选依赖：未安装、浏览器未安装或启动失败时，自动降级为 disabled，
  不影响主流程；
- 浏览器实例按工作线程懒加载，最多 workers 个，避免每条 URL 都启动 Chromium；
- 同一个页面只取最高优先级媒体地址；结果带 status，上层据此决定是否标记 sniff_failed；
- 只允许 http/https，跳过 localhost / 内网地址。
"""
from __future__ import annotations

import atexit
import re
import threading
import weakref
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from concurrent.futures.thread import _worker
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qsl, urlparse

from script.utils.log_helper import log_debug, log_warn
from script.utils.url_safety import is_private_host, normalize_url

_UA = ("Mozilla/5.0 (Linux; Android 13; V2049A Build/TP1A.220624.014; wv) "
       "AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/116.0.0.0 "
       "Mobile Safari/537.36")
_MAX_CANDIDATES = 40


class _DaemonThreadPoolExecutor(ThreadPoolExecutor):
    """BrowserSniffer 专用线程池：worker 必须是 daemon。

    Playwright 的 sync API 在页面/浏览器收尾时可能永久阻塞，普通
    ThreadPoolExecutor 的 worker 是非 daemon，进程退出时 concurrent.futures
    的 atexit 会逐个 join，表现为“日志停了但进程不退出”。这里不复用标准库的
    _threads_queues 注册表，并显式 daemon=True，让卡住的嗅探线程不阻塞退出。
    """

    def _adjust_thread_count(self):  # noqa: D401 - 对齐标准库内部钩子
        if self._idle_semaphore.acquire(timeout=0):
            return

        def weakref_cb(_, q=self._work_queue):
            q.put(None)

        num_threads = len(self._threads)
        if num_threads < self._max_workers:
            thread_name = "%s_%d" % (self._thread_name_prefix or self, num_threads)
            t = threading.Thread(
                name=thread_name,
                target=_worker,
                args=(weakref.ref(self, weakref_cb), self._work_queue,
                      self._initializer, self._initargs),
                daemon=True,
            )
            t.start()
            self._threads.add(t)


def _media_score(url: str) -> int:
    """只按 URL 的 path 判媒体类型。

    旧实现会在整个 URL（含 query）里找 .m3u8，导致解析器页面
    `/player?url=https%3A...index.m3u8` 本身被当成 m3u8 候选，
    嗅探结果出现 status=ok 但 video_count=0 的假媒体。
    无扩展名的流由响应 Content-Type（mpegurl/video）兜底。
    """
    parts = urlparse((url or "").lower())
    path = parts.path or ""
    for ext, rank in ((".m3u8", 4), (".mp4", 3), (".flv", 2), (".ts", 1), (".mkv", 1)):
        if path.endswith(ext) or f"{ext}/" in path:
            return rank
    # 少数 CDN 用 ?format=m3u8 这类显式格式参数；不能把 ?url=<m3u8> 也算进去。
    try:
        qs = parse_qsl(parts.query, keep_blank_values=False)
    except Exception:  # noqa: BLE001
        qs = []
    for key, value in qs:
        if key.lower() in ("format", "type", "ext", "output", "response") \
                and value.lower().lstrip(".") in ("m3u8", "mp4", "flv", "ts", "mkv"):
            return 2
    return 0


def _is_private_host(url: str) -> bool:
    # 统一走 url_safety：字面 IP + localhost + DNS 解析到私网都拦截
    return is_private_host(url, resolve_dns=True)


def _normalize_candidate(raw: str, base: str = "") -> str:
    cand = normalize_url(raw, base=base)
    if not cand or _is_private_host(cand):
        return ""
    return cand


def _extract_media_from_text(text: str, base: str = "", limit: int = 8) -> List[str]:
    """从 HTML/JSON/XHR 正文里提取真实媒体地址。

    JSON 里的地址常被转义成 https:\\/\\/cdn...\\/index.m3u8，先还原再匹配；
    仍然只接受 path 带媒体扩展名或显式 format 参数的 URL，避免把页面自身加回来。
    """
    body = (text or "").replace("\\/", "/").replace("\\u002F", "/").replace("\\u002f", "/")
    out: List[str] = []
    for raw in re.findall(r"""https?://[^\s"'<>\\]+""", body)[:600]:
        cand = _normalize_candidate(raw.rstrip("),;]}"), base)
        if not cand or _media_score(cand) <= 0:
            continue
        if cand not in out:
            out.append(cand)
        if len(out) >= limit:
            break
    return out


class BrowserSniffer:
    """Playwright Chromium 嗅探池。"""

    def __init__(self, enabled: bool = True, workers: int = 2, timeout: float = 10.0,
                 channel: str = "auto"):
        self.enabled = bool(enabled)
        self.workers = max(1, int(workers))
        self.timeout = max(2.0, float(timeout))
        self.channel = (channel or "auto").strip().lower()
        self._executor: Optional[ThreadPoolExecutor] = None
        self._local = threading.local()
        self._lock = threading.Lock()
        self._disabled_reason = ""
        self._browsers: List[Any] = []
        self._playwrights: List[Any] = []
        self._pending = 0
        self._queue_limit = max(2, self.workers * 2)
        self._result_cache: Dict[str, Dict[str, Any]] = {}
        self._host_failures: Dict[str, int] = {}
        self._host_failure_limit = 2
        self._host_warned: set = set()
        if self.enabled:
            atexit.register(self.close)

    @property
    def available(self) -> bool:
        return self.enabled and not self._disabled_reason

    def _disable(self, reason: str) -> None:
        with self._lock:
            if not self._disabled_reason:
                self._disabled_reason = reason
                log_warn(f"[BrowserSniffer] 无头浏览器不可用，降级为正则嗅探: {reason}")

    def _get_executor(self) -> ThreadPoolExecutor:
        with self._lock:
            if self._executor is None:
                self._executor = _DaemonThreadPoolExecutor(
                    max_workers=self.workers, thread_name_prefix="browser-sniff")
            return self._executor

    def _get_browser(self):
        """线程内懒加载 Playwright + Chromium；失败后全局降级。"""
        if self._disabled_reason:
            return None
        local = self._local
        if getattr(local, "browser", None) is not None:
            return local.browser
        try:
            from playwright.sync_api import sync_playwright  # type: ignore
        except Exception as exc:  # noqa: BLE001
            self._disable(f"playwright 未安装或导入失败: {exc}")
            return None
        try:
            pw = sync_playwright().start()
            launch_args = [
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--disable-gpu",
                "--disable-setuid-sandbox",
            ]
            # Playwright 自带 Chromium（开源版）不带 H.264/AAC；系统 Chrome/Edge
            # 带专有编解码，能减少“页面有 video 但 video_ok=false”的误判。
            # 但 Chrome 桌面版仍不原生播 HLS，HLS 最终以 _check_media/ffprobe 为准。
            candidates = {
                "auto": ("chrome", "msedge", None),
                "chrome": ("chrome", "msedge", None),
                "msedge": ("msedge", "chrome", None),
                "chromium": (None,),
            }.get(self.channel, ("chrome", "msedge", None))
            browser = None
            last_exc: Exception | None = None
            for channel in candidates:
                try:
                    kwargs = {"headless": True, "args": launch_args}
                    if channel:
                        kwargs["channel"] = channel
                    browser = pw.chromium.launch(**kwargs)
                    if channel:
                        log_debug(f"[BrowserSniffer] 使用系统 {channel}（H.264/AAC 可用）")
                    else:
                        log_debug("[BrowserSniffer] 使用 Playwright 内置 Chromium")
                    break
                except Exception as exc:  # noqa: BLE001
                    last_exc = exc
                    continue
            if browser is None:
                raise last_exc or RuntimeError("no usable Chromium channel")
            local.pw = pw
            local.browser = browser
            with self._lock:
                self._playwrights.append(pw)
                self._browsers.append(browser)
            return browser
        except Exception as exc:  # noqa: BLE001
            self._disable(f"Chromium 启动失败: {exc}")
            return None

    def _sniff_in_thread(self, page_url: str, referer: str, timeout: float) -> Dict[str, Any]:
        browser = self._get_browser()
        if browser is None:
            return {"status": "disabled", "url": "", "candidates": []}

        candidates: List[str] = []
        lock = threading.Lock()
        final_url = page_url
        videos: List[Dict[str, Any]] = []
        body_responses: List[Any] = []

        def _add(raw: str) -> None:
            if not raw:
                return
            cand = _normalize_candidate(raw, page_url)
            if not cand:
                return
            with lock:
                if cand not in candidates and len(candidates) < _MAX_CANDIDATES:
                    candidates.append(cand)

        context = None
        page = None
        timed_out = False
        codec_h264, codec_hls = "", ""
        try:
            context = browser.new_context(
                user_agent=_UA,
                ignore_https_errors=True,
                viewport={"width": 1280, "height": 720},
                extra_http_headers={"Referer": referer} if referer else None,
            )
            page = context.new_page()
            page.set_default_timeout(int(timeout * 1000))

            # 图片/字体不影响播放器，直接 abort，减少加载时间；JS/媒体/XHR 保留
            def _route(route):
                try:
                    if route.request.resource_type in ("image", "font"):
                        route.abort()
                    else:
                        route.continue_()
                except Exception:
                    try:
                        route.continue_()
                    except Exception:
                        pass

            page.route("**/*", _route)

            def _on_request(req):
                try:
                    u = req.url or ""
                    if _media_score(u) > 0:
                        _add(u)
                except Exception:
                    pass

            def _on_response(resp):
                try:
                    u = resp.url or ""
                    ctype = (resp.headers or {}).get("content-type", "").lower()
                    if _media_score(u) > 0 or "mpegurl" in ctype or "video/" in ctype:
                        _add(u)
                    # 解析器常见：页面本身不请求 m3u8，而是先拿 /api.php 的 JSON，
                    # 再由前端拼播放地址。这里先只记响应对象，页面稳定后再读正文，
                    # 避免在 Playwright 事件回调里同步读 body 把页面加载卡死。
                    rtype = (getattr(resp.request, "resource_type", "") or "").lower()
                    if rtype in ("xhr", "fetch", "document", "script") \
                            and ("json" in ctype or "text/" in ctype):
                        with lock:
                            if len(body_responses) < 40:
                                body_responses.append(resp)
                except Exception:
                    pass

            page.on("request", _on_request)
            page.on("response", _on_response)
            try:
                page.goto(page_url, wait_until="domcontentloaded",
                          timeout=int(timeout * 1000))
            except Exception as exc:  # noqa: BLE001
                if "timeout" in str(exc).lower():
                    timed_out = True
            final_url = page.url or page_url

            # 给自动播放/懒加载播放器一点时间；不追求 networkidle，避免长连接卡死
            try:
                page.wait_for_timeout(min(3500, max(800, int(timeout * 350))))
            except Exception:
                pass

            try:
                for raw in page.evaluate(
                    """() => {
                        const out = [];
                        document.querySelectorAll('video, source').forEach(el => {
                            const src = el.currentSrc || el.src || el.getAttribute('src');
                            if (src) out.push(src);
                        });
                        try {
                            performance.getEntriesByType('resource').forEach(e => {
                                if (e && e.name) out.push(e.name);
                            });
                        } catch (e) {}
                        return out;
                    }"""
                ) or []:
                    if _media_score(str(raw)) > 0:
                        _add(str(raw))
            except Exception:
                pass

            # 播放器元数据：parse type=0 不能只看页面里有没有媒体请求，必须确认有真实 video。
            # 同时扫描 iframe 帧，兼容“播放页套播放器 iframe”的解析器。
            codec_js = """() => {
                const v = document.createElement('video');
                return {
                    h264: v.canPlayType('video/mp4; codecs="avc1.42E01E"') || '',
                    hls: v.canPlayType('application/vnd.apple.mpegurl') || ''
                };
            }"""
            codec_h264, codec_hls = "", ""
            try:
                got_codec = page.evaluate(codec_js) or {}
                codec_h264 = str(got_codec.get("h264") or "")
                codec_hls = str(got_codec.get("hls") or "")
            except Exception:
                pass
            video_js = """() => Array.from(document.querySelectorAll('video')).map(el => ({
                src: el.currentSrc || el.src || el.getAttribute('src') || '',
                duration: Number.isFinite(el.duration) ? el.duration : 0,
                readyState: el.readyState || 0,
                width: el.videoWidth || 0,
                height: el.videoHeight || 0,
                paused: !!el.paused
            }))"""
            videos = []
            for frame in page.frames:
                try:
                    items = frame.evaluate(video_js) or []
                except Exception:
                    continue
                for video in items:
                    if isinstance(video, dict):
                        videos.append(video)
            for video in videos:
                if isinstance(video, dict):
                    src = str(video.get("src") or "")
                    if src and _media_score(src) > 0:
                        _add(src)

            # XHR/JSON 正文里的媒体地址：覆盖“解析器 API 返回 JSON，前端再拼 m3u8，
            # Chromium 因 HLS/编解码限制没发出媒体请求”的 case。
            for resp in list(body_responses):
                try:
                    ctype = (resp.headers or {}).get("content-type", "").lower()
                    if "json" not in ctype and "text/" not in ctype:
                        continue
                    raw = resp.text()
                    if not raw:
                        continue
                    for cand in _extract_media_from_text(raw[:256 * 1024], page_url):
                        _add(cand)
                except Exception:
                    continue

            # 页面脚本里未发请求但写进 HTML/JSON 的直链，再做一次文本兜底
            try:
                text = page.content() or ""
                for cand in _extract_media_from_text(text):
                    _add(cand)
            except Exception:
                pass
        except Exception as exc:  # noqa: BLE001
            log_debug(f"[BrowserSniffer] 页面处理异常: {page_url[:100]} "
                      f"err={type(exc).__name__}: {str(exc)[:100]}")
        finally:
            if context is not None:
                try:
                    context.close()
                except Exception:
                    pass

        best = ""
        best_rank = 0
        for u in candidates:
            rank = _media_score(u)
            if rank > best_rank:
                best, best_rank = u, rank
        codec_supported = bool(codec_h264 or codec_hls)
        status = "ok" if best else (
            "codec_unsupported" if (videos and not codec_supported) else
            ("timeout" if timed_out else "no_media")
        )
        video_src = next((str(v.get("src") or "") for v in videos
                          if isinstance(v, dict) and str(v.get("src") or "")), "")
        video_duration = max((float(v.get("duration") or 0) for v in videos
                              if isinstance(v, dict)), default=0.0)
        video_ready = max((int(v.get("readyState") or 0) for v in videos
                           if isinstance(v, dict)), default=0)
        video_width = max((int(v.get("width") or 0) for v in videos
                           if isinstance(v, dict)), default=0)
        video_height = max((int(v.get("height") or 0) for v in videos
                            if isinstance(v, dict)), default=0)
        video_ok = bool(video_src and (
            video_duration >= 1.0 or video_ready >= 2
        ) and (video_width > 0 or video_height > 0 or video_ready >= 2))
        return {
            "status": status,
            "url": best,
            "final_url": final_url,
            "candidates": candidates,
            "pages": 1,
            "best_score": best_rank,
            "video_count": len(videos),
            "video_src": video_src,
            "video_duration": video_duration,
            "video_ready_state": video_ready,
            "video_width": video_width,
            "video_height": video_height,
            "video_ok": video_ok,
            "codec_h264": codec_h264,
            "codec_hls": codec_hls,
            "json_scanned": len(body_responses),
        }

    def _host_of(self, url: str) -> str:
        try:
            return (urlparse(url).hostname or "").lower()
        except Exception:
            return ""

    def _mark_host_failure(self, url: str) -> None:
        host = self._host_of(url)
        if not host:
            return
        with self._lock:
            count = self._host_failures.get(host, 0) + 1
            self._host_failures[host] = count
            warn_once = count >= self._host_failure_limit and host not in self._host_warned
            if warn_once:
                self._host_warned.add(host)
        if warn_once:
            log_warn(f"[BrowserSniffer] host 连续失败 {count} 次，本轮跳过该 host: {host}")

    def _sniff_job(self, page_url: str, referer: str, timeout: float) -> Dict[str, Any]:
        """执行一次嗅探，并在真正结束时释放并发额度。

        ``sniff()`` 的 future 超时只代表调用方不再等待，浏览器线程可能还在收尾。
        因此 pending 必须在工作线程结束时扣减，否则排队额度会被提前释放，
        造成大量已超时的页面任务继续堆积。
        """
        try:
            return self._sniff_in_thread(page_url, referer, timeout)
        finally:
            with self._lock:
                self._pending = max(0, self._pending - 1)

    def sniff(self, page_url: str, referer: str = "", timeout: Optional[float] = None) -> Dict[str, Any]:
        """返回 {status, url, final_url, candidates, pages, best_score, video_*}。

        video_ok 表示页面存在真实 video 且已有可播放元数据；parse type=0 用它
        排除“只有普通网页/广告媒体请求”的假阳性。
        """
        if not self.enabled:
            return {"status": "disabled", "url": "", "candidates": [], "pages": 0}
        if self._disabled_reason:
            return {"status": "disabled", "url": "", "candidates": [], "pages": 0}
        normalized = normalize_url(page_url)
        if not normalized:
            return {"status": "bad_url", "url": "", "candidates": [], "pages": 0}
        if _is_private_host(normalized):
            return {"status": "private_url", "url": "", "candidates": [], "pages": 0}

        host = self._host_of(normalized)
        cache_key = f"{normalized}\n{referer or ''}"
        with self._lock:
            cached = self._result_cache.get(cache_key)
            if cached is not None:
                return dict(cached)
            if self._host_failures.get(host, 0) >= self._host_failure_limit:
                return {"status": "circuit_open", "url": "", "candidates": [], "pages": 0}
            if self._pending >= self._queue_limit:
                return {"status": "busy", "url": "", "candidates": [], "pages": 0}
            self._pending += 1

        t = max(2.0, float(timeout or self.timeout))
        future = None
        submitted = False
        result: Dict[str, Any]
        try:
            future = self._get_executor().submit(self._sniff_job, normalized, referer, t)
            submitted = True
            try:
                result = future.result(timeout=t + 8.0)
            except FutureTimeout:
                # 调用方超时：已排队未执行的任务直接取消并归还额度；
                # 已在运行的任务由 _sniff_job 的 finally 在真正结束后归还。
                if future.cancel():
                    with self._lock:
                        self._pending = max(0, self._pending - 1)
                log_debug(f"[BrowserSniffer] sniff 超时: {normalized[:100]} timeout={t + 8.0:.1f}s")
                result = {"status": "timeout", "url": "", "candidates": [], "pages": 0,
                          "error": "TimeoutError"}
            except Exception as exc:  # noqa: BLE001
                if future.cancel():
                    with self._lock:
                        self._pending = max(0, self._pending - 1)
                log_debug(f"[BrowserSniffer] sniff 异常: {normalized[:100]} "
                          f"err={type(exc).__name__}: {str(exc)[:100]}")
                result = {"status": "timeout", "url": "", "candidates": [], "pages": 0,
                          "error": type(exc).__name__}
        except Exception as exc:  # noqa: BLE001
            log_debug(f"[BrowserSniffer] 提交任务失败: {type(exc).__name__}: {str(exc)[:100]}")
            result = {"status": "error", "url": "", "candidates": [], "pages": 0,
                      "error": type(exc).__name__}
        finally:
            if not submitted:
                with self._lock:
                    self._pending = max(0, self._pending - 1)

        status = str(result.get("status") or "")
        if status == "timeout":
            self._mark_host_failure(normalized)
        with self._lock:
            if len(self._result_cache) > 4096:
                self._result_cache.clear()
            self._result_cache[cache_key] = dict(result)
        return result

    def close(self) -> None:
        with self._lock:
            executor = self._executor
            self._executor = None
        # 先取消排队任务并关闭浏览器/Playwright，避免仍有嗅探任务阻塞在页面操作中，
        # 导致解释器退出时 ThreadPoolExecutor 的非守护线程一直无法 join。
        if executor is not None:
            try:
                executor.shutdown(wait=False, cancel_futures=True)
            except TypeError:  # 兼容不支持 cancel_futures 的旧版本
                executor.shutdown(wait=False)
        for browser in list(self._browsers):
            try:
                browser.close()
            except Exception:
                pass
        for pw in list(self._playwrights):
            try:
                pw.stop()
            except Exception:
                pass
        self._browsers.clear()
        self._playwrights.clear()
        with self._lock:
            self._result_cache.clear()
            self._host_failures.clear()
            self._host_warned.clear()
            self._pending = 0


_sniffer_lock = threading.Lock()
_sniffer: Optional[BrowserSniffer] = None


def get_browser_sniffer(enabled: bool = True, workers: int = 2,
                        timeout: float = 10.0, channel: str = "auto") -> BrowserSniffer:
    """全局单例；配置变更时按新参数重建（旧实例先关闭）。"""
    global _sniffer
    with _sniffer_lock:
        target_timeout = max(2.0, float(timeout))
        target_channel = (channel or "auto").strip().lower()
        if (_sniffer is None or _sniffer.enabled != bool(enabled)
                or _sniffer.workers != max(1, int(workers))
                or _sniffer.timeout != target_timeout
                or _sniffer.channel != target_channel):
            if _sniffer is not None:
                try:
                    _sniffer.close()
                except Exception:
                    pass
            _sniffer = BrowserSniffer(enabled=enabled, workers=workers,
                                     timeout=timeout, channel=channel)
        return _sniffer


def close_browser_sniffer(timeout: float = 3.0) -> None:
    """显式关闭全局嗅探器，供 CLI/调度器在退出前回收线程与浏览器进程。

    Playwright 的 sync API 在某些超时页面收尾时可能卡住；这里用守护线程 + 超时
    等待，保证退出流程不会反过来被 close 本身阻塞。调用方可在超时后强制退出进程。
    """
    global _sniffer
    with _sniffer_lock:
        sniffer = _sniffer
        _sniffer = None
    if sniffer is None:
        return
    done = threading.Event()

    def _close() -> None:
        try:
            sniffer.close()
        except Exception:
            pass
        finally:
            done.set()

    closer = threading.Thread(target=_close, name="browser-sniffer-close", daemon=True)
    closer.start()
    if not done.wait(max(0.1, float(timeout))):
        log_debug("[BrowserSniffer] 关闭超时，交给进程退出强制回收")

