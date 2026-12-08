"""T4 站点探测（第二层：remote / direct / page 三分类）。

TVBox 的 type=4 是「remote 远程采集接口」，不同源实际有三种形态，必须按响应内容分流：

1. remote：返回 CMS 风格 JSON（{"class":[...],"list":[...]}），网盘搜索/聚合源常见。
   调用方式：`GET api&ac=list` 取分类 → `GET api&wd=关键词` 搜索 → `GET api&ac=detail&ids=<vod_id>` 取播放地址。
   这类站点的 api 是接口，**不能拿去做 ffprobe 测速**；只有 detail 返回真实 m3u8/mp4 时才交第三层。
2. direct：响应就是媒体（Content-Type video/*、#EXTM3U、或以 .m3u8/.mp4/.flv 结尾），api 直接当播放地址。
3. page：响应是 HTML 播放页，先嗅探页面里的 m3u8/mp4，拿到直链再交第三层。

本层只打标、不增删站点（网络异常也保留，probe_level=0 由导出阈值过滤）。
"""

from __future__ import annotations

import json
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, urlparse

from script.service.probe.base_probe import BaseProbe
from script.service.probe import score
from script.utils.play_url_helper import (
    decode_play_ref, extract_line_episodes, first_http,
)
from script.service.probe.video_probe import sniff_media_url
from script.utils.log_helper import log_info, log_warn
from script.utils.url_safety import is_private_host, normalize_url

import requests

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/122.0 Safari/537.36")
_BODY_LIMIT = 262144          # 只读前 256KB 判断形态，避免大列表接口拖时间
_MEDIA_CT = ("video/", "audio/", "application/vnd.apple.mpegurl", "application/x-mpegurl")
_MEDIA_PATH_EXT = (".m3u8", ".mp4", ".flv", ".mkv", ".ts")
_EP_SPLIT_RE = re.compile(r"[#$]")


def _append_query(api: str, query: str) -> str:
    """在已有 query（如 ?token=xxx）后面追加参数，统一用 &。"""
    if not api:
        return ""
    return api + ("&" if "?" in api else "?") + query


def _looks_media_url(url: str) -> bool:
    if not isinstance(url, str):
        return False
    low = url.lower().split("#")[0]
    return urlparse(low).path.endswith(_MEDIA_PATH_EXT) or "m3u8" in low


def _first_http(text: str) -> str:
    for chunk in _EP_SPLIT_RE.split(text or ""):
        for part in re.split(r"\${1,3}", chunk):
            part = part.strip()
            if part.lower().startswith(("http://", "https://")):
                return part
    return ""


def _parse_play_url(vod: dict, limit: int = 0) -> Tuple[str, list, list]:
    """从 vod_play_url / vod_play_from 抽首集直链 + 线路池。

    返回 (首条可直测/可解码 http 地址, 可测线路, 完整线路池)。
    `CMS4K-...` 这类加密播放入口不再直接丢弃，先做确定性解码；解不出时仍把原始
    线路放进 `play_candidates_all`，供测速、导出和缓存保留完整信息。
    """
    raw_lines = extract_line_episodes(vod, limit_lines=limit)
    if not raw_lines:
        return "", [], []
    lines, first = [], ""
    for ln in raw_lines:
        raw = str(ln.get("url") or ln.get("ep_raw") or "")
        decoded = decode_play_ref(raw)
        if decoded:
            ln["url"] = decoded
            ln["resolved"] = True
        else:
            ln["url"] = raw
            ln["resolved"] = False
        if decoded or first_http(raw):
            lines.append({
                "flag": ln.get("flag") or "线路",
                "url": decoded or first_http(raw),
                "eps": ln.get("eps") or [],
                "ep_raw": raw,
                "episodes": ln.get("episodes") or [],
                "line_index": ln.get("line_index") or 0,
            })
        if not first and (decoded or first_http(raw)):
            first = decoded or first_http(raw)
    return first, lines, raw_lines


def _json_doc(text: str) -> Optional[dict]:
    text = (text or "").strip().lstrip("\ufeff")
    if not text.startswith(("{", "[")):
        return None
    try:
        doc = json.loads(text)
    except Exception:  # noqa: BLE001
        # 截断的 JSON（256KB 上限）尝试补右括号
        try:
            doc = json.loads(
                text
                + "]" * max(0, text.count("[") - text.count("]"))
                + "}" * max(0, text.count("{") - text.count("}"))
            )
        except Exception:  # noqa: BLE001
            return None
    return doc if isinstance(doc, dict) else {"list": doc}


