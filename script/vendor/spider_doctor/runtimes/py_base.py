"""base.spider 桩模块 —— py 源 `from base.spider import Spider` 的桌面替代。

FongMi 的真身是 chaquopy 注入的 base/spider.py。桌面环境没有 chaquopy 桥，
这里补齐：
- 同名 PascalCase 方法签名
- `net/local/js/dialog` 的桌面实现（由 PyRuntime 注入实例）
- `proxyUrl/page/link/loadModule/loadSpider` 等基类方法
"""

from __future__ import annotations

import json
import os
import hashlib
import base64
import socket
import ssl
import struct
import threading
import time
import urllib.parse
import urllib.request
import urllib.error
import uuid
import email.utils
from datetime import datetime, timezone
from abc import ABCMeta, abstractmethod
from concurrent.futures import ThreadPoolExecutor, as_completed
from importlib.machinery import SourceFileLoader


class RuntimeUnsupportedError(RuntimeError):
    """桌面探针明确不支持的能力（UI/WebSocket/原生流等），供上层标记 skipped。"""


def _runtime_root() -> str:
    root = os.environ.get("TVBOX_RUNTIME_CACHE_DIR")
    if root:
        return os.path.abspath(root)
    project = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", ".."))
    return os.path.join(project, "output", "cache", "spider_py_work")


def _site_dir(site_key: str) -> str:
    key = hashlib.sha1(str(site_key or "").encode("utf-8")).hexdigest()[:16]
    path = os.path.join(_runtime_root(), "sites", key)
    os.makedirs(path, exist_ok=True)
    return path


def _load_json(path: str, fallback):
    try:
        if not os.path.exists(path):
            return fallback
        with open(path, "r", encoding="utf-8") as f:
            value = json.load(f)
        return fallback if value is None else value
    except Exception:  # noqa: BLE001
        return fallback


def _write_json_atomic(path: str, value) -> None:
    lock = f"{path}.lock"
    fd = None
    deadline = time.monotonic() + 8.0
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        while True:
            try:
                fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                os.write(fd, f"{os.getpid()} {time.time()}".encode("utf-8"))
                break
            except FileExistsError:
                try:
                    if time.time() - os.path.getmtime(lock) > 10.0:
                        os.remove(lock)
                        continue
                except OSError:
                    pass
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"lock timeout: {lock}")
                time.sleep(0.025)
        tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(value, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, path)
    except Exception:  # noqa: BLE001
        pass
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
            try:
                os.remove(lock)
            except OSError:
                pass


class PyLocal:
    """FongMi LocalAdapter 的桌面实现：按 siteKey 持久化的 JSON KV。"""

    def __init__(self, site_key: str = ""):
        self._site_key = site_key
        self._path = os.path.join(_site_dir(site_key), "local.json")
        loaded = _load_json(self._path, {})
        self._kv: dict[str, str] = loaded if isinstance(loaded, dict) else {}
        self._lock = threading.Lock()

    def get(self, key, default=None):
        with self._lock:
            value = self._kv.get(str(key))
        if value is None:
            return default
        try:
            return json.loads(value)
        except Exception:  # noqa: BLE001
            return value

    def set(self, key, value):
        text = json.dumps(value, ensure_ascii=False)
        with self._lock:
            self._kv[str(key)] = text
            _write_json_atomic(self._path, self._kv)

    def delete(self, key):
        with self._lock:
            self._kv.pop(str(key), None)
            _write_json_atomic(self._path, self._kv)


class PyDialog:
    """桌面探针没有 UI，选择类调用返回默认项，避免源直接崩溃。"""

    def select(self, title, options, default=0):
        return default if 0 <= default < len(options or []) else 0

    def confirm(self, title, message="", default=True):
        return default

    def input(self, title, default=""):
        return default

    def alert(self, title, message=""):
        return None


class PyJs:
    """FongMi JsAdapter 的桌面实现：委托给常驻 Node eval worker。"""

    def __init__(self, runner=None):
        self._runner = runner

    def eval(self, source, options=None):
        if self._runner is None:
            raise RuntimeError("桌面探针不支持嵌套 JS eval（未绑定 Node eval worker）")
        result = self._runner.eval(source, options)
        if result.get("err"):
            raise RuntimeError(result["err"])
        raw = result.get("raw")
        if raw is None:
            return None
        try:
            return json.loads(raw)
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(f"js.eval 返回值不是合法 JSON: {e}") from e

    def close(self):
        if self._runner is not None and hasattr(self._runner, "close"):
            self._runner.close()


def _multipart_body(values: dict) -> tuple[bytes, str]:
    """FongMi postType=form-data 的桌面等价：字符串字段 multipart/form-data。"""
    boundary = "----sdform" + uuid.uuid4().hex
    parts: list[bytes] = []
    for key, value in values.items():
        name = str(key).replace('"', "%22")
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{"" if value is None else value}\r\n'.encode("utf-8")
        )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _net_error_text(e: BaseException) -> str:
    """把 requests/urllib 的底层异常归一化，减少不同平台错误文本导致的误判。"""
    text = str(e)
    lower = text.lower()
    name = type(e).__name__
    if isinstance(e, (TimeoutError, socket.timeout)) or "timed out" in lower:
        return f"{name}: Timed out"
    if "certificate" in lower or "ssl" in lower or "tls" in lower:
        return f"{name}: TLS verification failed"
    if (
        "getaddrinfo" in lower
        or "name or service not known" in lower
        or "nodename nor servname" in lower
        or "temporary failure in name resolution" in lower
        or "errno -3" in lower
    ):
        return f"{name}: Host resolution failed"
    return f"{name}: {text}"


