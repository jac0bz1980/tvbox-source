"""js 源运行时 —— 持久化 Node runner。

与旧版“一次 flush 一个进程”不同：现在每个 JsRuntime 对应一个常驻 Node 进程，
同一站点的 init 状态、模块级变量、cookie、local 都能跨 home/category/detail/play/search
复用，行为更接近 FongMi 的 QuickJS 上下文。

协议：stdin/stdout 每行一个 JSON-RPC 响应；进程在 stdin 关闭后退出。
"""

from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import tempfile
import threading
import time
from collections import deque

RUNNER = os.environ.get("SD_NODE_RUNNER") or os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "node_runner", "runner.mjs"
)


class JsRuntimeError(Exception):
    pass


class JsRuntime:
    """js 源运行时：一个站点一个常驻 Node 进程。"""

    def __init__(self, api: str, site_key: str, ext: str, timeout: float = 60.0,
                 api_base: str = ""):
        self.api = api
        self.api_base = api_base or ""
        self.site_key = site_key
        self.ext = ext or ""
        self.timeout = max(1.0, float(timeout))
        self._proc: subprocess.Popen | None = None
        self._stdout_q: queue.Queue = queue.Queue()
        self._stderr_tail: deque[str] = deque(maxlen=200)
        self._seq = 0
        self._closed = False
        self._broken = False
        self._lock = threading.Lock()
        self._stdout_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None

    @staticmethod
    def check_node() -> str:
        node = shutil.which("node")
        if not node:
            raise JsRuntimeError("未找到 node 可执行文件（js 运行时需要 Node.js >= 18）")
        return node

    def _start(self) -> None:
        node = self.check_node()
        env = dict(os.environ)
        env["SD_SITE_KEY"] = self.site_key
        self._stdout_q = queue.Queue()
        self._proc = subprocess.Popen(  # noqa: S603
            [node, "--experimental-vm-modules", RUNNER],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env=env,
            bufsize=1,
        )
        self._stdout_thread = threading.Thread(
            target=self._read_stdout, name="js-runtime-stdout", daemon=True
        )
        self._stderr_thread = threading.Thread(
            target=self._read_stderr, name="js-runtime-stderr", daemon=True
        )
        self._stdout_thread.start()
        self._stderr_thread.start()

    def _read_stdout(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            self._stdout_q.put(None)
            return
        try:
            for line in proc.stdout:
                self._stdout_q.put(line)
        finally:
            self._stdout_q.put(None)

    def _read_stderr(self) -> None:
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        try:
            for line in proc.stderr:
                self._stderr_tail.append(line.rstrip("\r\n"))
        except Exception:  # noqa: BLE001
            pass

    def _ensure_started(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            return
        if self._closed:
            raise JsRuntimeError("js 运行时已关闭")
        if self._proc is not None:
            self._kill()
        self._start()

    def _kill(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass
        try:
            proc.wait(timeout=3)
        except Exception:  # noqa: BLE001
            pass

    def _stderr_text(self, limit: int = 800) -> str:
        return "\n".join(list(self._stderr_tail)[-8:])[-limit:]

    def _send(self, calls: list[tuple[str, dict]]) -> list[dict]:
        with self._lock:
            self._ensure_started()
            proc = self._proc
            if proc is None or proc.stdin is None:
                raise JsRuntimeError("js runner stdin 不可用")
            rids: list[int] = []
            lines: list[str] = []
            for method, params in calls:
                self._seq += 1
                rids.append(self._seq)
                lines.append(json.dumps(
                    {"id": self._seq, "method": method, "params": params},
                    ensure_ascii=False,
                ))
            try:
                proc.stdin.write("\n".join(lines) + "\n")
                proc.stdin.flush()
            except (BrokenPipeError, ValueError) as e:
                self._broken = True
                self._kill()
                raise JsRuntimeError(f"runner 已退出: {e}") from e

            out: list[dict] = []
            for rid in rids:
                deadline = time.monotonic() + self.timeout
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        self._broken = True
                        self._kill()
                        raise JsRuntimeError(
                            f"runner 超时（>{self.timeout:.1f}s）: {self._stderr_text()}"
                        )
                    try:
                        line = self._stdout_q.get(timeout=remaining)
                    except queue.Empty:
                        continue
                    if line is None:
                        self._broken = True
                        self._kill()
                        raise JsRuntimeError(f"runner 已退出: {self._stderr_text()}")
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        resp = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if resp.get("id") != rid:
                        # runner 按顺序返回；遇到错位只丢弃，不阻塞当前请求。
                        continue
                    if resp.get("error"):
                        out.append({"raw": "", "ms": 0, "err": str(resp["error"])})
                    else:
                        out.append(resp.get("result") or {})
                    break
            return out

    def call_many(self, calls: list[tuple[str, dict]]) -> list[dict]:
        """一次往返执行多个调用；进程保持存活，状态不丢。"""
        if self._closed:
            raise JsRuntimeError("js 运行时已关闭")
        if self._broken:
            raise JsRuntimeError("RuntimeTimeout: 运行已因上一调用超时被标记为 broken")
        return self._send(calls)

    def reset(self) -> None:
        """丢弃当前 Node 进程，保留同一 JsRuntime 对象以便上层重新 init。

        典型场景：某一步源码卡死导致 runner 超时。旧对象被标记 broken 后，
        后续所有调用都会被快速判死；这里杀掉进程并清掉 broken/closed，
        由调用方重新发 init 恢复源状态。
        """
        with self._lock:
            self._kill()
            self._closed = False
            self._broken = False
            self._stdout_q = queue.Queue()

    def _rpc(self, method: str, params: dict) -> dict:
        r = self.call_many([(method, params)])
        if not r:
            raise JsRuntimeError("runner 无响应")
        return r[0]

    # ---- 与 PyRuntime 同形的接口 ----

    def init(self, extend: str) -> None:
        r = self._rpc("init", {
            "api": self.api,
            "apiBase": self.api_base,
            "siteKey": self.site_key,
            "ext": self.ext or extend,
        })
        if r.get("err"):
            raise JsRuntimeError(f"init 失败: {r['err']}")

    def home_content(self, flt: bool = True):
        r = self._rpc("call", {"fn": "home", "args": [flt]})
        return r.get("raw"), r.get("ms", 0), r.get("err")

    def home_video_content(self):
        r = self._rpc("call", {"fn": "homeVod", "args": []})
        return r.get("raw"), r.get("ms", 0), r.get("err")

    def category_content(self, tid: str, pg: str, extend: dict):
        r = self._rpc("call", {"fn": "category", "args": [tid, pg, True, extend]})
        return r.get("raw"), r.get("ms", 0), r.get("err")

    def detail_content(self, ids: list[str]):
        # FongMi detailContent 收到完整数组，不是单个 id
        r = self._rpc("call", {"fn": "detail", "args": [list(ids)]})
        return r.get("raw"), r.get("ms", 0), r.get("err")

    def search_content(self, key: str, quick: bool, pg: str | None = None):
        # FongMi 的 searchContent 始终可收到第三个参数
        args = [key, quick, pg or "1"]
        r = self._rpc("call", {"fn": "search", "args": args})
        return r.get("raw"), r.get("ms", 0), r.get("err")

    def player_content(self, flag: str, ep_id: str, vip_flags: list | None = None):
        r = self._rpc("call", {"fn": "play", "args": [flag, ep_id, vip_flags or []]})
        return r.get("raw"), r.get("ms", 0), r.get("err")

    def proxy(self, params: dict):
        # 9978 /proxy 无内层 url 时，由本地服务回调源的 proxy(params)。
        r = self._rpc("call", {"fn": "proxy", "args": [params or {}]})
        return r.get("raw"), r.get("ms", 0), r.get("err")

    def eval(self, source: str, options: dict | None = None) -> dict:
        """FongMi JsAdapter.eval 的桌面入口：在独立 runner 上下文执行 JS。"""
        return self._rpc("eval", {
            "source": str(source),
            "options": options or {},
            "siteKey": self.site_key,
        })

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        proc = self._proc
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
            proc.wait(timeout=3)
        except Exception:  # noqa: BLE001
            self._kill()
        finally:
            self._proc = None

    def destroy(self) -> None:
        # 先让源执行 destroy，再关闭常驻进程。
        if not self._broken and not self._closed:
            try:
                self._rpc("destroy", {})
            except Exception:  # noqa: BLE001
                pass
        self.close()

    def __del__(self):
        try:
            self._kill()
        except Exception:  # noqa: BLE001
            pass


def write_temp_source(code: str, suffix: str = ".js") -> str:
    fd, path = tempfile.mkstemp(suffix=suffix)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(code)
    return path