class T4Probe(BaseProbe):
    """T4 站点分类与深测（remote / direct / page）。"""

    name = "t4"

    def __init__(self, timeout: int = 7, workers: int = 8,
                 search_word: str = "爱", do_search: bool = True,
                 extra_search_words: Optional[List[str]] = None,
                 sniff: bool = True, sniff_timeout: float = 8.0,
                 browser_sniffer=None, browser_timeout: float = 10.0,
                 parser_resolver=None):
        self.timeout = timeout
        self.connect_timeout = min(4, max(1, int(timeout)))
        self.workers = max(1, int(workers))
        self.search_word = search_word or "爱"
        self.extra_search_words = [str(w).strip() for w in (extra_search_words or []) if str(w).strip()]
        self.do_search = bool(do_search)
        self.sniff = bool(sniff)
        self.sniff_timeout = float(sniff_timeout)
        self.browser_sniffer = browser_sniffer
        self.browser_timeout = max(2.0, float(browser_timeout))
        self.parser_resolver = parser_resolver

    # ---------------- HTTP ----------------
    def _fetch(self, url: str, limit: int = _BODY_LIMIT, attempts: int = 2) -> Tuple[int, str, str, bytes]:
        """返回 (status, content_type, text, raw)；只读前 limit 字节。

        T4 站点的 PHP/接口常被 WAF 拦一次就断连，失败重试一次（带完整浏览器头）成功率明显更高。
        """
        headers = {
            "User-Agent": _UA,
            "Accept": "text/html,application/json,application/xhtml+xml,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Connection": "close",
        }
        last_err: Optional[Exception] = None
        try:
            from script.utils.http_client import get_thread_session
            sess = get_thread_session()
        except Exception:  # noqa: BLE001
            sess = requests
        for i in range(max(1, attempts)):
            try:
                resp = sess.get(url, headers=headers,
                                    timeout=(self.connect_timeout, self.timeout),
                                    verify=False, stream=True, allow_redirects=True)
                ctype = (resp.headers.get("content-type") or "").lower()
                status = resp.status_code
                buf = b""
                try:
                    for chunk in resp.iter_content(65536):
                        buf += chunk
                        if len(buf) >= limit:
                            break
                finally:
                    resp.close()
                return status, ctype, buf.decode("utf-8", "ignore"), buf
            except Exception as e:  # noqa: BLE001
                last_err = e
                if i + 1 < attempts:
                    time.sleep(0.25)
        if last_err is not None:
            raise last_err
        return 0, "", "", b""

    # ---------------- 分类 ----------------
    @staticmethod
    def _classify(ctype: str, text: str, url: str) -> str:
        low = (text or "")[:2000].lstrip().lower()
        if any(k in ctype for k in _MEDIA_CT) or low.startswith("#extm3u"):
            return "direct"
        if low.startswith(("{", "[")):
            return "remote"
        if low.startswith(("<!doctype", "<html")) or "<head" in low or "<body" in low:
            return "page"
        return "direct" if _looks_media_url(url) else "unknown"

    # ---------------- remote 深测 ----------------
    def _probe_remote(self, item: Any, api: str, doc: dict) -> None:
        extra = item.additional
        classes = doc.get("class") or []
        extra["t4_class_count"] = len(classes) if isinstance(classes, list) else 0
        search_ok, search_items = False, []
        if self.do_search:
            # 先试配置的 4K 片名，再退回默认“爱”：T4 只取第一条结果，
            # 默认词命中往往不是 4K 片，先用高概率 4K 片名能少漏一批。
            words = self.extra_search_words + [self.search_word]
            words = list(dict.fromkeys(w for w in words if w))
            tried = []
            for word in words:
                tried.append(word)
                try:
                    _, _, s_text, _ = self._fetch(
                        _append_query(api, "wd=" + quote(word)), limit=_BODY_LIMIT)
                    s_doc = _json_doc(s_text) or {}
                    items = s_doc.get("list") or []
                    if isinstance(items, list) and items:
                        search_items = items
                        search_ok = True
                        extra["t4_search_word"] = word
                        break
                except Exception as e:  # noqa: BLE001
                    extra["t4_search_msg"] = str(e)[:100]
            extra["t4_search_words_tried"] = tried
            extra["t4_search_count"] = len(search_items) if isinstance(search_items, list) else 0
        # remote 接口的「可用」= 分类可读且搜索可用（客户端拿接口自行解析播放，detail 直链非必需）
        if search_ok:
            level, grade, usable = score.LEVEL_USABLE, "A", True
            status = "ok"
        elif extra["t4_class_count"]:
            level, grade, usable = 610, "C", False
            status = "search_fail"
        else:
            level, grade, usable = 200, "D", False
            status = "empty"
        extra.update({
            "probe_kind": "t4",
            "t4_kind": "remote",
            "probe_steps": {"category": "ok" if extra["t4_class_count"] else "nt",
                            "search": "ok" if search_ok else "fail"},
            "probe_bits": {"u": 7 if search_ok else 0,
                           "b": 1 if extra["t4_class_count"] else 0, "sig": "T4R"},
            "probe_level": level,
            "probe_grade": grade,
            "probe_usable": usable,
            "probe_degraded": False,
            "probe_status": status,
        })
        # detail：拿第一条结果的播放地址（可能是直链、可解码入口，也可能是网盘分享串）
        play_url, play_lines, play_all = "", [], []
        note = ""
        vod = None
        if isinstance(search_items, list) and search_items:
            vod = search_items[0] if isinstance(search_items[0], dict) else None
        if vod and vod.get("vod_id"):
            try:
                _, _, d_text, _ = self._fetch(
                    _append_query(api, "ac=detail&ids=" + quote(str(vod["vod_id"]))),
                    limit=_BODY_LIMIT)
                d_doc = _json_doc(d_text) or {}
                items = d_doc.get("list") or []
                if isinstance(items, list) and items and isinstance(items[0], dict):
                    play_url, play_lines, play_all = _parse_play_url(items[0])
            except Exception as e:  # noqa: BLE001
                note = f"detail 失败: {str(e)[:80]}"
        if play_lines or play_all:
            if play_url:
                extra["play_url"] = play_url
            if play_lines:
                extra["play_lines"] = play_lines
            # 完整的原始线路池：包含 CMS4K-... / 相对 ID 等不可直测入口，供 4K resolver 使用
            extra["play_candidates_all"] = play_all
            extra["t4_play"] = "direct_or_page" if play_url else "encoded"
            if not play_url:
                note = note or "detail 返回非 http 播放入口（已保留原始线路，交由 4K 解析器）"
        else:
            extra["t4_play"] = "netdisk" if vod and str(vod.get("vod_id", "")).lower().startswith(("http", "magnet")) else "empty"
            note = note or "detail 未返回可播放直链（网盘聚合源需客户端解析）"
        extra["probe_msg"] = (
            f"T4R level={extra['probe_level']} class={extra['t4_class_count']} "
            f"search={'ok' if search_ok else 'fail'} play={extra['t4_play']}"
            + (f" | {note}" if note else "")
        )

    # ---------------- 单站 ----------------
    def _probe_one(self, item: Any) -> Tuple[Any, str]:
        extra = item.additional
        api = normalize_url((getattr(item, "api", "") or "").strip())
        extra.setdefault("probe_kind", "t4")
        if not api.lower().startswith(("http://", "https://")):
            extra.update({"probe_level": 0, "probe_status": "invalid",
                          "t4_kind": "invalid", "probe_msg": "t4 api 为空或非 http"})
            return item, "invalid"
        if is_private_host(api, resolve_dns=True):
            extra.update({"probe_level": 0, "probe_status": "invalid",
                          "t4_kind": "private", "probe_msg": "t4 api 为私网/本地地址"})
            return item, "invalid"
        try:
            status, ctype, text, raw = self._fetch(api)
        except Exception as e:  # noqa: BLE001
            # 部分站点只放行 http 或 TLS 握手被中间设备打断，降级再试一次
            if api.lower().startswith("https://"):
                try:
                    status, ctype, text, raw = self._fetch("http://" + api[8:])
                except Exception:  # noqa: BLE001
                    status = 0
            else:
                status = 0
            if not status:
                extra.update({"probe_level": 0, "probe_status": "invalid",
                              "t4_kind": "network_error",
                              "probe_msg": f"t4 网络失败 {type(e).__name__}: {str(e)[:100]}",
                              "probe_layers": {**(extra.get("probe_layers") or {}), "deep": "fail"}})
                return item, "network_error"
        if status >= 400:
            extra.update({"probe_level": 0, "probe_status": "invalid",
                          "t4_kind": "http_error", "t4_http_status": status,
                          "probe_msg": f"t4 status={status}",
                          "probe_layers": {**(extra.get("probe_layers") or {}), "deep": "fail"}})
            return item, "http_error"

        kind = self._classify(ctype, text, api)
        extra["t4_kind"] = kind
        extra["probe_layers"] = {**(extra.get("probe_layers") or {}), "deep": "ok"}
        if kind == "remote":
            doc = _json_doc(text)
            if doc:
                if not (doc.get("class") or doc.get("list")) and (doc.get("sites") or doc.get("urls") or doc.get("spider")):
                    # 这是 TVBox 配置/多仓清单，不是可播接口：靠客户端按清单再取源
                    extra.update({
                        "t4_kind": "config", "probe_status": "config_only", "probe_level": 0,
                        "probe_msg": "t4 返回 TVBox 配置清单（sites/urls），不是采集接口",
                    })
                    return item, "config"
                self._probe_remote(item, api, doc)
                return item, "remote"
            kind = "unknown"
            extra["t4_kind"] = kind
        if kind == "direct":
            extra.update({
                "probe_level": score.LEVEL_USABLE,
                "probe_status": "ok", "probe_grade": "A",
                "probe_steps": {"t4": "ok"},
                "probe_bits": {"u": 7, "b": 0, "sig": "T4D"},
                "probe_usable": True, "probe_degraded": False,
                "play_url": api, "play_lines": [{"flag": "t4", "url": api}],
                "probe_msg": f"T4D 直链 level={score.LEVEL_USABLE}",
            })
            return item, "direct"
        if kind == "page":
            stats: dict = {}
            direct = ""
            parser_name = ""
            # 官方平台播放页优先按 parses.flag 调解析器；非官方页才走通用页面嗅探。
            if self.parser_resolver is not None and getattr(self.parser_resolver, "available", False):
                platform = self.parser_resolver.platform_for(api)
                if platform:
                    got = self.parser_resolver.resolve_any(api, timeout=min(self.sniff_timeout, 8))
                    if got.get("ok") and got.get("url"):
                        direct = got["url"]
                        parser_name = got.get("parser", "")
                    else:
                        extra["parser_status"] = got.get("reason", "")
            if not direct and self.sniff:
                direct = sniff_media_url(
                    api, self.sniff_timeout, stats=stats,
                    browser_sniffer=self.browser_sniffer,
                    browser_timeout=self.browser_timeout,
                )
            extra["sniff_attempt"] = bool(self.sniff)
            extra["sniff_pages"] = stats.get("pages", 0)
            extra["sniff_hit"] = bool(direct and not parser_name)
            if direct:
                extra.update({
                    "probe_level": score.LEVEL_USABLE, "probe_status": "ok", "probe_grade": "A",
                    "probe_steps": {"t4": "ok"}, "probe_bits": {"u": 7, "b": 0, "sig": "T4P"},
                    "probe_usable": True, "probe_degraded": False,
                    "play_url": direct, "play_lines": [{"flag": "t4", "url": direct}],
                    "play_page_url": api,
                    "speed_source": "parser" if parser_name else "sniff",
                    "probe_msg": (f"T4P 官方解析器 {parser_name} 命中 level={score.LEVEL_USABLE}"
                                  if parser_name else
                                  f"T4P 页面嗅探成功 level={score.LEVEL_USABLE}"),
                })
                if parser_name:
                    extra["play_mode"] = "official_parser"
                    extra["play_parser"] = parser_name
                else:
                    extra["sniffed_url"] = direct
                return item, "page_parser" if parser_name else "page_sniffed"
            extra.update({
                "probe_level": 0, "probe_status": "sniff_failed",
                "probe_steps": {"t4": "fail"}, "probe_usable": False,
                "probe_msg": "T4P 页面可达但未嗅探到 m3u8/mp4",
            })
            return item, "page_no_media"
        extra.update({
            "probe_level": 0, "probe_status": "unknown",
            "probe_msg": f"t4 响应形态未知 ctype={ctype[:40]}",
        })
        return item, "unknown"

    # ---------------- 主流程 ----------------
    def run(self, item_list: List[Any]) -> List[Any]:
        items = [it for it in (item_list or []) if getattr(it, "additional", None) is not None]
        t4_items = [it for it in items if getattr(it, "type", 0) == 4]
        if not t4_items:
            log_info("T4Probe 无 type=4 站点，跳过")
            return list(item_list or [])
        log_info(f"T4Probe 开始：站点={len(t4_items)} 并发={self.workers} "
                 f"搜索={self.do_search} 嗅探={self.sniff}")
        stats: Dict[str, int] = {}
        executor: Optional[ThreadPoolExecutor] = None
        try:
            executor = ThreadPoolExecutor(max_workers=min(self.workers, len(t4_items)))
            futures = {executor.submit(self._probe_one, it): it for it in t4_items}
            done = 0
            for fut in as_completed(futures):
                _, kind = fut.result()
                stats[kind] = stats.get(kind, 0) + 1
                done += 1
                if done % 20 == 0 or done == len(t4_items):
                    log_info(f"[T4Probe] 进度 {done}/{len(t4_items)} 形态={dict(stats)}")
        except KeyboardInterrupt:
            log_warn("⚠收到 Ctrl-C，T4Probe 停止派发新任务")
            raise
        finally:
            if executor is not None:
                executor.shutdown(wait=True)
        log_info(f"T4Probe 完成：探测={len(t4_items)} 形态分布={dict(stats)}")
        return list(item_list or [])
