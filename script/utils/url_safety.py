"""URL 归一化与私网地址过滤。

探针链路共用的边界层：
- 修正 ``https://https://...``、``//host/x``、转义斜杠等脏地址；
- 从 TVBox 本地代理地址（``/proxy?do=live&url=...``）里取出真实内层 URL；
- 统一识别 localhost / 回环 / 私网 / link-local / 保留地址，并在需要时做 DNS 解析，
  避免 Docker 里把 127.0.0.1、10.x、192.168.x 当成普通公网目标探测（SSRF）。

约定：本模块只做「地址是否可安全探测」的判断，不发任何网络请求。
"""
from __future__ import annotations

import html
import ipaddress
import re
import socket
import threading
from functools import lru_cache
from typing import Iterable, Optional, Tuple
from urllib.parse import parse_qsl, unquote, urljoin, urlparse

_REPEATED_SCHEME_RE = re.compile(r"^(https?://)(?:(?:https?)://)+", re.I)
_HTTP_SCHEME_RE = re.compile(r"^https?://[^\s/]+", re.I)
_LOCAL_HOSTS = {"localhost", "localhost.localdomain", "0.0.0.0", "::1", "[::1]"}
_PROXY_QUERY_KEYS = ("url", "u", "target", "link", "playurl", "play_url")
_DNS_TIMEOUT = 2.5


def normalize_url(raw: object, base: str = "") -> str:
    """把常见脏 URL 归一成可请求的 http(s) 地址；无法归一返回空串。

    不猜测裸字符串（例如 ``yqk``、``直播链接自定义``）为网址。
    """
    if not isinstance(raw, str):
        return ""
    text = html.unescape(raw).strip().strip("'\"")
    text = text.replace("\\/", "/").replace("\\u0026", "&")
    text = text.replace("\r", "").replace("\n", "").strip()
    if not text:
        return ""
    text = _REPEATED_SCHEME_RE.sub(r"\1", text, count=1)
    if text.startswith("//"):
        text = "https:" + text
    if base and not text.lower().startswith(("http://", "https://")):
        text = urljoin(base, text)
    return text if is_http_url(text) else ""


def is_http_url(url: object) -> bool:
    if not isinstance(url, str):
        return False
    text = url.strip()
    if not _HTTP_SCHEME_RE.match(text):
        return False
    try:
        parsed = urlparse(text)
        return bool(parsed.scheme in ("http", "https") and parsed.netloc)
    except Exception:
        return False


def url_host(url: object) -> str:
    try:
        return (urlparse(str(url or "")).hostname or "").lower().strip("[]")
    except Exception:
        return ""


def _is_private_ip(value: str) -> bool:
    try:
        ip = ipaddress.ip_address(value)
    except ValueError:
        return False
    return bool(
        ip.is_private or ip.is_loopback or ip.is_link_local
        or ip.is_reserved or ip.is_multicast or ip.is_unspecified
    )


@lru_cache(maxsize=2048)
def _resolve_host_ips(host: str) -> Tuple[str, ...]:
    """DNS 解析结果缓存；解析失败或超时返回空，交由实际请求自然失败。

    注意：``socket.getaddrinfo`` 没有 timeout 参数。某些域名/本地 DNS 会卡住
    几十秒甚至永久不返回，因此把解析放到 daemon 线程，主流程最多等
    ``_DNS_TIMEOUT`` 秒；超时后不在本次探测里继续等待。
    """
    if not host:
        return ()
    box: dict = {}

    def _resolve() -> None:
        try:
            infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
            box["ips"] = tuple(sorted({rec[4][0] for rec in infos if rec and rec[4]}))
        except Exception:
            box["ips"] = ()

    resolver = threading.Thread(
        target=_resolve, name="dns-resolve", daemon=True)
    resolver.start()
    resolver.join(_DNS_TIMEOUT)
    if resolver.is_alive():
        return ()
    return box.get("ips", ())


def is_private_host(url: object, resolve_dns: bool = True) -> bool:
    """URL 是否指向本机/私网/保留地址。

    - 字面 IP 直接判断；
    - ``localhost`` 等主机名直接判断；
    - 普通域名在 ``resolve_dns=True`` 时解析，任一 A/AAAA 落在私网即视为私网。
      解析失败返回 False，不阻止后续真实请求（请求会得到 DNS 错误）。
    """
    host = url_host(url)
    if not host or host in _LOCAL_HOSTS:
        return True
    host = host.rstrip(".")
    try:
        return _is_private_ip(host)
    except Exception:
        pass
    if resolve_dns:
        for ip in _resolve_host_ips(host):
            if _is_private_ip(ip):
                return True
    return False


def check_http_url(url: object, allow_private: bool = False,
                   resolve_dns: bool = True) -> Tuple[bool, str, str]:
    """返回 ``(是否可探测, 原因, 归一化 URL)``。"""
    normalized = normalize_url(url)
    if not normalized:
        return False, "invalid_url", ""
    if not allow_private and is_private_host(normalized, resolve_dns=resolve_dns):
        return False, "private_url", normalized
    return True, "ok", normalized


def is_safe_http_url(url: object, allow_private: bool = False,
                     resolve_dns: bool = True) -> bool:
    return check_http_url(url, allow_private=allow_private, resolve_dns=resolve_dns)[0]


def extract_inner_url(url: object) -> str:
    """从本地代理/跳转地址的 query 中取出真实内层 URL。

    典型：``http://127.0.0.1:9978/proxy?do=live&url=https%3A%2F%2Fx.example%2Flive.m3u``
    取出后仍会走 :func:`normalize_url`，重复 scheme 等脏数据同步修正。
    """
    normalized = normalize_url(url)
    if not normalized:
        return ""
    try:
        query = urlparse(normalized).query
        pairs = parse_qsl(query, keep_blank_values=True)
    except Exception:
        return ""
    for key, value in pairs:
        if str(key).lower() not in _PROXY_QUERY_KEYS:
            continue
        candidate = unquote(str(value or "")).strip()
        candidate = normalize_url(candidate)
        if candidate and candidate != normalized:
            return candidate
    return ""


def iter_public_urls(values: Iterable[object], allow_private: bool = False,
                     resolve_dns: bool = False) -> Iterable[str]:
    """批量归一化并过滤私网地址（默认不做 DNS，避免批量候选时额外阻塞）。"""
    for value in values:
        ok, _, normalized = check_http_url(
            value, allow_private=allow_private, resolve_dns=resolve_dns)
        if ok:
            yield normalized