class PyStream:
    """FongMi NetAdapter.openStream 的桌面等价。

    response 非空时保留底层 HTTP 响应，read() 直接从 socket 分块读，不整包缓冲；
    旧 result dict 形式仍兼容（用于已经缓冲的调用方）。
    """

    def __init__(self, result: dict | None = None, response=None):
        result = result or {}
        self._response = response
        self.code = result.get("code")
        self.headers = result.get("headers") or {}
        self.contentType = (self.headers.get("Content-Type") or self.headers.get("content-type") or "")
        self._data = result.get("content") if isinstance(result.get("content"), (bytes, bytearray)) else b""
        self._offset = 0
        self._closed = False

    def read(self, size: int = 65536):
        if isinstance(size, bool) or not isinstance(size, int) or not 1 <= size <= 1048576:
            raise ValueError("Chunk size must be 1..1048576 bytes")
        if self._closed:
            raise RuntimeError("Stream reader is closed")
        if self._response is not None:
            try:
                chunk = self._response.read(size)
            except Exception as e:  # noqa: BLE001
                self.close()
                raise RuntimeError(_net_error_text(e)) from e
            if not chunk:
                return None
            return bytes(chunk)
        if self._offset >= len(self._data):
            return None
        end = min(self._offset + size, len(self._data))
        chunk = self._data[self._offset:end]
        self._offset = end
        return chunk

    def close(self):
        if self._closed:
            return False
        self._closed = True
        self._data = b""
        if self._response is not None:
            try:
                self._response.close()
            except Exception:  # noqa: BLE001
                pass
            self._response = None
        return True

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()


class PySocket:
    """最小 WebSocket 客户端（RFC6455），供 Python 源的 ws/connect 使用。

    只实现文本/二进制帧、ping/pong、close；不做扩展协商。握手和收发都走
    stdlib socket，避免给桌面探针增加 websocket-client 依赖。
    """

    def __init__(self, url: str, options: dict | None = None):
        self.url = str(url)
        self._sock = None
        self._closed = False
        self._rbuf = b""
        self._lock = threading.Lock()
        self._connect(options or {})

    def _connect(self, options: dict) -> None:
        parsed = urllib.parse.urlsplit(self.url)
        scheme = (parsed.scheme or "ws").lower()
        if scheme not in ("ws", "wss"):
            raise RuntimeUnsupportedError(f"RuntimeUnsupported: 仅支持 ws/wss，收到 {scheme}")
        host = parsed.hostname or ""
        port = parsed.port or (443 if scheme == "wss" else 80)
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        raw = socket.create_connection((host, port), timeout=float(options.get("timeout") or 10))
        if scheme == "wss":
            raw = ssl.create_default_context().wrap_socket(raw, server_hostname=host)
        self._sock = raw
        key = base64.b64encode(os.urandom(16)).decode()
        headers = {
            "Host": f"{host}:{port}",
            "Upgrade": "websocket",
            "Connection": "Upgrade",
            "Sec-WebSocket-Key": key,
            "Sec-WebSocket-Version": "13",
            "User-Agent": options.get("userAgent") or "Mozilla/5.0",
        }
        if options.get("headers") and isinstance(options["headers"], dict):
            headers.update({str(k): str(v) for k, v in options["headers"].items()})
        if options.get("protocol"):
            headers["Sec-WebSocket-Protocol"] = str(options["protocol"])
        req = f"GET {path} HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in headers.items()) + "\r\n"
        raw.sendall(req.encode("utf-8"))
        response = b""
        while b"\r\n\r\n" not in response:
            chunk = raw.recv(4096)
            if not chunk:
                raise RuntimeError("WebSocket handshake closed")
            response += chunk
        head = response.split(b"\r\n\r\n", 1)[0].decode("latin1")
        if " 101 " not in head.split("\r\n")[0]:
            raise RuntimeError(f"WebSocket handshake failed: {head.splitlines()[0] if head else ''}")
        accept = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
        if f"sec-websocket-accept: {accept}".lower() not in head.lower():
            raise RuntimeError("WebSocket accept mismatch")
        # 握手响应和第一帧可能在同一次 recv 里到达，尾部必须留给 recv()，
        # 否则服务端“open 后立刻发消息”的第一帧会被丢掉。
        self._rbuf = response.split(b"\r\n\r\n", 1)[1]

    def _recv_exact(self, size: int) -> bytes:
        data = b""
        if self._rbuf:
            data, self._rbuf = self._rbuf[:size], self._rbuf[size:]
        while len(data) < size:
            chunk = self._sock.recv(size - len(data))
            if not chunk:
                raise EOFError("WebSocket closed")
            data += chunk
        return data

    def _frame(self, opcode: int, payload: bytes) -> bool:
        mask = os.urandom(4)
        length = len(payload)
        header = bytearray([0x80 | opcode])
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        with self._lock:
            if self._closed or self._sock is None:
                return False
            self._sock.sendall(bytes(header) + masked)
        return True

    def send(self, data) -> bool:
        if self._closed or self._sock is None:
            return False
        if isinstance(data, str):
            return self._frame(1, data.encode("utf-8"))
        if isinstance(data, (bytes, bytearray)):
            return self._frame(2, bytes(data))
        raise TypeError("send requires text or bytes")

    def recv(self, timeout: float | None = None):
        if self._sock is None or self._closed:
            return {"type": "close", "content": "", "code": 1006}
        if timeout is not None:
            self._sock.settimeout(float(timeout))
        try:
            b1, b2 = struct.unpack("!BB", self._recv_exact(2))
            opcode = b1 & 0x0F
            masked = b2 & 0x80
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            mask = self._recv_exact(4) if masked else b""
            payload = self._recv_exact(length) if length else b""
            if mask:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        except EOFError:
            self._closed = True
            return {"type": "close", "content": "", "code": 1006}
        if opcode == 8:
            code = 1005
            reason = ""
            if len(payload) >= 2:
                code = struct.unpack("!H", payload[:2])[0]
                reason = payload[2:].decode("utf-8", "replace")
            self._closed = True
            return {"type": "close", "content": reason, "code": code}
        if opcode == 9:
            self._frame(10, payload)
            return self.recv(timeout)
        if opcode == 10:
            return self.recv(timeout)
        if opcode in (1, 2):
            return {"type": "message", "content": payload.decode("utf-8", "replace") if opcode == 1 else payload,
                    "binary": opcode == 2}
        return {"type": "message", "content": payload, "binary": True}

    def close(self) -> bool:
        if self._closed:
            return False
        try:
            self._frame(8, b"")
        except Exception:  # noqa: BLE001
            pass
        self._closed = True
        try:
            if self._sock is not None:
                self._sock.close()
        except Exception:  # noqa: BLE001
            pass
        self._sock = None
        return True


