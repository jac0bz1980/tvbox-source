"""可选的无头浏览器嗅探器（Playwright）。

用途：
- parse type=0 的 WebView/嗅探类解析器，单靠 HTTP 正则无法证明能出流；
- VideoProbe / T4Probe / FourKProbe 的正则嗅探失败时，用真实浏览器加载播放页，
  捕获 m3u8 / mp4 / flv 请求或 video/source 地址，作为兜底。

设计约束：
- Playwright 是可选依赖：未安装、浏览器未安装或启动失败时，自动降级为 disabled，
  不影响主流程；
- 浏览器实例按工作线程懒加载，最多 workers 个，避免每条 URL 都启动 Chrome；
- 同一个页面只取最高优先级媒体地址；结果带 status，上层据此决定是否标记 sniff_failed；
- 只允许 http/https，跳过 localhost / 内网地址。
"""
from __future__ import annotations

import atexit
import re
import threading
import time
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


def _is_http(url: str) -> bool:
    return str(url or "").lower().startswith(("http://", "https://"))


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


_PROBE_HOOK_JS = r"""
(() => {
  if (window.__tvboxProbeHooked) { return; }
  window.__tvboxProbeHooked = true;
  const log = window.__tvboxProbeLog = [];
  const LIMIT = 60;
  const BODY_MAX = 200 * 1024;
  const push = (kind, url, body) => {
    try {
      if (log.length >= LIMIT) { return; }
      log.push({kind: String(kind || ''), url: String(url || ''),
                body: (typeof body === 'string' ? body.slice(0, BODY_MAX) : '')});
    } catch (e) {}
  };
  try {
    const X = window.XMLHttpRequest;
    if (X && X.prototype) {
      const oOpen = X.prototype.open;
      const oSend = X.prototype.send;
      X.prototype.open = function (m, u) {
        try { this.__tvUrl = u; } catch (e) {}
        return oOpen.apply(this, arguments);
      };
      X.prototype.send = function () {
        try {
          this.addEventListener('load', () => {
            try {
              let body = '';
              if (this.responseType === '' || this.responseType === 'text') {
                body = this.responseText || '';
              } else if (this.responseType === 'json') {
                body = JSON.stringify(this.response || '');
              }
              push('xhr', this.responseURL || this.__tvUrl, body);
            } catch (e) {}
          });
        } catch (e) {}
        return oSend.apply(this, arguments);
      };
    }
  } catch (e) {}
  try {
    const of = window.fetch;
    if (of) {
      window.fetch = function () {
        const url = (arguments[0] && arguments[0].url) || arguments[0];
        const p = of.apply(this, arguments);
        try {
          p.then((r) => {
            try {
              r.clone().text().then((t) => push('fetch', (r && r.url) || url, t)).catch(() => {});
            } catch (e) {}
          }).catch(() => {});
        } catch (e) {}
        return p;
      };
    }
  } catch (e) {}
  try {
    const d = Object.getOwnPropertyDescriptor(HTMLMediaElement.prototype, 'src');
    if (d && d.set) {
      Object.defineProperty(HTMLMediaElement.prototype, 'src', {
        configurable: true,
        get: function () { return d.get.call(this); },
        set: function (v) {
          try { push('src', v, ''); } catch (e) {}
          return d.set.call(this, v);
        }
      });
    }
  } catch (e) {}
  try {
    const JP = JSON.parse;
    JSON.parse = function (text, reviver) {
      try {
        if (typeof text === 'string' && text.length < 200000) { push('json', '', text); }
      } catch (e) {}
      return JP.apply(this, arguments);
    };
  } catch (e) {}
  try {
    const ab = window.atob;
    window.atob = function (s) {
      const out = ab.call(window, s);
      try { if (typeof out === 'string' && out.length < 200000) { push('b64', '', out); } } catch (e) {}
      return out;
    };
  } catch (e) {}
  try {
    let _Hls;
    Object.defineProperty(window, 'Hls', {
      configurable: true,
      get: function () { return _Hls; },
      set: function (v) {
        _Hls = v;
        try {
          if (v && v.prototype && v.prototype.loadSource && !v.prototype.__tvHooked) {
            const o = v.prototype.loadSource;
            v.prototype.loadSource = function (u) {
              try { push('hls', u, ''); } catch (e) {}
              return o.apply(this, arguments);
            };
            v.prototype.__tvHooked = true;
          }
        } catch (e) {}
      }
    });
  } catch (e) {}
  return true;
})();
"""


