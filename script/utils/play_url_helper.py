"""播放线路/剧集解析的公共小工具。

这里不放任何站点探测逻辑，只做三件事：

1. 按 FongMi 约定拆出 `vod_play_from` / `vod_play_url` 的线路和剧集；
2. 保留原始剧集引用（相对 ID、加密串、token 串都不丢），供运行时再次 playerContent；
3. 对常见的“非 http 播放串”做确定性的解码（URL 编码 / base64 / 简单 JSON）。

4K 探测最怕的是在详情阶段就把非 http 线路过滤掉，后面只能围绕一条 sample 转。
因此本模块的 `extract_line_episodes()` 故意不过滤协议，只把原始值完整带出来。
"""
from __future__ import annotations

import base64
import json
import re
from typing import Any, Dict, List, Optional
from urllib.parse import unquote

_HTTP_PREFIX = ("http://", "https://")


def split_lines(play_url: Any) -> List[str]:
    """多线路分隔符 `$$$`。"""
    return [p for p in str(play_url or "").split("$$$")]


def split_episodes(line: Any) -> List[tuple[str, str]]:
    """单线路 → [(集名, 原始集引用)]；`#` 分集，`name$url` 取后半段。"""
    eps: List[tuple[str, str]] = []
    for i, seg in enumerate(str(line or "").split("#")):
        seg = seg.strip()
        if not seg:
            continue
        if "$" in seg:
            name, raw = seg.split("$", 1)
            eps.append((name.strip() or f"{i + 1:02d}", raw.strip()))
        else:
            eps.append((f"{i + 1:02d}", seg))
    return eps


def extract_line_episodes(vod: dict, limit_lines: int = 0) -> List[dict]:
    """从 CMS/detail 的 vod 对象抽取**全部线路和全部剧集**。

    返回结构：
        [{
          "flag": "K蓝光",
          "line_index": 1,
          "url": "首集原始引用",
          "ep_raw": "首集原始引用",
          "ep_name": "第01集",
          "eps": ["第01集", "第02集"],
          "episodes": [{"name": "第01集", "raw": "xxx", "index": 1}, ...],
          "ep_count": n
        }]
    """
    if not isinstance(vod, dict):
        return []
    flags = [f.strip() for f in str(vod.get("vod_play_from") or "").split("$$$")]
    raw = str(vod.get("vod_play_url") or vod.get("vod_play_link") or "")
    if not raw:
        return []
    out: List[dict] = []
    for i, chunk in enumerate(split_lines(raw)):
        eps = split_episodes(chunk)
        if not eps:
            continue
        episodes = [
            {"name": name, "raw": raw_ep, "index": j + 1}
            for j, (name, raw_ep) in enumerate(eps)
        ]
        first_name, first_raw = eps[0]
        out.append({
            "flag": flags[i].strip() if i < len(flags) and flags[i].strip() else f"线路{i + 1}",
            "line_index": i + 1,
            "url": first_raw,
            "ep_raw": first_raw,
            "ep_name": first_name,
            "eps": [name for name, _ in eps[:8]],
            "episodes": episodes,
            "ep_count": len(episodes),
        })
        if limit_lines and len(out) >= limit_lines:
            break
    return out


def is_http(value: Any) -> bool:
    return str(value or "").strip().lower().startswith(_HTTP_PREFIX)


def first_http(value: Any) -> str:
    """从单条线路的原始串里找第一个 http 地址（兼容 `$`/`#` 混排）。"""
    for chunk in re.split(r"[#$]", str(value or "")):
        for part in re.split(r"\${1,3}", chunk):
            part = part.strip()
            if is_http(part):
                return part
    return ""


def _json_url(doc: Any) -> str:
    if not isinstance(doc, dict):
        return ""
    for key in ("url", "playUrl", "play_url", "src", "link", "m3u8"):
        value = doc.get(key)
        if isinstance(value, str) and is_http(value.strip()):
            return value.strip()
        if isinstance(value, dict):
            for inner in ("url", "src", "link"):
                got = value.get(inner)
                if isinstance(got, str) and is_http(got.strip()):
                    return got.strip()
    return ""


def decode_play_ref(value: Any) -> str:
    """尝试把非 http 播放引用解成 http。

    只做确定性解码，解不出来返回空串，绝不猜：
    - 原文已经是 http；
    - URL 编码 1~2 层；
    - 常见前缀（`json:` / `parse:` / `CMS4K-` / `Ksvideo-`）之后是 base64/json；
    - 纯 base64（标准/URL-safe）解出 http 或 JSON url。
    """
    raw = str(value or "").strip()
    if not raw:
        return ""
    if is_http(raw):
        return raw

    # 前缀：CMS4K-xxxx / CMS4K:xxxx 这类把载荷放在分隔符后面
    payloads = [raw]
    for sep in ("-", ":", "|"):
        if sep in raw:
            left, right = raw.split(sep, 1)
            if left.lower() in ("cms4k", "json", "parse", "ksvideo", "ks", "url", "m3u8"):
                payloads.append(right.strip())

    for payload in payloads:
        text = payload
        for _ in range(2):
            decoded = unquote(text)
            if decoded != text:
                text = decoded
            if is_http(text):
                return text

        # JSON 字符串
        if text.startswith(("{", "[")):
            try:
                doc = json.loads(text)
                got = _json_url(doc)
                if got:
                    return got
            except Exception:  # noqa: BLE001
                pass

        # base64（补齐 padding；标准与 URL-safe 都试）
        compact = re.sub(r"\s+", "", text)
        if 8 <= len(compact) <= 4096 and re.fullmatch(r"[A-Za-z0-9+/_=-]+", compact):
            pad = "=" * (-len(compact) % 4)
            for decoder in (base64.b64decode, base64.urlsafe_b64decode):
                try:
                    blob = decoder(compact + pad).decode("utf-8", "ignore").strip()
                except Exception:  # noqa: BLE001
                    continue
                if is_http(blob):
                    return blob
                if blob.startswith(("{", "[")):
                    try:
                        got = _json_url(json.loads(blob))
                        if got:
                            return got
                    except Exception:  # noqa: BLE001
                        pass
    return ""


def pick_episode(line: dict) -> tuple[str, str, int]:
    """给一条线路挑一个最适合做 4K 实测的剧集。

    优先剧集名带 4K/2160/UHD/高码；其次跳过预告/花絮后的首集；再退到首集。
    返回 (集名, 原始引用, 集序号)。
    """
    episodes = line.get("episodes") if isinstance(line, dict) else None
    if not isinstance(episodes, list) or not episodes:
        raw = str(line.get("url") or line.get("ep_raw") or "")
        return str(line.get("ep_name") or "01"), raw, 1

    def _name(ep: dict) -> str:
        return str(ep.get("name") or "")

    def _is_bad(name: str) -> bool:
        return bool(re.search(r"(预告|花絮|片花|枪版|抢先|试看|特辑|片段)", name, re.I))

    def _is_4k(name: str) -> bool:
        low = name.lower()
        return any(k in low for k in ("4k", "2160", "uhd", "hdr", "高码", "原画", "蓝光"))

    good = [e for e in episodes if isinstance(e, dict) and not _is_bad(_name(e))]
    if not good:
        good = [e for e in episodes if isinstance(e, dict)]
    if not good:
        raw = str(line.get("url") or "")
        return "01", raw, 1
    labeled = [e for e in good if _is_4k(_name(e))]
    chosen = labeled[0] if labeled else good[0]
    return (_name(chosen) or "01", str(chosen.get("raw") or ""),
            int(chosen.get("index") or 1))