class PyNet:
    """FongMi NetAdapter 的桌面实现。

    `req` 返回 FongMi 形状的 dict：code/headers/content/error。
    `json`/`cached`/`peek` 返回 Python 对象。
    """

    _CACHE_MAX_ENTRIES = 64
    _CACHE_MAX_BYTES = 16 * 1024 * 1024

    @staticmethod
    def _cache_bytes(value: object) -> int:
        try:
            if isinstance(value, (bytes, bytearray)):
                return len(value)
            if isinstance(value, str):
                return len(value.encode("utf-8"))
            return len(json.dumps(value, ensure_ascii=False).encode("utf-8"))
        except Exception:  # noqa: BLE001
            return 0

    def _trim_cache(self) -> bool:
        """按 FongMi NetCache 的 64 条 / 16MB 上限淘汰最旧条目；返回是否删了持久化 key。"""
        removed_persist = False
        while self._cache and (
            len(self._cache) > self._CACHE_MAX_ENTRIES
            or sum(self._cache_bytes(v[1]) for v in self._cache.values()) > self._CACHE_MAX_BYTES
        ):
            oldest = min(self._cache, key=lambda k: self._cache[k][0])
            self._cache.pop(oldest, None)
            if oldest in self._persist_keys:
                self._persist_keys.discard(oldest)
                removed_persist = True
        return removed_persist

    def _cache_put_locked(self, key: str, value: object, persist: bool) -> bool:
        """调用方必须持有 `_lock`；返回是否需要写盘。"""
        self._cache[key] = (time.time(), value)
        if persist:
            self._persist_keys.add(str(key))
        else:
            self._persist_keys.discard(str(key))
        removed = self._trim_cache()
        return persist or removed

    def _cache_put(self, key: str, value: object, persist: bool) -> None:
        with self._lock:
            need_save = self._cache_put_locked(key, value, persist)
            if need_save:
                self._save_cache()

    def __init__(self, site_key: str = "", parent=None):
        self.site_key = site_key
        self._parent = parent
        self._cookies: dict[str, dict[str, dict]] = {}
        # FongMi 根 Net 的 Cookie 由宿主持久化；session 的 Cookie 仍只在本进程内。
        # 按 siteKey 落盘可以让 PyRuntime 重启后继续复用登录/挑战 Cookie。
        self._cookies_path = os.path.join(_site_dir(site_key), "cookies.json") if parent is None else None
        loaded_cookies = _load_json(self._cookies_path, {}) if self._cookies_path else {}
        if isinstance(loaded_cookies, dict):
            for host, jar in loaded_cookies.items():
                if isinstance(jar, dict):
                    self._cookies[str(host)] = {
                        str(k): self._cookie_entry(v) for k, v in jar.items()
                    }
        self._cache: dict[str, tuple[float, object]] = {}
        # FongMi NetCache 只有 persist=true 且 ttl>0 的条目才进 NetStore；
        # 这里显式记录持久化 key，避免非 persist 条目在 clearCache 时被顺带写盘。
        self._persist_keys: set[str] = set()
        self._cache_path = os.path.join(_site_dir(site_key), "net_cache.json") if parent is None else None
        loaded = _load_json(self._cache_path, {}) if self._cache_path else {}
        if isinstance(loaded, dict):
            for key, value in loaded.items():
                if isinstance(value, list) and len(value) == 2:
                    self._cache[key] = (float(value[0] or 0), value[1])
                    self._persist_keys.add(str(key))
        self._lock = threading.Lock()
        # single-flight：同一 cache key 只允许一个 loader，其余等待结果。
        self._inflight: dict[str, dict] = {}
        self._refresh_inflight: set[str] = set()
        if self._trim_cache():
            self._save_cache()

    def _host(self, url: str) -> str:
        try:
            return urllib.parse.urlsplit(url).hostname or ""
        except Exception:  # noqa: BLE001
            return ""

    @staticmethod
    def _cookie_entry(value) -> dict:
        """兼容旧格式（name -> value）与新格式（name -> 属性对象）。"""
        if isinstance(value, dict) and "value" in value:
            return {
                "value": str(value.get("value") or ""),
                "path": str(value.get("path") or "/"),
                "secure": bool(value.get("secure")),
                "httpOnly": bool(value.get("httpOnly")),
                "sameSite": str(value.get("sameSite") or ""),
                "expires": float(value.get("expires") or 0),
            }
        return {"value": str(value), "path": "/", "secure": False, "httpOnly": False, "sameSite": "", "expires": 0.0}

    @staticmethod
    def _cookie_path_for(url_path: str, attr_path: str = "") -> str:
        raw = str(attr_path or "").strip()
        if raw.startswith("/"):
            return raw
        path = str(url_path or "/")
        if not path.startswith("/"):
            return "/"
        idx = path.rfind("/")
        return "/" if idx <= 0 else path[:idx]

    @staticmethod
    def _cookie_path_match(url_path: str, cookie_path: str) -> bool:
        req = str(url_path or "/")
        path = str(cookie_path or "/")
        if path == "/":
            return True
        return req == path or req.startswith(path if path.endswith("/") else path + "/")

    def _cookie_header(self, url: str) -> str:
        # 对齐 Net.session()：session 使用独立 SessionCookies，不继承根 Cookie；
        # parent 只用于让 session 默认启用 cookie（Net.usesCookies）。
        try:
            parts = urllib.parse.urlsplit(url)
            host = parts.hostname or ""
            path = parts.path or "/"
            secure = parts.scheme == "https"
        except Exception:  # noqa: BLE001
            host, path, secure = "", "/", False
        if not host:
            return ""
        # Domain cookie 对子域生效；按父域到当前域合并，同名的当前域值覆盖父域。
        values: dict[str, str] = {}
        for domain in self._cookie_domains(host):
            for name, raw in (self._cookies.get(domain) or {}).items():
                entry = self._cookie_entry(raw)
                if not self._cookie_path_match(path, entry.get("path") or "/"):
                    continue
                if entry.get("secure") and not secure:
                    continue
                expires = float(entry.get("expires") or 0)
                if expires and expires <= time.time():
                    continue
                values[name] = str(entry.get("value") or "")
        return "; ".join(f"{k}={v}" for k, v in values.items())

    @staticmethod
    def _cookie_domains(host: str) -> list[str]:
        """返回 cookie 查找域：父域在前，当前 host 在后。"""
        host = (host or "").lower()
        if not host:
            return []
        labels = host.split(".")
        if len(labels) < 2:
            return [host]
        out = [".".join(labels[i:]) for i in range(len(labels) - 1, 0, -1)]
        out.append(host)
        return out

    @staticmethod
    def _cookie_domain_for(url_host: str, domain_attr: str = "") -> str:
        host = (url_host or "").lower()
        domain = (domain_attr or "").strip().lstrip(".").lower()
        if domain and (host == domain or host.endswith("." + domain)):
            return domain
        return host

    @staticmethod
    def _cookie_expired(attrs: dict[str, str]) -> bool:
        max_age = str(attrs.get("max-age") or "").strip()
        if max_age:
            try:
                return int(max_age) <= 0
            except Exception:  # noqa: BLE001
                pass
        expires = str(attrs.get("expires") or "").strip()
        if expires:
            try:
                when = email.utils.parsedate_to_datetime(expires)
                if when.tzinfo is None:
                    when = when.replace(tzinfo=timezone.utc)
                return when <= datetime.now(timezone.utc)
            except Exception:  # noqa: BLE001
                pass
        return False

    def _save_cookies(self) -> None:
        if self._cookies_path:
            _write_json_atomic(self._cookies_path, self._cookies)

    def _absorb_cookies(self, url: str, headers) -> None:
        try:
            parts = urllib.parse.urlsplit(url)
            host = parts.hostname or ""
            request_path = parts.path or "/"
        except Exception:  # noqa: BLE001
            host, request_path = "", "/"
        if not host:
            return
        changed = False
        for raw in headers.get_all("Set-Cookie") or []:
            parts = str(raw).split(";")
            pair = parts[0]
            if "=" not in pair:
                continue
            k, v = pair.split("=", 1)
            name = k.strip()
            if not name:
                continue
            attrs: dict[str, str] = {}
            for item in parts[1:]:
                if "=" in item:
                    ak, av = item.split("=", 1)
                    attrs[ak.strip().lower()] = av.strip()
                elif item.strip():
                    attrs[item.strip().lower()] = ""
            domain = self._cookie_domain_for(host, attrs.get("domain", ""))
            path = self._cookie_path_for(request_path, attrs.get("path", ""))
            jar = self._cookies.setdefault(domain, {})
            existing = jar.get(name)
            if self._cookie_expired(attrs):
                # 删除只删除同一 name + domain + path 的条目，避免误删其它路径的登录态。
                if isinstance(existing, dict) and (existing.get("path") or "/") == path:
                    jar.pop(name, None)
                    changed = True
            else:
                max_age = str(attrs.get("max-age") or "").strip()
                try:
                    expires = time.time() + int(max_age) if max_age else 0.0
                except Exception:  # noqa: BLE001
                    expires = 0.0
                if not expires and attrs.get("expires"):
                    try:
                        when = email.utils.parsedate_to_datetime(attrs["expires"])
                        if when.tzinfo is None:
                            when = when.replace(tzinfo=timezone.utc)
                        expires = when.timestamp()
                    except Exception:  # noqa: BLE001
                        expires = 0.0
                jar[name] = {
                    "value": v.strip(),
                    "path": path,
                    "secure": "secure" in attrs,
                    "httpOnly": "httponly" in attrs,
                    "sameSite": str(attrs.get("samesite") or ""),
                    "expires": float(expires or 0),
                }
                changed = True
        if changed:
            self._save_cookies()

    @staticmethod
    def _with_params(url: str, params) -> str:
        if not params:
            return url
        parts = urllib.parse.urlsplit(url)
        query = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
        if isinstance(params, str):
            query.extend(urllib.parse.parse_qsl(params.lstrip("?&"), keep_blank_values=True))
        elif isinstance(params, dict):
            query.extend((str(k), str(v)) for k, v in params.items() if v is not None)
        elif isinstance(params, (list, tuple)):
            for item in params:
                if isinstance(item, (list, tuple)) and len(item) >= 2:
                    query.append((str(item[0]), str(item[1])))
        return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, urllib.parse.urlencode(query), parts.fragment))

    def _save_cache(self) -> None:
        if self._cache_path:
            snapshot = {
                k: [v[0], v[1]]
                for k, v in self._cache.items()
                if k in self._persist_keys
            }
            _write_json_atomic(self._cache_path, snapshot)

    def req(self, url: str, options: dict | None = None) -> dict:
        options = options or {}
        method = str(options.get("method") or "GET").upper()
        if method == "HEADER":
            method = "HEAD"
        headers = options.get("headers") or {}
        if isinstance(headers, str):
            try:
                headers = json.loads(headers)
            except Exception:  # noqa: BLE001
                headers = {}
        headers = dict(headers)
        use_cookie = options.get("cookie") is True or self._parent is not None
        if not any(k.lower() == "cookie" for k in headers) and use_cookie:
            cookie = self._cookie_header(url)
            if cookie:
                headers["Cookie"] = cookie
        raw = options.get("body")
        has_raw = raw is not None
        has_data = options.get("data") is not None
        if has_raw and has_data:
            return {"code": 0, "headers": {}, "content": "", "error": "ValueError: data and body are mutually exclusive"}
        if method not in ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"):
            return {"code": 0, "headers": {}, "content": "", "error": f"ValueError: Unsupported method: {method}"}
        if (has_raw or has_data) and method in ("GET", "HEAD"):
            return {"code": 0, "headers": {}, "content": "", "error": f"ValueError: Method {method} does not accept a body"}
        post_type = str(options.get("postType") or "json").lower()
        if post_type not in ("json", "form", "form-data"):
            return {"code": 0, "headers": {}, "content": "", "error": f"ValueError: Unsupported postType: {post_type}"}
        buffer = options.get("buffer", 0)
        if isinstance(buffer, bool) or not isinstance(buffer, (int, float)) or buffer not in (0, 1, 2, 3):
            return {"code": 0, "headers": {}, "content": "", "error": "ValueError: Buffer must be an integer from 0 to 3"}
        data = None
        if has_raw:
            if not any(k.lower() == "content-type" for k in headers):
                return {"code": 0, "headers": {}, "content": "", "error": "ValueError: Raw body requires Content-Type"}
            # FongMi 的 body 允许 byte[]；Python 源通常传 list[int]。
            if isinstance(raw, str):
                data = raw.encode()
            elif isinstance(raw, (bytes, bytearray)):
                data = bytes(raw)
            elif isinstance(raw, (list, tuple)) and all(
                isinstance(x, int) and not isinstance(x, bool) and 0 <= x <= 255 for x in raw
            ):
                data = bytes(raw)
            else:
                return {"code": 0, "headers": {}, "content": "", "error": "ValueError: Raw body must be text or bytes"}
        elif has_data:
            values = options.get("data")
            if post_type != "json" and not isinstance(values, dict):
                return {"code": 0, "headers": {}, "content": "", "error": "ValueError: Form data must be an object"}
            if post_type == "json":
                data = json.dumps(values, ensure_ascii=False).encode()
            elif post_type == "form":
                data = urllib.parse.urlencode(
                    {str(k): "" if v is None else str(v) for k, v in values.items()}
                ).encode()
            else:
                data, content_type = _multipart_body(values)
                headers["Content-Type"] = content_type
        if data is not None and not any(k.lower() == "content-type" for k in headers):
            headers["Content-Type"] = {
                "json": "application/json; charset=utf-8",
                "form": "application/x-www-form-urlencoded; charset=utf-8",
            }.get(post_type, "application/octet-stream")
        timeout = options.get("timeout") or 10
        # JS 侧常用毫秒；Python 侧常用秒，>1000 视为毫秒。
        timeout = float(timeout) / 1000.0 if float(timeout) > 1000 else float(timeout)
        call_timeout = options.get("callTimeout") or 0
        call_timeout = float(call_timeout) / 1000.0 if float(call_timeout) > 1000 else float(call_timeout)
        if call_timeout > 0:
            timeout = min(timeout, call_timeout) if timeout else call_timeout
        final_url = self._with_params(url, options.get("params"))
        redirect = options.get("redirect", 1)
        try:
            follow_redirect = int(redirect) == 1
        except (TypeError, ValueError):
            follow_redirect = False
        req = urllib.request.Request(final_url, data=data, method=method, headers=headers)
        opener = urllib.request.build_opener() if follow_redirect else urllib.request.build_opener(_NoRedirect())
        try:
            with opener.open(req, timeout=max(1.0, timeout)) as resp:  # noqa: S310
                body = resp.read()
                if use_cookie:
                    self._absorb_cookies(final_url, resp.headers)
                status = getattr(resp, "status", None) or resp.getcode() or 200
                if options.get("buffer") == 1:
                    content = list(body)
                elif options.get("buffer") == 2:
                    import base64
                    content = base64.b64encode(body).decode()
                elif options.get("buffer") == 3:
                    content = bytes(body)
                else:
                    content = body.decode(options.get("charset") or "utf-8", errors="replace")
                return {"code": status, "headers": dict(resp.headers), "content": content}
        except urllib.error.HTTPError as e:
            body = e.read()
            if options.get("buffer") == 1:
                content = list(body)
            elif options.get("buffer") == 2:
                import base64
                content = base64.b64encode(body).decode()
            elif options.get("buffer") == 3:
                content = bytes(body)
            else:
                content = body.decode(options.get("charset") or "utf-8", errors="replace")
            return {"code": e.code, "headers": dict(e.headers or {}), "content": content, "error": str(e)}
        except Exception as e:  # noqa: BLE001
            return {"code": 0, "headers": {}, "content": "", "error": _net_error_text(e)}

    def openStream(self, url: str, options: dict | None = None) -> PyStream:
        opts = dict(options or {})
        headers = opts.get("headers") or {}
        if isinstance(headers, str):
            try:
                headers = json.loads(headers)
            except Exception:  # noqa: BLE001
                headers = {}
        headers = dict(headers)
        use_cookie = opts.get("cookie") is True or self._parent is not None
        if not any(k.lower() == "cookie" for k in headers) and use_cookie:
            cookie = self._cookie_header(url)
            if cookie:
                headers["Cookie"] = cookie
        timeout = opts.get("timeout") or 10
        timeout = float(timeout) / 1000.0 if float(timeout) > 1000 else float(timeout)
        final_url = self._with_params(url, opts.get("params"))
        redirect = opts.get("redirect", 1)
        try:
            follow_redirect = int(redirect) == 1
        except (TypeError, ValueError):
            follow_redirect = False
        req = urllib.request.Request(final_url, method="GET", headers=headers)
        opener = urllib.request.build_opener() if follow_redirect else urllib.request.build_opener(_NoRedirect())
        try:
            resp = opener.open(req, timeout=max(1.0, timeout))  # noqa: S310
        except urllib.error.HTTPError as e:
            # FongMi openStream 对 4xx/5xx 仍返回可读流；urlopen 会抛
            # HTTPError，这里把它当成响应对象继续交给 PyStream。
            resp = e
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(_net_error_text(e)) from e
        if use_cookie:
            self._absorb_cookies(final_url, resp.headers)
        status = getattr(resp, "status", None) or getattr(resp, "code", None) or 200
        return PyStream(
            {"code": status, "headers": dict(resp.headers)},
            response=resp,
        )

    def stream(self, source, options: dict | None = None) -> PyStream:
        """对齐 FongMi openStream 的最小子集：URL 直接拿流；其余源类型明确不支持。"""
        if isinstance(source, str):
            return self.openStream(source, options)
        raise RuntimeUnsupportedError("RuntimeUnsupported: Python stream 仅支持 URL 源")

    def ws(self, url: str, options: dict | None = None):
        return PySocket(url, options or {})

    def connect(self, url: str, options=None, callback=None):
        # 兼容 connect(url, callback) 与 connect(url, options, callback)。
        if callable(options) and callback is None:
            callback, options = options, {}
        options = options or {}
        socket_obj = PySocket(url, options)
        if callback:
            try:
                callback(socket_obj, {"type": "open"})
            except Exception:  # noqa: BLE001
                pass

        def _reader():
            while not socket_obj._closed:
                try:
                    event = socket_obj.recv(float(options.get("timeout") or 60))
                except Exception as e:  # noqa: BLE001
                    if callback:
                        try:
                            callback(socket_obj, {"type": "error", "content": _net_error_text(e)})
                        except Exception:  # noqa: BLE001
                            pass
                    break
                if callback:
                    try:
                        callback(socket_obj, event)
                    except Exception:  # noqa: BLE001
                        pass
                if event.get("type") == "close":
                    break

        threading.Thread(target=_reader, name=f"py-ws-{id(socket_obj)}", daemon=True).start()
        return socket_obj

    def json(self, url: str, options: dict | None = None):
        r = self.req(url, options)
        if r.get("error") or not (200 <= int(r.get("code") or 0) < 300):
            raise RuntimeError(r.get("error") or f"HTTP {r.get('code')}")
        return json.loads(r.get("content") or "null")

    def batch(self, requests: list[dict], limit: int = 4) -> list[dict]:
        items = list(requests or [])
        max_workers = max(1, int(limit or 1))

        def _one(item):
            return self.req(item.get("url", ""), item.get("options") or {})

        with ThreadPoolExecutor(max_workers=min(max_workers, max(1, len(items)))) as pool:
            futures = [pool.submit(_one, item) for item in items]
            return [f.result() for f in futures]

    def map(self, items, mapper, limit: int = 4):
        values = list(items or [])
        max_workers = max(1, int(limit or 1))
        with ThreadPoolExecutor(max_workers=min(max_workers, max(1, len(values)))) as pool:
            futures = [pool.submit(mapper, item, index) for index, item in enumerate(values)]
            return [f.result() for f in futures]

    def sleep(self, ms):
        time.sleep(max(0, float(ms)) / 1000.0)

    def cached(self, key: str, options: dict, loader):
        options = options or {}
        ttl = max(0.0, float(options.get("ttl") or 0) / 1000.0)
        # 对齐 NetCache.cached：ttl=0 表示本次完全绕过缓存，不读也不写。
        persist = bool(options.get("persist")) and ttl > 0
        stale_enabled = bool(options.get("stale", True))
        with self._lock:
            hit = self._cache.get(key) if ttl > 0 else None
            if hit and time.time() - hit[0] <= ttl:
                return hit[1]
            stale = hit[1] if (hit and stale_enabled) else None
            pending = self._inflight.get(key) if ttl > 0 else None
            if stale is None and pending is None and ttl > 0:
                pending = {"event": threading.Event(), "value": None, "error": None}
                self._inflight[key] = pending
                is_loader = True
            else:
                is_loader = False
        if stale is not None:
            self.refresh(key, options, loader)
            return stale
        if not is_loader:
            if pending is None:
                # ttl=0 或没有可共享的调用：直接执行，不写缓存。
                return loader()
            pending["event"].wait()
            if pending.get("error") is not None:
                raise pending["error"]
            return pending.get("value")
        try:
            value = loader()
        except BaseException as e:  # noqa: BLE001
            with self._lock:
                pending["error"] = e
                self._inflight.pop(key, None)
                pending["event"].set()
            raise
        with self._lock:
            need_save = self._cache_put_locked(key, value, persist) if ttl > 0 else False
            try:
                if need_save:
                    self._save_cache()
            finally:
                pending["value"] = value
                self._inflight.pop(key, None)
                pending["event"].set()
        return value

    def cachedText(self, key: str, options: dict, loader):
        """对齐 NetAdapter.cachedText：返回 JSON 文本，而不是已解析对象。"""
        return json.dumps(self.cached(key, options, loader), ensure_ascii=False, separators=(",", ":"))

    def refresh(self, key: str, options: dict, loader):
        options = options or {}
        with self._lock:
            if key in self._refresh_inflight or key in self._inflight:
                return None
            self._refresh_inflight.add(key)

        def _run():
            try:
                ttl = max(0.0, float(options.get("ttl") or 0) / 1000.0)
                persist = bool(options.get("persist")) and ttl > 0
                value = loader()
                if ttl <= 0:
                    return
                self._cache_put(key, value, persist)
            except Exception:  # noqa: BLE001
                pass
            finally:
                with self._lock:
                    self._refresh_inflight.discard(key)

        threading.Thread(target=_run, name=f"py-net-refresh-{key}", daemon=True).start()
        return None

    def peek(self, key: str):
        with self._lock:
            hit = self._cache.get(key)
        return None if hit is None else hit[1]

    def clearCache(self, key=None):
        with self._lock:
            if key is None:
                self._cache.clear()
                self._persist_keys.clear()
            else:
                self._cache.pop(key, None)
                self._persist_keys.discard(str(key))
            self._save_cache()

    def getCookie(self, url: str) -> str:
        return self._cookie_header(url)

    def setCookie(self, url: str, cookie: str) -> bool:
        try:
            parts = urllib.parse.urlsplit(url)
            host = parts.hostname or ""
            request_path = parts.path or "/"
        except Exception:  # noqa: BLE001
            host, request_path = "", "/"
        if host:
            jar = self._cookies.setdefault(host, {})
            segments = str(cookie).split(";")
            pair = segments[0] if segments else ""
            if "=" in pair:
                name, value = pair.split("=", 1)
                attrs: dict[str, str] = {}
                for item in segments[1:]:
                    if "=" in item:
                        ak, av = item.split("=", 1)
                        attrs[ak.strip().lower()] = av.strip()
                    elif item.strip():
                        attrs[item.strip().lower()] = ""
                expires = 0.0
                max_age = str(attrs.get("max-age") or "").strip()
                try:
                    expires = time.time() + int(max_age) if max_age else 0.0
                except Exception:  # noqa: BLE001
                    expires = 0.0
                if not expires and attrs.get("expires"):
                    try:
                        when = email.utils.parsedate_to_datetime(attrs["expires"])
                        if when.tzinfo is None:
                            when = when.replace(tzinfo=timezone.utc)
                        expires = when.timestamp()
                    except Exception:  # noqa: BLE001
                        expires = 0.0
                jar[name.strip()] = {
                    "value": value.strip(),
                    "path": self._cookie_path_for(request_path, attrs.get("path", "")),
                    "secure": "secure" in attrs,
                    "httpOnly": "httponly" in attrs,
                    "sameSite": str(attrs.get("samesite") or ""),
                    "expires": float(expires or 0),
                }
                self._save_cookies()
        return True

    def getUserAgent(self) -> str:
        return "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 Chrome/125 Mobile Safari/537.36"

    def download(self, url: str, path: str, options: dict | None = None):
        options = options or {}
        timeout = options.get("timeout") or 10
        timeout = float(timeout) / 1000.0 if float(timeout) > 1000 else float(timeout)
        final_url = self._with_params(url, options.get("params"))
        headers = options.get("headers") or {}
        if isinstance(headers, str):
            try:
                headers = json.loads(headers)
            except Exception:  # noqa: BLE001
                headers = {}
        headers = dict(headers)
        if (options.get("cookie") is True or self._parent is not None) and not any(
            k.lower() == "cookie" for k in headers
        ):
            cookie = self._cookie_header(final_url)
            if cookie:
                headers["Cookie"] = cookie
        redirect = options.get("redirect", 1)
        try:
            follow_redirect = int(redirect) == 1
        except (TypeError, ValueError):
            follow_redirect = False
        req = urllib.request.Request(final_url, headers=headers)
        opener = urllib.request.build_opener() if follow_redirect else urllib.request.build_opener(_NoRedirect())
        try:
            with opener.open(req, timeout=max(1.0, timeout)) as resp:  # noqa: S310
                if options.get("cookie") is True or self._parent is not None:
                    self._absorb_cookies(final_url, resp.headers)
                os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
                with open(path, "wb") as f:
                    while True:
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        f.write(chunk)
                return {"code": getattr(resp, "status", 200), "headers": dict(resp.headers), "content": ""}
        except urllib.error.HTTPError as e:
            # redirect=0 时 3xx 会以 HTTPError 抛上来；保留状态码，不能归一成 0。
            return {"code": e.code, "headers": dict(e.headers or {}), "content": "", "error": str(e)}
        except Exception as e:  # noqa: BLE001
            return {"code": 0, "headers": {}, "content": "", "error": _net_error_text(e)}
    def session(self):
        # FongMi NetAdapter.session() 返回独立 native session；桌面端用独立 cookie/cache 实例。
        # parent 非空表示 session 自动携带 Cookie（对应 Net.java 的 parent != null）。
        return PyNet(self.site_key, parent=self)

    def closeSession(self):
        self.close()

    def close(self):
        return None