class BrowserSniffer:
    """Playwright Chrome 嗅探池。"""

    def __init__(self, enabled: bool = True, workers: int = 2, timeout: float = 10.0,
                 channel: str = "chrome"):
        self.enabled = bool(enabled)
        self.workers = max(1, int(workers))
        self.timeout = max(2.0, float(timeout))
        self.channel = (channel or "chrome").strip().lower()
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
        # 阈值 3：type0 一条会为同一 host 发起 2 个样本 × ≤2 层 iframe 的嗅探，
        # 阈值 2 时只要两次调用撞上短预算超时就被整 host 熔断，随后同域条目
        # 全部记 browser_timeout（实测丢过 alive）。
        self._host_failure_limit = 3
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
        """线程内懒加载 Playwright + Chrome；失败后全局降级。"""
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
            # 默认强制系统 Google Chrome：带 H.264/AAC，减少“页面有 video 但
            # video_ok=false”的误判。Chrome 桌面版仍不原生播 HLS，HLS 最终以
            # _check_media/ffprobe 为准。
            # auto 仅用于多架构镜像：Chrome 缺失时按 Edge→Chromium 兼容；
            # chromium 是显式回退，不再作为默认。
            candidates = {
                "auto": ("chrome", "msedge", None),
                "chrome": ("chrome",),
                "msedge": ("msedge",),
                "chromium": (None,),
            }.get(self.channel, ("chrome",))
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
                        log_warn("[BrowserSniffer] 使用 Playwright 内置 Chromium（无 H.264/AAC）")
                    break
                except Exception as exc:  # noqa: BLE001
                    last_exc = exc
                    continue
            if browser is None:
                raise last_exc or RuntimeError(f"no usable browser channel: {self.channel}")
            local.pw = pw
            local.browser = browser
            with self._lock:
                self._playwrights.append(pw)
                self._browsers.append(browser)
            return browser
        except Exception as exc:  # noqa: BLE001
            self._disable(f"Chrome 启动失败: {exc}")
            return None

    def warmup(self, timeout: float = 30.0) -> bool:
        """预先启动浏览器，把冷启动成本从第一次真实嗅探里挪出来。

        冷启动（启动 Chrome + 创建 context + 打开首个 page）在慢机器上要 10s 量级，
        如果它落在第一次 sniff 的超时预算里，会被记成 timeout，连续几次就触发 host
        熔断，进而把"站点没问题"误判成"样本失效"。样本刷新这类批量任务应先调用本方法。
        """
        if not self.available:
            return False
        box: Dict[str, Any] = {"ok": False}

        def _job() -> None:
            try:
                browser = self._get_browser()
                if browser is None:
                    return
                ctx = browser.new_context()
                try:
                    page = ctx.new_page()
                    try:
                        page.goto("about:blank", timeout=15000)
                    finally:
                        page.close()
                finally:
                    ctx.close()
                box["ok"] = True
            except Exception as exc:  # noqa: BLE001
                log_debug(f"[BrowserSniffer] warmup 失败: {type(exc).__name__}: {exc}")

        try:
            future = self._get_executor().submit(_job)
            future.result(timeout=timeout)
        except Exception:  # noqa: BLE001
            pass
        return bool(box.get("ok"))

    def _sniff_in_thread(self, page_url: str, referer: str, timeout: float,
                         nav_timeout: Optional[float] = None) -> Dict[str, Any]:
        browser = self._get_browser()
        if browser is None:
            return {"status": "disabled", "url": "", "candidates": []}

        candidates: List[str] = []
        lock = threading.Lock()
        final_url = page_url
        videos: List[Dict[str, Any]] = []
        body_responses: List[Any] = []

        def _add(raw: str) -> bool:
            if not raw:
                return False
            cand = _normalize_candidate(raw, page_url)
            if not cand:
                return False
            with lock:
                if cand not in candidates and len(candidates) < _MAX_CANDIDATES:
                    candidates.append(cand)
                    return True
            return False

        context = None
        page = None
        timed_out = False
        codec_h264, codec_hls = "", ""
        cookie_header = ""
        media_check: Dict[str, Any] = {}
        hook_hits = 0
        try:
            context = browser.new_context(
                user_agent=_UA,
                ignore_https_errors=True,
                viewport={"width": 1280, "height": 720},
                extra_http_headers={"Referer": referer} if referer else None,
            )
            page = context.new_page()
            page.set_default_timeout(int(timeout * 1000))
            # 页面内 hook：一大批解析器（爱奇艺/优酷类中转页、hls.js 播放器）不在
            # 网络层暴露地址——它们先 fetch/XHR 拿 JSON，或直接把地址赋给
            # <video>.src / loadSource。Playwright 的 request 事件只能看到部分，
            # blob:/相对拼接/二次加密的地址完全看不到。这里在页面上下文里记录
            # 一份日志，页面稳定后由 Python 侧统一抽取。
            try:
                page.add_init_script(_PROBE_HOOK_JS)
            except Exception:
                pass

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
            t_nav = time.monotonic()
            # 导航超时与整体等待分离：解析器页面首包通常是 1~3s（慢的 5s），
            # 真正花时间的是"等播放器算出地址"。旧实现两者共用一个 timeout，
            # 让外层一次就能吃掉 10s 导航 + 8s 等待 + 8s 自校验，一条 type0
            # 跑两个样本必然撞 40s 硬上限。这里导航单独限时（nav_timeout）。
            nav_to = float(nav_timeout or timeout)
            # 导航下限 3s、上限 5s：分层预算下 timeout 可能只有 6~7s，若 nav 按
            # 比例缩到 2.4s，大量正常站点会"导航超时"被记 browser_timeout。
            nav_to = max(3.0, min(5.0, nav_to))
            nav_to = min(nav_to, float(timeout))
            try:
                page.goto(page_url, wait_until="domcontentloaded",
                          timeout=int(nav_to * 1000))
            except Exception as exc:  # noqa: BLE001
                if "timeout" in str(exc).lower():
                    timed_out = True
            final_url = page.url or page_url

            # 自适应等待：旧实现写死 3.5s（min(3500, timeout*350)），与 timeout 无关，
            # 而解析器典型链路"壳页→解析 API→解密→拼 m3u8"要 5~15s，导致大范围
            # browser_no_media 误判。改成每 200ms 检查一次媒体候选，出现即返回，
            # 上限 = min(timeout*0.8, 8)s，并记录 first_media_ms 供归因。
            wait_cap = max(3.0, min(8.0, float(timeout) * 0.8))
            deadline = t_nav + wait_cap
            first_media_ms = -1
            kicked = False
            kick_at = t_nav + max(1.2, wait_cap * 0.35)
            # 页面里既没有 video 元素、也没有任何媒体候选：继续等只是在烧预算
            # （全量里 36 条 browser_no_media 每条要白等 8s）。踢一次之后再给 2s
            # 宽限（有些壳页是点击后才创建播放器），仍为空就提前收尾。
            empty_since = -1.0
            break_now = False
            while time.monotonic() < deadline:
                with lock:
                    n_cand = len(candidates)
                if n_cand > 0:
                    first_media_ms = int((time.monotonic() - t_nav) * 1000)
                    # 已经拿到候选后再给 600ms，让播放器把 m3u8 主清单等补齐
                    page.wait_for_timeout(600)
                    break
                # 很多壳页要等用户点播放才发媒体请求；等候窗口过半仍无候选时，
                # 主动触发一次 video.play() / 点播放按钮，再继续轮询。
                if not kicked and time.monotonic() >= kick_at:
                    kicked = True
                    try:
                        state = page.evaluate(
                            """() => {
                                const vs = document.querySelectorAll('video');
                                for (const v of vs) {
                                    try { v.muted = true; const p = v.play(); if (p && p.catch) p.catch(() => {}); } catch (e) {}
                                }
                                const sel = ['.vjs-big-play-button', '.play-btn', '.player-play',
                                             '[class*=play-btn]', '[id*=play] button'];
                                for (const s of sel) {
                                    const el = document.querySelector(s);
                                    if (el && el.click) { try { el.click(); break; } catch (e) {} }
                                }
                                const html = (document.documentElement && document.documentElement.innerHTML || '').slice(0, 200000);
                                const hint = /\\.m3u8|\\.mp4|\\.flv|mpegurl|player|hls/i.test(html);
                                return {
                                    videos: vs.length,
                                    iframes: document.querySelectorAll('iframe').length,
                                    hint: hint
                                };
                            }""") or {}
                        # 只对"确定的空壳页"早退：没有 video、没有 iframe、HTML 里也找不到
                        # 任何播放器/媒体线索（说明点开也拿不到东西）。有 video 或有线索的
                        # 页面仍等满窗口，避免把 5s 后才出流的慢站判成 browser_no_media。
                        frames_n = int(state.get("iframes") or 0)
                        if int(state.get("videos") or 0) == 0 and frames_n > 0:
                            # 纯壳页：真正的播放器在 iframe 里，上层会单独嗅探该 frame，
                            # 本层继续等只会白烧预算 → 立即收尾。
                            empty_since = time.monotonic()
                            break_now = True
                        elif (int(state.get("videos") or 0) == 0
                                and frames_n == 0
                                and not state.get("hint")):
                            empty_since = time.monotonic()
                    except Exception:
                        pass
                if break_now:
                    break
                if empty_since > 0 and time.monotonic() - empty_since > 2.0:
                    with lock:
                        if candidates:
                            first_media_ms = int((time.monotonic() - t_nav) * 1000)
                    break
                page.wait_for_timeout(200)
            if first_media_ms < 0:
                with lock:
                    if candidates:
                        first_media_ms = int((time.monotonic() - t_nav) * 1000)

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
            # Chrome 因 HLS 限制没发出媒体请求”的 case。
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

            # 页面内 hook 日志（XHR/fetch/video.src/JSON.parse/atob/hls.js）：覆盖网络层
            # 看不到的地址，例如 hls.js 的 loadSource、blob 之前的原始地址、二次拼接的 m3u8。
            # 注意：add_init_script 对每个 frame 各注入一次，日志自然分帧存放；
            # 只读主 frame 会让"播放器在 iframe 里"的站点 hook 命中恒为 0（历史观测到 0 次即此因）。
            hook_hits = 0
            hook_log: List[Dict[str, Any]] = []
            frames_iter: List[Any] = []
            try:
                frames_iter = list(page.frames)
            except Exception:
                frames_iter = []
            if not frames_iter:
                frames_iter = [page]
            for fr in frames_iter[:12]:
                try:
                    rows = fr.evaluate(
                        "() => (window.__tvboxProbeLog || []).slice(0, 60)") or []
                except Exception:
                    continue
                for row in rows:
                    if isinstance(row, dict):
                        hook_log.append(row)
            for row in hook_log[:200]:
                if not isinstance(row, dict):
                    continue
                u = str(row.get("url") or "")
                if u and _media_score(u) > 0 and _add(u):
                    hook_hits += 1
                body = str(row.get("body") or "")
                if not body:
                    continue
                for cand in _extract_media_from_text(body[:256 * 1024], page_url):
                    if _add(cand):
                        hook_hits += 1

            # 页面脚本里未发请求但写进 HTML/JSON 的直链，再做一次文本兜底
            try:
                text = page.content() or ""
                for cand in _extract_media_from_text(text):
                    _add(cand)
            except Exception:
                pass

            # iframe 壳页：jx 类解析器常见"外层只有 <iframe src=...>"，真播放器在里层。
            # 这里把已加载子帧 URL 和未加载 iframe 的 src 都收集出来，交给上层二次嗅探。
            iframe_urls: List[str] = []
            try:
                for fr in page.frames:
                    fu = str(getattr(fr, "url", "") or "")
                    if fu and fu != page_url and _is_http(fu) and fu not in iframe_urls:
                        iframe_urls.append(fu)
            except Exception:
                pass
            try:
                html = page.content() or ""
                for m in re.finditer(
                        r"""<iframe[^>]+src\s*=\s*["']([^"']+)["']""", html, re.I):
                    src = _normalize_candidate(m.group(1), final_url or page_url)
                    if src and src not in iframe_urls and _is_http(src):
                        iframe_urls.append(src)
            except Exception:
                pass

            # 在浏览器上下文里自校验首包：解析器拿到的地址常带一次性签名/防盗链，
            # requests 裸请求会 403，而 context.request 复用同一 Cookie/UA，能判真伪。
            # 先 HEAD 拿 content-type，只有 m3u8 才 GET 正文（避免把 mp4 整个拉下来）。
            try:
                best_now, best_rank_now = "", 0
                with lock:
                    for u in candidates:
                        r = _media_score(u)
                        if r > best_rank_now:
                            best_now, best_rank_now = u, r
                if best_now:
                    mk_headers = {"Referer": final_url or page_url}
                    to = int(min(timeout, 5) * 1000)
                    h = context.request.head(best_now, timeout=to, headers=mk_headers)
                    ctype = (h.headers.get("content-type") or "").lower()
                    body = ""
                    if "mpegurl" in ctype or ".m3u8" in best_now.lower():
                        g = context.request.get(best_now, timeout=to, headers=mk_headers)
                        body = (g.text() or "")[:1024]
                    media_check = {"status": int(h.status), "ctype": ctype,
                                   "head": body[:512], "url": best_now}
            except Exception as exc:  # noqa: BLE001
                media_check = {"error": type(exc).__name__}

            # 浏览器里的会话 Cookie 是校验防盗链媒体的关键：不少 CDN 对页面正常
            # （浏览器带了 Cookie）而对裸请求返回 403。这里把它带回去给 HTTP 校验。
            try:
                ck = context.cookies() or []
                cookie_header = "; ".join(
                    f"{c.get('name')}={c.get('value')}" for c in ck
                    if c.get("name") and c.get("value") is not None)[:2000]
            except Exception:
                cookie_header = ""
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
            "hook_hits": hook_hits,
            "iframe_urls": iframe_urls[:6],
            "cookies": cookie_header,
            "media_check": media_check,
            "first_media_ms": first_media_ms,
            "wait_ms": int(min(wait_cap, max(0.0, (time.monotonic() - t_nav))) * 1000),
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

    def _sniff_job(self, page_url: str, referer: str, timeout: float,
                   nav_timeout: Optional[float] = None,
                   job_state: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """执行一次嗅探，并在真正结束时释放并发额度。

        ``sniff()`` 的 future 超时只代表调用方不再等待，浏览器线程可能还在收尾。
        因此 pending 必须在工作线程结束时扣减，否则排队额度会被提前释放，
        造成大量已超时的页面任务继续堆积。

        job_state 记录"真正开始执行"的时刻：调用方拿到的超时里有一部分只是
        在等空闲 worker，不该算成站点超时（否则 pool 一满就整片 browser_timeout）。
        """
        if job_state is not None:
            job_state["started"] = True
            job_state["t0"] = time.monotonic()
        try:
            return self._sniff_in_thread(page_url, referer, timeout, nav_timeout)
        finally:
            with self._lock:
                self._pending = max(0, self._pending - 1)

    def sniff(self, page_url: str, referer: str = "", timeout: Optional[float] = None,
              nav_timeout: Optional[float] = None) -> Dict[str, Any]:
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
        job_state: Dict[str, Any] = {"started": False, "t0": 0.0}
        try:
            future = self._get_executor().submit(
                self._sniff_job, normalized, referer, t, nav_timeout, job_state)
            submitted = True
            try:
                result = future.result(timeout=t + 8.0)
            except FutureTimeout:
                # 调用方超时：已排队未执行的任务直接取消并归还额度；
                # 已在运行的任务由 _sniff_job 的 finally 在真正结束后归还。
                if future.cancel():
                    with self._lock:
                        self._pending = max(0, self._pending - 1)
                if not job_state.get("started"):
                    # 只是没抢到 worker：这是池拥塞，不是站点超时。返回 busy，
                    # 让上层按既有退避重试，避免把排队时间记成 browser_timeout。
                    log_debug(f"[BrowserSniffer] 排队超时(未执行): {normalized[:100]} "
                              f"pending={self._pending}/{self._queue_limit}")
                    result = {"status": "busy", "url": "", "candidates": [], "pages": 0,
                              "error": "queue_timeout"}
                else:
                    log_debug(f"[BrowserSniffer] sniff 超时: {normalized[:100]} "
                              f"timeout={t + 8.0:.1f}s")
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
        # 只有"用满预算"的超时才算 host 故障：调用方主动压缩预算（分层预算下
        # 第二样本只有 6~7s）时的超时是预算决策，不是站点问题，计入会误熔断。
        if status == "timeout" and t >= 8.0:
            self._mark_host_failure(normalized)
        # 失败结果不缓存：超时/繁忙缓存下来会让同域后续条目直接命中"timeout"，
        # 把一次拥塞放大成一片 browser_timeout。
        cacheable = status not in ("timeout", "busy", "error")
        with self._lock:
            if cacheable:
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
                        timeout: float = 10.0, channel: str = "chrome") -> BrowserSniffer:
    """全局单例；配置变更时按新参数重建（旧实例先关闭）。"""
    global _sniffer
    with _sniffer_lock:
        target_timeout = max(2.0, float(timeout))
        target_channel = (channel or "chrome").strip().lower()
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

