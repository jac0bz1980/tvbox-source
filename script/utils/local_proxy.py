"""桌面探针的本地 9978 /proxy 服务。

FongMi 的 `proxyUrl()` 返回 http://127.0.0.1:9978/proxy?...；Android 端由 App
自己提供该服务。桌面探针此前只生成 URL、没有监听，所以源把 proxy URL 当播放地址
时无法验证。这里补一个最小可用的本地服务：

- `url=` 参数：直接转发内层地址，透传 header/headers/cookie，保留状态码/内容类型/Range。
- 无 `url` 参数：按 siteKey 调注册的运行时 resolver（JS/Python 的 proxy(params)），
  把 FongMi 的 [status, contentType, body] / {code, headers, content} 写回。

服务默认监听 127.0.0.1:9978；端口被占用时回退随机端口，并通过
SD_PROXY_BASE 让当前进程的 JS/Python 运行时指向实际地址。
"""

from __future__ import annotations

import json
import os
import threading
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 9978

_lock = threading.Lock()
_server: ThreadingHTTPServer | None = None
_base_url = ""
_resolvers: dict[str, Callable[[dict], object]] = {}
_hop_headers = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade",
}


def _query_dict(query: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for key, value in urllib.parse.parse_qsl(query or "", keep_blank_values=True):
        out[str(key)] = str(value or "")
    return out


def _headers_from_query(query: dict[str, str]) -> dict[str, str]:
    headers: dict[str, str] = {}
    for key in ("headers", "header"):
        raw = query.get(key)
        if not raw:
            continue
        try:
            value = json.loads(raw)
        except Exception:  # noqa: BLE001
            continue
        if isinstance(value, dict):
            for name, item in value.items():
                if isinstance(item, (str, int, float, bool)):
                    headers[str(name)] = str(item)
    cookie = query.get("cookie") or query.get("cookies")
    if cookie:
        headers.setdefault("Cookie", cookie)
    return headers


def _normalize_proxy_result(result: object) -> tuple[int, str, dict[str, str], bytes]:
    status = 200
    content_type = "application/octet-stream"
    headers: dict[str, str] = {}
    body: object = b""
    if isinstance(result, (list, tuple)) and len(result) >= 3:
        try:
            status = int(result[0])
        except Exception:  # noqa: BLE001
            status = 200
        content_type = str(result[1] or content_type)
        body = result[2]
        if status in (301, 302, 303, 307, 308) and isinstance(body, str) and body.startswith(("http://", "https://")):
            headers["Location"] = body
    elif isinstance(result, dict):
        status = int(result.get("code") or result.get("status") or 200)
        raw_headers = result.get("headers") or {}
        header_map = {str(k).lower(): v for k, v in raw_headers.items()} if isinstance(raw_headers, dict) else {}
        content_type = str(
            result.get("contentType")
            or header_map.get("content-type")
            or content_type
        )
        headers.update({str(k): str(v) for k, v in header_map.items() if isinstance(v, (str, int, float, bool))})
        body = result.get("content", b"")
    elif isinstance(result, (bytes, bytearray)):
        body = bytes(result)
    elif isinstance(result, str):
        body = result.encode("utf-8")
    if isinstance(body, (bytes, bytearray)):
        data = bytes(body)
    elif isinstance(body, list) and all(isinstance(x, int) and not isinstance(x, bool) and 0 <= x <= 255 for x in body):
        data = bytes(body)
    elif body is None:
        data = b""
    else:
        data = str(body).encode("utf-8")
    return status, content_type, headers, data


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # noqa: D401
        return

    def _send(self, status: int, content_type: str, headers: dict[str, str], body: bytes, head: bool = False):
        self.send_response(status)
        for name, value in headers.items():
            if name.lower() in _hop_headers or name.lower() in ("content-length", "content-type", "connection"):
                continue
            self.send_header(name, value)
        self.send_header("Content-Type", content_type or "application/octet-stream")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.close_connection = True
        self.end_headers()
        self._headers_sent = True
        if not head and body:
            try:
                self.wfile.write(body)
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

    def do_HEAD(self):
        self._handle(head=True)

    def do_GET(self):
        self._handle(head=False)

    def _handle(self, head: bool = False):
        self._headers_sent = False
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path.rstrip("/") not in ("/proxy", ""):
            self._send(404, "text/plain; charset=utf-8", {}, b"Not Found", head)
            return
        query = _query_dict(parsed.query)
        inner = query.get("url") or ""
        if inner:
            self._forward(inner, query, head)
            return
        site_key = query.get("siteKey") or query.get("sitekey") or ""
        resolver = _resolvers.get(site_key)
        if resolver is None:
            self._send(502, "text/plain; charset=utf-8", {}, b"proxy resolver unavailable", head)
            return
        try:
            result = resolver(query)
        except Exception as e:  # noqa: BLE001
            self._send(502, "text/plain; charset=utf-8", {}, f"proxy resolver failed: {e}".encode("utf-8"), head)
            return
        status, content_type, headers, body = _normalize_proxy_result(result)
        self._send(status, content_type, headers, body, head)

    def _forward(self, url: str, query: dict[str, str], head: bool):
        headers = _headers_from_query(query)
        # 播放器访问 9978 时会带 Range/UA；这些请求头属于内层媒体请求，
        # 必须继续转发，否则 ts/mp4 的分段请求会退化成整文件 200。
        for name in ("Range", "User-Agent", "Accept", "Accept-Language", "Referer"):
            value = self.headers.get(name)
            if value and not any(key.lower() == name.lower() for key in headers):
                headers[name] = value
        try:
            request = urllib.request.Request(url, headers=headers, method="HEAD" if head else "GET")
            with urllib.request.urlopen(request, timeout=15) as resp:  # noqa: S310
                status = int(getattr(resp, "status", None) or resp.getcode() or 200)
                response_headers = dict(resp.headers)
                content_type = resp.headers.get("Content-Type") or "application/octet-stream"
                if head:
                    self._send(status, content_type, response_headers, b"", True)
                    return
                # 转发保持流式：不把整段 m3u8/ts 读进内存。
                length = resp.headers.get("Content-Length")
                self.send_response(status)
                for name, value in response_headers.items():
                    if name.lower() in _hop_headers or name.lower() in ("content-length", "connection"):
                        continue
                    self.send_header(name, value)
                self.send_header("Content-Type", content_type)
                if length and length.isdigit():
                    self.send_header("Content-Length", length)
                else:
                    self.send_header("Connection", "close")
                self.close_connection = True
                self.end_headers()
                self._headers_sent = True
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                self.wfile.flush()
        except urllib.error.HTTPError as e:
            try:
                body = b"" if head else e.read(131072)
                content_type = (e.headers or {}).get("Content-Type") or "text/plain; charset=utf-8"
            except Exception:  # noqa: BLE001
                body, content_type = b"", "text/plain; charset=utf-8"
            self._send(int(e.code or 502), content_type, dict(e.headers or {}), body, head)
        except Exception as e:  # noqa: BLE001
            if self._headers_sent:
                return
            self._send(502, "text/plain; charset=utf-8", {}, f"proxy forward failed: {e}".encode("utf-8"), head)


class _ProxyServer(ThreadingHTTPServer):
    # Windows 的 SO_REUSEADDR 允许重复绑定同一端口，会让两个进程争抢 9978。
    # 这里显式关闭复用：端口被占用时走随机端口回退，避免代理请求落到别的进程。
    allow_reuse_address = False
    daemon_threads = True


def _start(port: int = DEFAULT_PORT, host: str = DEFAULT_HOST) -> ThreadingHTTPServer:
    try:
        server = _ProxyServer((host, port), _Handler)
    except OSError:
        if port != 0:
            server = _ProxyServer((host, 0), _Handler)
        else:
            raise
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, name="sd-local-proxy", daemon=True)
    thread.start()
    return server


def ensure_started() -> str:
    global _server, _base_url
    with _lock:
        if _server is not None:
            return _base_url
        _server = _start()
        _base_url = f"http://{DEFAULT_HOST}:{_server.server_address[1]}"
        os.environ["SD_PROXY_BASE"] = _base_url
        return _base_url


def base_url() -> str:
    return ensure_started()


def register_resolver(site_key: str, resolver: Callable[[dict], object]) -> None:
    if site_key:
        _resolvers[str(site_key)] = resolver


def unregister_resolver(site_key: str) -> None:
    if site_key:
        _resolvers.pop(str(site_key), None)


def shutdown() -> None:
    global _server, _base_url
    with _lock:
        server, _server = _server, None
        _base_url = ""
        if server is not None:
            try:
                server.shutdown()
            except Exception:  # noqa: BLE001
                pass
            try:
                server.server_close()
            except Exception:  # noqa: BLE001
                pass