class Spider(metaclass=ABCMeta):
    """与 FongMi chaquo/src/main/python/base/spider.py 同签名的桌面桩。"""

    _instance = None

    def __init__(self):
        self.extend = ""
        self.siteKey = ""

    def __new__(cls, *args, **kwargs):
        if cls.__dict__.get("_instance") is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    @abstractmethod
    def init(self, extend=""):
        pass

    def homeContent(self, filter):
        return {"class": []}

    def homeVideoContent(self):
        return {"list": []}

    def categoryContent(self, tid, pg, filter, extend):
        return {"list": []}

    def detailContent(self, ids):
        return {"list": []}

    def searchContent(self, key, quick, pg="1"):
        return {"list": []}

    def playerContent(self, flag, id, vipFlags):
        return {}

    def liveContent(self, url):
        return ""

    def proxy(self, params):
        return [404, "text/plain", ""]

    def isVideoFormat(self, url):
        return False

    def manualVideoCheck(self):
        return False

    def action(self, action):
        return {}

    def danmaku(self, id, emit):
        raise NotImplementedError("Spider does not support live danmaku")

    def destroy(self):
        pass

    def getName(self):
        return type(self).__name__

    def getDependence(self):
        return []

    def getActivity(self):
        return None

    def loadSpider(self, name):
        spider = self.loadModule(name).Spider()
        for attr in ("net", "local", "js", "dialog"):
            if hasattr(self, attr):
                setattr(spider, attr, getattr(self, attr))
        return spider

    def loadModule(self, name):
        runtime = getattr(self, "runtime", None)
        if runtime is not None and hasattr(runtime, "load_reference"):
            return runtime.load_reference(name)
        if runtime is not None and hasattr(runtime, "load_module"):
            return runtime.load_module(name)
        base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        sys_module = __import__("sys").modules.get(type(self).__module__)
        src_dir = os.path.dirname(os.path.abspath(getattr(sys_module, "__file__", "") or ""))
        path = os.path.join(src_dir, str(name).replace(".", os.sep) + ".py")
        if not os.path.isfile(path):
            path = os.path.join(base, str(name).replace(".", os.sep) + ".py")
        return SourceFileLoader(str(name), path).load_module()

    def proxyUrl(self, params=None, local=True):
        params = {} if params is None else dict(params)
        base = os.environ.get("SD_PROXY_BASE", "http://127.0.0.1:9978").rstrip("/")
        query = urllib.parse.urlencode({"do": "py", "siteKey": self.siteKey, **params})
        return base + "/proxy?" + query

    def danmakuUrl(self, id):
        return f"spider://{self.siteKey}/{id}" if id else ""

    def log(self, msg):
        print(json.dumps(msg, ensure_ascii=False) if isinstance(msg, (dict, list)) else str(msg))

    @staticmethod
    def link(name, target):
        if not isinstance(target, dict):
            raise TypeError("link requires a target dict")
        payload = json.dumps(target, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        return f"[a=cr:{payload}/]{name!s}[/a]"

    @staticmethod
    def page(items, pg, limit, total=None):
        pg = max(1, int(pg))
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("page requires a positive limit")
        if total is None:
            total = len(items)
            items = items[(pg - 1) * limit: pg * limit]
        return {
            "list": items,
            "page": pg,
            "pagecount": max(1, (total + limit - 1) // limit),
            "limit": limit,
            "total": total,
        }
