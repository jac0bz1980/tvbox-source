"""js 源运行时 —— 通过 Node.js 子进程驱动 quickjs 同构 runner。"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile

RUNNER = os.environ.get("SD_NODE_RUNNER") or os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "node_runner", "runner.mjs"
)


class JsRuntimeError(Exception):
    pass


class JsRuntime:
    """js 源运行时：把调用请求序列化传给 node_runner/runner.mjs（quickjs 同构桥）。

    协议为「批量模式」：runner 启动后 readFileSync(0) 一次性读入全部请求（到 EOF），
    逐条处理后逐行输出响应。因此 Python 侧必须一次写完全部请求再关闭 stdin，
    然后逐行读取响应 —— 不能做交互式逐条 readline（会死锁在等待 EOF）。
    """

    def __init__(self, api: str, site_key: str, ext: str, timeout: float = 60.0):
        self.api = api
        self.site_key = site_key
        self.ext = ext or ""
        self.timeout = timeout
        self._proc: subprocess.Popen | None = None
        self._seq = 0
        self._pending: list[dict] = []   # 待发送请求（批量模式：先攒齐再一次写）
        self._last_stderr: str = ""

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
        self._proc = subprocess.Popen(  # noqa: S603
            [node, "--experimental-vm-modules", RUNNER],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", env=env,
        )
        # 注意：不能在这里清 _seq/_pending —— _start 可能在 _flush_and_read 内被调用，此时 pending 已入队

    def _enqueue(self, method: str, params: dict) -> int:
        self._seq += 1
        self._pending.append({"id": self._seq, "method": method, "params": params})
        return self._seq

    def _flush_and_read(self) -> dict[int, dict]:
        """把 pending 请求一次性写入并关闭 stdin，然后收集全部响应。

        用 communicate(payload, timeout) 做一次原子往返：它负责写 stdin、关 stdin、
        并行读 stdout/stderr，并在超时后强制回收子进程。不能用
        `for line in proc.stdout` 手写循环 —— 那种读法在 Windows 上没有任何超时保护，
        一旦 runner（或它 spawn 的 node 子进程）卡住，父进程会永久阻塞。
        """
        if self._proc is None:
            self._start()
        proc = self._proc
        self._proc = None
        payload = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in self._pending)
        self._pending = []

        stdout, stderr = "", ""
        timed_out = False
        try:
            stdout, stderr = proc.communicate(payload, timeout=float(self.timeout) + 5)
        except subprocess.TimeoutExpired:
            timed_out = True
            proc.kill()
            try:
                stdout, stderr = proc.communicate(timeout=10)
            except Exception:  # noqa: BLE001
                pass
        except (BrokenPipeError, ValueError) as e:
            raise JsRuntimeError(f"runner 已退出: {e}") from e

        self._last_stderr = stderr or ""
        responses: dict[int, dict] = {}
        for line in (stdout or "").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                resp = json.loads(line)
            except json.JSONDecodeError:
                continue
            responses[resp.get("id")] = resp

        if timed_out and not responses:
            raise JsRuntimeError(
                f"runner 超时（>{float(self.timeout)}s）: {(stderr or '')[-800:]}"
            )
        return responses

    def _rpc(self, method: str, params: dict) -> dict:
        """单条 RPC：入队 → flush → 取本条响应（批量协议下的语义封装）。

        批量协议下 runner 读到 EOF 才处理，stdin 关闭后进程退出 —— 因此每条 RPC
        都要用新进程（_start→enqueue→flush→read→回收），多步调用请用 call_many。
        """
        if self._proc is not None and self._proc.poll() is None:
            # 上一轮的进程 stdin 已关闭，无法复用 —— 回收
            try:
                self._proc.terminate()
            except Exception:  # noqa: BLE001
                pass
            self._proc = None
        rid = self._enqueue(method, params)
        responses = self._flush_and_read()
        resp = responses.get(rid)
        if resp is None:
            err = ((self._last_stderr or "").strip()[-800:]) or "无响应"
            raise JsRuntimeError(f"runner 无响应（method={method}）: {err}")
        if resp.get("error"):
            raise JsRuntimeError(str(resp["error"]))
        return resp["result"]

    def call_many(self, calls: list[tuple[str, dict]]) -> list[dict]:
        """批量 RPC：一次往返执行多个调用，按顺序返回 result 列表（出错项 err 体现）。"""
        rids = [self._enqueue(m, p) for m, p in calls]
        responses = self._flush_and_read()
        out: list[dict] = []
        stderr_tail = (self._last_stderr or "").strip()[-600:]
        for rid in rids:
            resp = responses.get(rid)
            if resp is None:
                out.append({"raw": "", "ms": 0,
                            "err": "runner 无响应" + (f": {stderr_tail}" if stderr_tail else "")})
            elif resp.get("error"):
                out.append({"raw": "", "ms": 0, "err": str(resp["error"])})
            else:
                out.append(resp["result"])
        return out

    # ---- 与 PyRuntime 同形的接口 ----

    def init(self, extend: str) -> None:
        self._rpc("init", {"api": self.api, "siteKey": self.site_key, "ext": self.ext or extend})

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
        r = self._rpc("call", {"fn": "detail", "args": [ids[0] if ids else ""]})
        return r.get("raw"), r.get("ms", 0), r.get("err")

    def search_content(self, key: str, quick: bool, pg: str | None = None):
        args = [key, quick] + ([pg] if pg and pg != "1" else [])
        r = self._rpc("call", {"fn": "search", "args": args})
        return r.get("raw"), r.get("ms", 0), r.get("err")

    def player_content(self, flag: str, ep_id: str, vip_flags: list | None = None):
        r = self._rpc("call", {"fn": "play", "args": [flag, ep_id, vip_flags or []]})
        return r.get("raw"), r.get("ms", 0), r.get("err")

    def destroy(self) -> None:
        # 批量协议下无常驻进程可销毁（每轮 flush 后 _proc=None）；尽力回收残留
        if self._proc:
            try:
                self._proc.terminate()
            except Exception:  # noqa: BLE001
                pass
            self._proc = None


def write_temp_source(code: str, suffix: str = ".js") -> str:
    fd, path = tempfile.mkstemp(suffix=suffix)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(code)
    return path
