"""4K 线路探测（FourKProbe）。

4K 实测主路径使用片名搜索：

- 读取 config.ini `4k_test_titles` 的片名列表；
- CMS JSON / T4 remote 走 `search(片名) → detail → 全部线路`；
- py/js 走运行时 `search(片名) → detail`；
- 命中一条实测宽度 >= min_width 的线路即停止；
- 片名搜索是唯一主路径，不从 `play_candidates_all` / `play_lines` 取首个影片做候选，
  也不走 CMS 4K 分类或首页列表兜底；只有片名搜索（含详情线路）未确认 4K 时，
  才用 pipeline 已缓存的单条 `play_url` 做最后兜底（可用 `4k_last_fallback` 关闭）。
  站点详情里的 4K 标签只用于导出标记和候选排序，不代表实测结果。

过滤策略（在候选线路构建前执行）：
- CMS 站点整站不参与 4K 探测；历史 `4k_status=ok` 的结果只保留导出，不再重测。
- py/js 只过滤线路：线路名命中 `4k_line_exclude_keywords` 的线路全部剧集
  不进入探测；线路名带 4K 标签或历史 `4k_lines` 的线路无条件保留。

片名详情里的播放页/解析页会先做 fresh resolve：py/js 调用
`playerContent(flag, ep_raw)`；返回 parse/jx 页面时再走官方解析器或页面嗅探，
只有拿到真实 m3u8/mp4 直链后才交给 media_open 读分辨率；命中一条实测 4K 即停止。
不增删站点；「线路有 4K 标记」与「实测确认 4K」分开两个字段：

    additional["has_4k_label"] bool     线路名/剧集名里是否带 4K 标记（只代表命名，不代表实测）
    additional["4k_label_lines"] list[str] 带 4K 标记的线路名
    additional["is_4k"]       bool      实测宽度 >= 3000 才算确认 4K（导出可据此过滤）
    additional["4k_lines"]    list[str] 实测确认 4K 的线路名
    additional["4k_status"]   str       ok / label_only / none / no_media /
                                        resolver_error / unsupported_encoding /
                                        insufficient_sample / ffprobe_missing / error
    additional["4k_source"]   str       title:<片名> / fallback:play_url
    additional["4k_title_hit"] str      命中的测试片名（仅片名命中时）
    additional["4k_title_tried"] list   每个片名的 search/detail 状态和匹配审计字段
    additional["4k_confidence"] str     confirmed / probable / possible / absent / unknown
    additional["4k_verdict"]  str     confirmed / absent / unconfirmed / skipped
                                        （unconfirmed = 采样不足/解析失败/无媒体，不能当作“没有 4K”）
    additional["4k_sample_quality"] str sufficient / low / none
    additional["4k_failure_stage"] str  search/detail/resolve/open/sample/ffprobe/...
    additional["4k_lines_total"] int    站点原有详情线路总数（仅统计，不参与候选）
    additional["4k_candidates_total"] int 片名详情候选剧集数
    additional["4k_candidates_tested"] int 实际进入 ffprobe 的候选数
    additional["4k_resolve_failed"] int 无法得到 http 地址的候选数
    additional["4k_budget_skipped"] int 单站时间预算跳过的候选数
    additional["4k_coverage"] float     实测候选 / 候选总数
    additional["max_width"]   int       实测最大宽度（便于排查）
    additional["max_height"]  int       实测最大高度（仅记录，不作判定）
"""

from __future__ import annotations

import json
import os
import re
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeout, as_completed
from typing import Any, List, Optional
from urllib.parse import parse_qsl, quote, urlencode, urljoin, urlsplit, urlunsplit, urlparse

import requests

from script.utils.log_helper import log_info, log_warn
from script.utils.url_safety import is_safe_http_url, normalize_url
from script.service.probe import ffprobe_helper
from script.service.probe.ffprobe_helper import media_open
from script.utils.play_url_helper import (
    decode_play_ref, extract_line_episodes, first_http, is_http, pick_episode,
)
from script.service.probe.video_probe import sniff_media_url
from script.service.probe.sample_hub import get_hub

LEVEL_4K = 700
# 强标签：基本可认为线路名明确宣称 4K。
K4_STRONG_KEYWORDS = ("4k", "2160", "uhd")
# 中标签：可能是高码/蓝光，但也可能只是 1080P 高码。
K4_MEDIUM_KEYWORDS = ("hdr", "臻享", "臻彩", "蓝光", "原画", "高码")
# 弱标签：只能说明“高清热门/云盘”，不能作为 4K 依据。
K4_WEAK_KEYWORDS = ("超清", "zijian", "zj", "高码云", "联通云", "移动云", "天翼云")
K4_KEYWORDS = tuple(dict.fromkeys(
    K4_STRONG_KEYWORDS + K4_MEDIUM_KEYWORDS + K4_WEAK_KEYWORDS
))
MIN_WIDTH = 3000      # 实测宽度 >=3000 才判 4K（高度只在横屏/竖屏差异大时不可靠，不参与判定）
MIN_OPENED_SAMPLE = 2  # 未命中时至少打开 2 条，才允许判定 label_only / none
# 片名允许的“版本后缀”：空枪2、空枪第二季、空枪剧场版；空枪行动这类不同片名不接受。
_TITLE_EDITION_SUFFIX_RE = re.compile(
    r"^(?:\d{1,2}|第[一二三四五六七八九十0-9]{1,3}[季部集篇]|"
    r"上|下|前传|续集|续|电影版|剧场版|特别篇|完结篇|最终章|"
    r"4k|2160|uhd|hdr|蓝光|高清|超清|国语|粤语|中字|双语|"
    r"完整版|未删减|加长版|电影|电视剧|动漫|动画)$",
    re.I,
)
# 4K 线路过滤：CMS 采集站常见的线路名/技术标识。只作用于 py/js 的线路，
# 不整站跳过；命中后该线路的全部剧集都不进入 4K 探测。
# 注意：这里不含 `蓝光/超清`，避免把普通 1080P 线路误当成 4K 标签而保留。
LINE_FILTER_4K_TOKENS = ("4k", "2160", "uhd", "hdr", "臻享", "臻彩", "原画", "高码",
                         "qijiyun4k", "ns4k", "4k-ykt")
DEFAULT_LINE_EXCLUDE_KEYWORDS = tuple("""
feifan ffm3u8 wjm3u8 jinyingyun jinyingm3u8
dytt dyttm3u8 subyun subm3u8 jsyun jsm3u8 gsyun gsm3u8
dbm3u8 tym3u8 wsym3u8 ukyun ukm3u8 hhyun hhm3u8
yym3u8 nnm3u8 modum3u8 mym3u8 hyyun hym3u8
mtm3u8 tpm3u8 tpiframe sdm3u8 xlyun xlm3u8
360zy bfzym3u8 didi dzm3u8 dzyun heihei huosu
liangzi lzm3u8 mtyun ruyi snm3u8 xigua xiguam3u8
zuidam3u8 hnyun hnm3u8
金鹰 速博 红牛 光速
极速 暴风 如意 天堂 西瓜
1080zyk 非凡 量子 rym3u8
""".split())
_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/122.0 Safari/537.36")
_EP_SPLIT_RE = re.compile(r"[#$]")
# 播放页/解析页判定：这些地址不能直接交给 ffprobe，必须先走 parses 或页面嗅探。
_PAGE_PATH_RE = re.compile(
    r"(?:\.html?|\.php|\.asp|\.aspx|\.jsp)$|/play(?:[/_.]|$)|/vodplay|/vplay", re.I)
_PAGE_QUERY_KEYS = {"url", "play", "vurl", "playurl", "jx", "parse", "link", "target"}



def _append_query(api: str, query: str) -> str:
    """合并查询参数；同名参数（尤其 ac=list → ac=detail）以新值为准。

    CMS 站点常见 api 自带 `?ac=list`，直接追加 `ac=detail` 会变成重复 ac，
    服务端通常沿用第一个 ac，导致 detail 搜索/详情拿不到播放地址。
    """
    try:
        parts = urlsplit(api)
        old = parse_qsl(parts.query, keep_blank_values=True)
        new = parse_qsl(str(query or ""), keep_blank_values=True)
        new_keys = {k for k, _ in new}
        merged = [(k, v) for k, v in old if k not in new_keys] + new
        return urlunsplit((parts.scheme, parts.netloc, parts.path,
                           urlencode(merged), parts.fragment))
    except Exception:  # noqa: BLE001
        return api + ("&" if "?" in api else "?") + query


def _doc_items(doc: dict) -> list:
    """兼容常见 CMS 返回结构：list/data/result，以及 data 下再包 list。"""
    if not isinstance(doc, dict):
        return []
    for key in ("list", "data", "result", "videos"):
        value = doc.get(key)
        if isinstance(value, list):
            return value
        if isinstance(value, dict):
            for inner in ("list", "data"):
                if isinstance(value.get(inner), list):
                    return value[inner]
    return []


def _http_session():
    """线程本地复用 session：4K 片名 search/detail 每站 3~9 次请求，keep-alive 省握手。"""
    try:
        from script.utils.http_client import get_thread_session
        return get_thread_session(pool_size=12)
    except Exception:  # noqa: BLE001
        return requests


def _get_json(api: str, query: str, timeout: float) -> dict:
    # 跨站点/跨阶段共享 search/detail 小接口：同一 api+query 本轮只请求一次
    hub = get_hub()
    key = f"{api}|{query}|{int(max(5.0, timeout))}"
    return hub.memo("4k-json", key, lambda: _get_json_raw(api, query, timeout))


def _get_json_raw(api: str, query: str, timeout: float) -> dict:
    try:
        resp = _http_session().get(_append_query(api, query), timeout=(4, max(5.0, timeout)),
                            headers={"User-Agent": _UA, "Accept": "application/json,*/*"},
                            verify=False, stream=True)
        try:
            body = resp.raw.read(262144, decode_content=True) or b""
        finally:
            resp.close()
        text = body.decode("utf-8", "ignore").strip().lstrip("\ufeff")
        # 兼容 jsonp / 前后杂字符
        start = min([i for i in (text.find("{"), text.find("[")) if i >= 0], default=-1)
        if start < 0:
            return {}
        doc = json.loads(text[start:])
        return doc if isinstance(doc, dict) else {"list": doc}
    except Exception:  # noqa: BLE001
        return {}


def _first_http(text: str) -> str:
    for chunk in _EP_SPLIT_RE.split(text or ""):
        for part in re.split(r"\${1,3}", chunk):
            part = part.strip()
            if part.lower().startswith(("http://", "https://")):
                return part
    return ""


def _extract_url_lines(vod: dict, limit: int = 6) -> List[dict]:
    """从 detail vod 抽可解码的线路；保留原始引用，供运行时二次解析。"""
    raw_lines = extract_line_episodes(vod, limit_lines=limit)
    lines = []
    for ln in raw_lines:
        raw = str(ln.get("ep_raw") or ln.get("url") or "")
        decoded = decode_play_ref(raw)
        got = decoded or first_http(raw)
        if not got:
            continue
        lines.append({
            "flag": ln.get("flag") or f"线路{ln.get('line_index') or len(lines) + 1}",
            "url": got,
            "ep_raw": raw,
            "eps": ln.get("eps") or [],
            "episodes": ln.get("episodes") or [],
            "line_index": ln.get("line_index") or 0,
        })
        if limit and len(lines) >= limit:
            break
    return lines


def _line_has_4k(line: dict) -> bool:
    """线路是否带 4K 标记：只看线路名 / 剧集名，不扫 URL。

    CDN token 是长随机串，里面偶尔含 `4K` 子串；之前 `wzxxcz_be50/ fdf` 的
    `sample` 就是这样被误标成 4K 的。最终是否 4K 仍由 ffprobe width 决定。
    """
    if _is_4k_name(str(line.get("flag") or "")):
        return True
    return any(_is_4k_name(str(n)) for n in (line.get("eps") or []))


def _is_4k_name(name: str) -> bool:
    low = (name or "").lower()
    return any(k in low for k in K4_KEYWORDS)


def _line_4k_tier(line: dict) -> str:
    """线路名的 4K 置信分层：strong / medium / weak / none。

    只做命名分层，不参与“是否 4K”的最终判定；最终仍由 ffprobe width 决定。
    """
    text = _norm_match_text(line.get("flag"))
    eps = line.get("eps") or []
    if isinstance(eps, list):
        text += " " + " ".join(_norm_match_text(n) for n in eps)
    if any(k in text for k in K4_STRONG_KEYWORDS):
        return "strong"
    # 云盘/超清/zijian 的“高码”只是云盘转码标记，先于普通“高码”判为弱标签。
    if any(k in text for k in K4_WEAK_KEYWORDS):
        return "weak"
    if any(k in text for k in K4_MEDIUM_KEYWORDS):
        return "medium"
    return "none"


def _line_tier_rank(tier: str) -> int:
    return {"strong": 0, "medium": 1, "weak": 2, "none": 3}.get(tier, 3)


def _norm_title(name: str) -> str:
    """片名归一化：去掉括号注释、年份、标点和空白，便于搜索命中。"""
    text = str(name or "").strip().lower()
    text = re.sub(r"[\(（\[【].*?[\)）\]】]", "", text)
    text = re.sub(r"(19|20)\d{2}", "", text)
    return re.sub(r"[^\w]+", "", text, flags=re.UNICODE)


def _pick_title_vod(items: List[Any], title: str, recent_years: int = 2) -> tuple:
    """从搜索结果中挑最像目标片名的条目，返回 (vod, note)。

    只接受归一化后的完全相等，或“目标片名 + 允许的版本后缀”（空枪2 /
    空枪第二季 / 空枪剧场版）。不再接受 `目标名 in 结果名` 的任意子串，
    避免 `空枪行动` 这类不同片名被误当成目标片名。
    """
    best, best_score, best_note = None, 0, ""
    target = _norm_title(title)
    if not target:
        return None, "空片名"
    year_floor = 0
    if recent_years and recent_years > 0:
        year_floor = time.localtime().tm_year - int(recent_years)
    for vod in items:
        if not isinstance(vod, dict):
            continue
        name = str(vod.get("vod_name") or "")
        remarks = str(vod.get("vod_remarks") or "")
        if re.search(r"(预告|花絮|枪版|抢先|试看)", name + remarks, re.I):
            continue
        name_norm = _norm_title(name)
        if not name_norm:
            continue
        match_type = ""
        if name_norm == target:
            score, match_type = 100, "exact"
        elif name_norm.startswith(target):
            suffix = name_norm[len(target):]
            if suffix and _TITLE_EDITION_SUFFIX_RE.match(suffix):
                score, match_type = 90, "edition"
        if not match_type:
            continue
        year = 0
        year_text = str(vod.get("vod_year") or "")
        year_match = re.search(r"(19|20)\d{2}", year_text)
        if year_match:
            year = int(year_match.group(0))
        if year_floor and year and year < year_floor:
            continue
        if year_floor and year:
            score += 10
        if _is_4k_name(remarks) or _is_4k_name(name):
            score += 5
        if score > best_score:
            vod["_match_score"] = score
            vod["_match_type"] = match_type
            vod["_match_year"] = year
            best, best_score = vod, score
            best_note = f"{name[:24]} year={year or '?'} match={match_type}"
    return best, best_note or "未匹配到目标片名"


def _query_keys(url: str) -> set:
    try:
        return {str(k).lower() for k, _ in parse_qsl(urlparse(url).query, keep_blank_values=True)}
    except Exception:  # noqa: BLE001
        return set()


def _has_media_query(url: str) -> bool:
    low = str(url or "").lower()
    query = urlparse(low).query
    return any(x in query for x in ("m3u8", "mp4", "flv", ".ts", "playlist"))


def _is_play_page(url: str) -> bool:
    """是否是播放页/解析页，而不是可直接 ffprobe 的媒体地址。

    重点兼容 `pan1.php?token=...m3u8`：路径虽然是 .php，但 query 里带 m3u8 且没有
    url/jx/parse 这类页面参数，应继续视为媒体；而 `.html`、`/play/...`、
    `?url=https...` 这类必须先解析或嗅探。
    """
    try:
        parsed = urlparse(str(url or ""))
        path = parsed.path or ""
        if _query_keys(url) & _PAGE_QUERY_KEYS:
            return True
        if _PAGE_PATH_RE.search(path):
            if path.lower().endswith((".php", ".jsp")) and _has_media_query(url):
                return False
            return True
        return False
    except Exception:  # noqa: BLE001
        return False


def _is_media_url(url: str) -> bool:
    """明显是媒体地址：路径后缀或 URL 任意位置带 m3u8。

    `pan1.php?token=...m3u8` 这类地址路径没有 .m3u8，但 query/路径里带 m3u8，
    不能再把它当网页去嗅探（嗅探会提前消费一次性 token）。
    反过来，`player.html?url=...m3u8` / `play?url=...` 是播放页，不能因为 query
    里有 m3u8 就当成直链交给 ffprobe。
    """
    if _is_play_page(url):
        return False
    low = str(url or "").lower().split("#")[0]
    path = urlparse(low).path
    return path.endswith((".m3u8", ".mp4", ".flv", ".ts", ".mkv")) or "m3u8" in low


def _line_priority(line: dict) -> tuple:
    """4K 强标签优先，其次中/弱标签；同标签内直链优先、剧集名带 4K 的优先。"""
    url = str(line.get("url") or line.get("ep_raw") or "").lower().split("?")[0]
    tier = _line_4k_tier(line)
    return (
        _line_tier_rank(tier),
        0 if _is_media_url(url) or is_http(url) else 1,
        0 if any(_line_4k_tier({"flag": str(n)}) == "strong"
                 for n in (line.get("eps") or [])) else 1,
    )


def _line_key(line: dict) -> str:
    """去重键：必须保留原始集引用，不能把不同线路的同一个空 URL 合成一条。"""
    raw = str(line.get("ep_raw") or line.get("url") or "")
    return f"{line.get('flag') or ''}|{line.get('line_index') or ''}|{raw}"


def _media_dedup_key(url: str) -> str:
    """按 host/path 去重；忽略 token/签名 query。

    同一 CDN 路径下大量镜像线路只是 query 中 token 不同，逐个 ffprobe 只会
    消耗预算，不能提高 4K 命中率。原始 ep 引用仍保留在候选里，这里只影响
    实际进入 ffprobe 的重复 URL。
    """
    try:
        parts = urlsplit(str(url or ""))
        path = (parts.path or "/").rstrip("/").lower()
        return f"{parts.netloc.lower()}|{path}"
    except Exception:  # noqa: BLE001
        return str(url or "")


def _sort_unique_lines(lines: List[dict], limit: int = 0) -> List[dict]:
    seen, out = set(), []
    for line in sorted(lines, key=_line_priority):
        key = _line_key(line)
        if key in seen:
            continue
        seen.add(key)
        out.append(line)
        if limit and len(out) >= limit:
            break
    return out


def _best_hls_variant(url: str, headers: dict, timeout: float = 8.0) -> str:
    """m3u8 多码率 master → 选分辨率最高（同分辨率取带宽最高）的子流地址。

    ffprobe 打开 master playlist 时只看第一个 variant（通常是 1080p），
    4K master 会被误判成 1080p，这是 4K 漏检的主要技术原因。
    """
    if not str(url).lower().split("?")[0].endswith(".m3u8"):
        return url
    # 带 token/sign/一次性参数的地址不要预读 master：预读会消费 token，
    # 后续 ffprobe 再打开就是 202/403，反而把真 4K 线误判成不可达。
    if re.search(r"(token|expires|sign|pkey|auth|pan1\.php)", str(url), re.I):
        return url
    try:
        resp = _http_session().get(url, timeout=(4, max(5.0, timeout)), headers={
            "User-Agent": _UA, "Accept": "*/*", **(headers or {}),
        }, verify=False, stream=True)
        body = resp.raw.read(65536, decode_content=True) or b""
        resp.close()
    except Exception:  # noqa: BLE001
        return url
    text = body.decode("utf-8", "ignore")
    if "#EXT-X-STREAM-INF" not in text:
        return url
    best_url, best_key = "", (-1, -1)
    lines = [ln.strip() for ln in text.splitlines()]
    for i, line in enumerate(lines):
        if not line.startswith("#EXT-X-STREAM-INF"):
            continue
        res = re.search(r"RESOLUTION=(\d+)x(\d+)", line, re.I)
        bw = re.search(r"BANDWIDTH=(\d+)", line, re.I)
        width = int(res.group(1)) if res else 0
        height = int(res.group(2)) if res else 0
        bandwidth = int(bw.group(1)) if bw else 0
        nxt = ""
        for j in range(i + 1, min(i + 4, len(lines))):
            if lines[j] and not lines[j].startswith("#"):
                nxt = lines[j]
                break
        if not nxt:
            continue
        key = (width, bandwidth)
        if key > best_key:
            best_key, best_url = key, urljoin(url, nxt)
    return best_url or url


def _as_lines(value: Any) -> List[dict]:
    """把 additional["play_lines"] 归一成 [{"flag","url"}...]。

    上游不同探针可能写成 dict / JSON 字符串 / 混合列表，之前直接 when isinstance(dict)
    过滤会让整站素材"看着有、实际取不到"，最终误判 no_media。
    """
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except Exception:  # noqa: BLE001
            return []
    if isinstance(value, dict):
        value = [value]
    if not isinstance(value, list):
        return []
    out: List[dict] = []
    for ln in value:
        if isinstance(ln, str):
            continue
        if isinstance(ln, dict):
            out.append(ln)
    return out


def _has_runtime_material(item: Any) -> bool:
    """站点是否真的有运行时播放素材（jar 静态站没有，必然 no_media）。"""
    extra = getattr(item, "additional", None) or {}
    return str(extra.get("probe_kind") or "") != "jar"


def _has_4k_material(item: Any) -> bool:
    """是否有“值得做 4K 实测”的线路池/线路名，不要求 probe_level>=700。

    低分站点也可能因为播放验证失败（token 一次性）被降级，但详情里明明有
    K蓝光/超级无敌4k/PAN1 等线路；如果只看 probe_level，会直接把这类站点漏掉。
    """
    extra = getattr(item, "additional", None) or {}
    lines = _as_lines(extra.get("play_candidates_all")) or _as_lines(extra.get("play_lines"))
    return any(isinstance(ln, dict) and _line_has_4k(ln) for ln in lines)


def _line_flags(item: Any) -> List[str]:
    extra = getattr(item, "additional", None) or {}
    lines = _as_lines(extra.get("play_candidates_all")) or _as_lines(extra.get("play_lines"))
    out: List[str] = []
    for ln in lines:
        if not isinstance(ln, dict) or not _line_has_4k(ln):
            continue
        flag = str(ln.get("flag") or "")
        if flag and flag not in out:
            out.append(flag)
    return out


def _line_tiers(item: Any) -> dict:
    """站点线路的 4K 标签分层，供目标排序和导出观察使用。"""
    extra = getattr(item, "additional", None) or {}
    lines = _as_lines(extra.get("play_candidates_all")) or _as_lines(extra.get("play_lines"))
    tiers: dict = {}
    for ln in lines:
        if not isinstance(ln, dict):
            continue
        flag = str(ln.get("flag") or "")
        tier = _line_4k_tier(ln)
        if flag and tier != "none":
            tiers[flag] = tier
    return tiers


def _norm_match_text(value: Any) -> str:
    """线路名匹配前的归一化：全半角、大小写、首尾空白。"""
    return unicodedata.normalize("NFKC", str(value or "")).strip().lower()


def _line_has_strict_4k(line: dict) -> bool:
    """过滤阶段使用的 4K 标签判断。

    和 `_line_has_4k` 不同，这里不把 `蓝光/超清` 当成 4K，避免 `非凡蓝光`
    这类普通 1080P 线路因为命中关键词反而被保留。
    """
    text = _norm_match_text(line.get("flag"))
    eps = line.get("eps") or []
    if isinstance(eps, list):
        text += " " + " ".join(_norm_match_text(n) for n in eps)
    return any(k in text for k in LINE_FILTER_4K_TOKENS)


def _is_cms_site(item: Any) -> bool:
    """是否为 CMS 采集站：probe_kind=cms，或 type=1 的 CMS JSON 源。"""
    extra = getattr(item, "additional", None) or {}
    if str(extra.get("probe_kind") or "") == "cms":
        return True
    try:
        return int(getattr(item, "type", 0) or 0) == 1
    except (TypeError, ValueError):
        return False


def _confirmed_4k_flags(extra: dict) -> set:
    """历史已确认/已标记 4K 的线路名，过滤时无条件保留。"""
    out = set()
    for key in ("4k_lines", "4k_label_lines"):
        for value in (extra.get(key) or []):
            text = _norm_match_text(value)
            if text:
                out.add(text)
    return out



def _is_hard_non_direct(item: Any) -> bool:
    """只跳过确实拿不到媒体流的网盘/P2P 源。

    4K 已改为片名搜索：token/parse 即使没有 play_candidates_all，也可能在
    search→detail 后由 py/js runtime 或解析器拿到直链，不能再按“无线路池”跳过。
    """
    extra = getattr(item, "additional", None) or {}
    return str(extra.get("play_kind") or "") in ("cloud", "p2p")


def _probe_level(item: Any) -> int:
    try:
        return int((getattr(item, "additional", None) or {}).get("probe_level") or 0)
    except (TypeError, ValueError):
        return 0


class FourKProbe:
    """对高分段站点自动探测 4K 线路。"""

    name = "4k"

    def __init__(self, thread_pool: int = 6, timeout: float = 12.0,
                 max_lines: int = 0, enable: bool = True, sniff: bool = True,
                 min_width: int = MIN_WIDTH, browser_sniffer=None,
                 browser_timeout: float = 10.0, sample_limit: int = 0,
                 parser_resolver=None, title_probe: bool = True,
                 title_list: Optional[List[str]] = None,
                 title_recent_years: int = 2, title_max: int = 0,
                 title_max_lines: int = 0, title_timeout: float = 8.0,
                 site_timeout: float = 60.0, episodes_per_line: int = 2,
                 phase_timeout: float = 1200.0,
                 exclude_cms: bool = True,
                 last_fallback: bool = True,
                 min_opened: int = MIN_OPENED_SAMPLE,
                 line_exclude_keywords: Optional[List[str]] = None,
                 fair_rotation: bool = True, line_rotation: bool = True,
                 cursor_path: str = ""):
        self.thread_pool = max(1, int(thread_pool))
        self.timeout = float(timeout)
        # 0 = 不限制线路数，由单站时间预算收口
        self.max_lines = max(0, int(max_lines))
        self.enable = bool(enable)
        self.sniff = bool(sniff)
        self.min_width = max(1, int(min_width))
        self.browser_sniffer = browser_sniffer
        self.browser_timeout = max(2.0, float(browser_timeout))
        self.sample_limit = max(0, int(sample_limit))
        self.parser_resolver = parser_resolver
        self.title_probe = bool(title_probe)
        self.title_list = [str(t).strip() for t in (title_list or []) if str(t).strip()]
        self.title_recent_years = max(0, int(title_recent_years))
        self.title_max = max(0, int(title_max))
        self.title_max_lines = max(0, int(title_max_lines))
        self.title_timeout = max(2.0, float(title_timeout))
        self.site_timeout = 0.0 if float(site_timeout) <= 0 else max(10.0, float(site_timeout))
        self.episodes_per_line = max(1, int(episodes_per_line))
        # 整个 4K 阶段的兜底：即使某个第三方库/浏览器/源码调用完全不受控，也不能让
        # 主线程在 as_completed 上无限等待。0=不限制（仅用于人工调试）。
        self.phase_timeout = 0.0 if float(phase_timeout) <= 0 else max(120.0, float(phase_timeout))
        self.exclude_cms = bool(exclude_cms)
        self.last_fallback = bool(last_fallback)
        self.min_opened = max(1, int(min_opened))
        # None=使用内置清单；空列表=关闭线路过滤。
        raw_keywords = (DEFAULT_LINE_EXCLUDE_KEYWORDS if line_exclude_keywords is None
                        else line_exclude_keywords)
        self.line_exclude_keywords = tuple(dict.fromkeys(
            text for text in (_norm_match_text(x) for x in raw_keywords) if text
        ))
        # 阶段预算 deadline（monotonic）；与 phase_timeout 取更早者
        self.stage_deadline: Optional[float] = None
        # 4K 轮转：站点级游标保证每轮 30 个名额向前推进，而不是永远测固定的头部站点；
        # 线路/剧集游标保证单站多轮后逐步覆盖更多线路与集数。
        self.fair_rotation = bool(fair_rotation)
        self.line_rotation = bool(line_rotation)
        self.cursor_path = str(cursor_path or "")
        self.cursor: dict = self._load_cursor()

    # ---------------- 4K 轮转游标 ----------------
    def _cursor_key(self, item: Any) -> str:
        key = str(getattr(item, "key", "") or "").strip()
        if key:
            return key.lower()
        extra = getattr(item, "additional", None) or {}
        return str(extra.get("api") or getattr(item, "api", "") or "").strip().lower()

    def _load_cursor(self) -> dict:
        if not self.cursor_path or not os.path.exists(self.cursor_path):
            return {}
        try:
            with open(self.cursor_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            sites = data.get("sites") if isinstance(data, dict) else {}
            return {str(k): float(v or 0) for k, v in (sites or {}).items()
                    if str(k)}
        except Exception as exc:  # noqa: BLE001
            log_warn(f"FourKProbe 读取轮转游标失败（忽略）：{exc}")
            return {}

    def _save_cursor(self) -> None:
        if not self.cursor_path:
            return
        try:
            parent = os.path.dirname(self.cursor_path)
            if parent and not os.path.isdir(parent):
                os.makedirs(parent, exist_ok=True)
            tmp = self.cursor_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"updated": int(time.time()), "sites": self.cursor},
                          f, ensure_ascii=False)
            os.replace(tmp, self.cursor_path)
        except Exception as exc:  # noqa: BLE001
            log_warn(f"FourKProbe 写入轮转游标失败：{exc}")

    @staticmethod
    def _line_sig(line: dict) -> str:
        raw = str(line.get("ep_raw") or line.get("url") or "")
        return (f"{line.get('flag') or ''}|{line.get('line_index') or ''}|"
                f"{_media_dedup_key(raw) if raw else ''}")

    def _pending_lines(self, item: Any, lines: List[dict]) -> tuple:
        """优先选本站还没测过的线路；全部测过时退回完整列表。"""
        if not self.line_rotation:
            return list(lines or []), 0
        extra = getattr(item, "additional", None) or {}
        probed = {str(x) for x in (extra.get("4k_lines_probed") or [])}
        fresh = [ln for ln in (lines or []) if self._line_sig(ln) not in probed]
        if fresh:
            return fresh, len(lines or []) - len(fresh)
        return list(lines or []), 0

    def _mark_lines_probed(self, item: Any, lines: List[dict]) -> None:
        if not self.line_rotation or not lines:
            return
        extra = getattr(item, "additional", None) or {}
        probed = [str(x) for x in (extra.get("4k_lines_probed") or [])]
        known = set(probed)
        for ln in lines:
            sig = self._line_sig(ln)
            if sig and sig not in known:
                probed.append(sig)
                known.add(sig)
        # 单站线路数通常几十条，留 500 足够覆盖；防止异常站把缓存撑爆。
        extra["4k_lines_probed"] = probed[-500:]

    def set_deadline(self, deadline: Optional[float]) -> None:
        self.stage_deadline = deadline

    def _filter_excluded_lines(self, item: Any, lines: List[dict]) -> tuple:
        """过滤 py/js 中命中 CMS 线路关键词的线路。

        返回 (保留线路, 丢弃线路)。只对 py/js 生效；CMS 整站已在 run() 跳过。
        带 4K 标签或历史确认 4K 的线路无条件保留，避免 `非凡4K` 被 `非凡` 误杀。
        """
        extra = getattr(item, "additional", None) or {}
        kind = str(extra.get("probe_kind") or "")
        if not self.line_exclude_keywords or kind not in ("py", "js"):
            return list(lines or []), []
        confirmed = _confirmed_4k_flags(extra)
        kept: List[dict] = []
        dropped: List[dict] = []
        for line in (lines or []):
            if not isinstance(line, dict):
                continue
            flag = _norm_match_text(line.get("flag"))
            if _line_has_strict_4k(line) or flag in confirmed:
                kept.append(line)
                continue
            if any(word in flag for word in self.line_exclude_keywords):
                dropped.append(line)
                continue
            kept.append(line)
        if dropped:
            dropped_flags = sorted({str(ln.get("flag") or "") for ln in dropped
                                    if str(ln.get("flag") or "")})
            extra["4k_line_filtered"] = int(extra.get("4k_line_filtered") or 0) + len(dropped)
            old_flags = list(extra.get("4k_line_filtered_flags") or [])
            merged = old_flags + [f for f in dropped_flags if f not in old_flags]
            extra["4k_line_filtered_flags"] = merged[:50]
            if not kept:
                extra["4k_line_filter_all"] = True
        return kept, dropped

    def _cms_search_title(self, item: Any, title: str,
                          deadline: Optional[float] = None) -> tuple:
        """CMS/T4 remote：search(片名) → detail，返回 (lines, diag)。"""
        api = normalize_url(str(getattr(item, "api", "") or ""))
        if not api.lower().startswith(("http://", "https://")):
            return [], {"title": title, "status": "unsupported", "reason": "api 非 http"}
        diag = {"title": title, "status": "no_result"}
        for query in (f"wd={quote(title, safe='')}",
                      f"search={quote(title, safe='')}",
                      f"ac=detail&wd={quote(title, safe='')}"):
            if deadline is not None and time.monotonic() >= deadline:
                diag.update({"status": "budget_skipped", "reason": "site_timeout"})
                return [], diag
            doc = _get_json(api, query, self._title_timeout_for(deadline))
            items = _doc_items(doc)
            if not isinstance(items, list) or not items:
                continue
            vod, note = _pick_title_vod(items, title, self.title_recent_years)
            if not vod:
                diag["reason"] = note
                continue
            diag.update({
                "status": "matched",
                "query": query,
                "vod": note,
                "vod_name": str(vod.get("vod_name") or "")[:80],
                "vod_id": str(vod.get("vod_id") or "")[:80],
                "match_score": int(vod.get("_match_score") or 0),
                "match_type": str(vod.get("_match_type") or ""),
                "match_year": int(vod.get("_match_year") or 0),
            })
            # 按 search → detail 走：详情接口拿完整线路；详情失败再退回搜索结果里的 play_url
            lines: List[dict] = []
            if vod.get("vod_id"):
                if deadline is not None and time.monotonic() >= deadline:
                    diag.update({"status": "budget_skipped", "reason": "site_timeout"})
                    return [], diag
                detail = _get_json(
                    api, "ac=detail&ids=" + quote(str(vod["vod_id"]), safe=""),
                    self._title_timeout_for(deadline))
                detail_items = _doc_items(detail)
                if isinstance(detail_items, list) and detail_items and isinstance(detail_items[0], dict):
                    lines = _extract_url_lines(detail_items[0], 0)
                    if lines:
                        diag["via"] = "detail"
            if not lines:
                lines = _extract_url_lines(vod, 0)
                if lines:
                    diag["via"] = "search"
            if lines:
                diag["lines"] = len(lines)
                return lines, diag
            diag["reason"] = "详情无 http 播放地址（可能加密/需解析器）"
        return [], diag

    def _title_timeout_for(self, deadline: Optional[float]) -> float:
        """片名接口的超时不能超过站点剩余预算，避免一个慢请求把整站拖死。"""
        if deadline is None:
            return self.title_timeout
        return max(1.0, min(self.title_timeout, deadline - time.monotonic()))

    def _dynamic_title_groups(self, item: Any, titles: List[str],
                              deadline: Optional[float] = None,
                              on_group=None) -> tuple:
        """py/js：调用运行时 search → detail，返回 (groups, diags)。"""
        extra = item.additional or {}
        kind = str(extra.get("probe_kind") or "")
        api = str(getattr(item, "api", "") or "")
        local = str(extra.get("py_path") if kind == "py" else extra.get("js_path") or "")
        # Docker/旧缓存可能把 /mnt/e/... 写进缓存；在 Windows 本机运行时映射回盘符，
        # 避免 4K fresh resolve 误去下载远端脚本。
        if local.startswith("/mnt/") and os.name == "nt":
            parts = local.split("/")
            if len(parts) >= 4 and len(parts[2]) == 1:
                local = parts[2].upper() + ":\\" + "\\".join(parts[3:])
        source = local if local and os.path.isfile(local) else api
        ext_value = getattr(item, "ext", "") or ""
        if isinstance(ext_value, dict):
            ext = json.dumps(ext_value, ensure_ascii=False)
        else:
            ext = str(ext_value)
        site_key = str(getattr(item, "key", "") or "")
        base_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "../../vendor"))
        groups, diags = [], []
        if not source:
            return groups, [{"title": t, "status": "unsupported", "reason": "无脚本地址"}
                            for t in titles]

        from script.vendor.spider_doctor.core.checker import (
            extract_play_lines, get_list, parse_result,
        )

        if kind == "py":
            rt = None
            try:
                from script.vendor.spider_doctor.runtimes.py_runtime import PyRuntime
                call_timeout = self._title_timeout_for(deadline)
                rt = PyRuntime(source, site_key, ext, timeout=call_timeout,
                               base_root=base_root)
                rt.init(ext)
                for title in titles:
                    if deadline is not None and time.monotonic() >= deadline:
                        diags.append({"title": title, "status": "budget_skipped",
                                      "reason": "site_timeout"})
                        break
                    raw, _, err = rt.search_content(title, False)
                    if err:
                        diags.append({"title": title, "status": "search_error",
                                      "reason": str(err)[:80]})
                        continue
                    vod, note = _pick_title_vod(
                        get_list(parse_result(raw)), title, self.title_recent_years)
                    if not vod:
                        diags.append({"title": title, "status": "no_result", "reason": note})
                        continue
                    if deadline is not None and time.monotonic() >= deadline:
                        diags.append({"title": title, "status": "budget_skipped",
                                      "reason": "site_timeout"})
                        break
                    det_raw, _, det_err = rt.detail_content([str(vod.get("vod_id") or "")])
                    if det_err:
                        diags.append({"title": title, "status": "detail_error",
                                      "reason": str(det_err)[:80],
                                      "vod_name": str(vod.get("vod_name") or "")[:80],
                                      "vod_id": str(vod.get("vod_id") or "")[:80],
                                      "match_score": int(vod.get("_match_score") or 0),
                                      "match_type": str(vod.get("_match_type") or ""),
                                      "match_year": int(vod.get("_match_year") or 0)})
                        continue
                    limit = 0
                    lines = extract_play_lines(det_raw, limit=limit)
                    if lines:
                        group = {"title": title, "lines": lines, "via": "py",
                                 "match": dict(vod)}
                        groups.append(group)
                        diags.append({
                            "title": title, "status": "lines", "lines": len(lines),
                            "vod_name": str(vod.get("vod_name") or "")[:80],
                            "vod_id": str(vod.get("vod_id") or "")[:80],
                            "match_score": int(vod.get("_match_score") or 0),
                            "match_type": str(vod.get("_match_type") or ""),
                            "match_year": int(vod.get("_match_year") or 0),
                        })
                        if on_group is not None and on_group(group):
                            break
                    else:
                        diags.append({"title": title, "status": "no_lines",
                                      "vod_name": str(vod.get("vod_name") or "")[:80],
                                      "vod_id": str(vod.get("vod_id") or "")[:80]})
            except Exception as exc:  # noqa: BLE001
                return groups, diags + [{"title": t, "status": "runtime_error",
                                          "reason": f"{type(exc).__name__}: {str(exc)[:80]}"}
                                         for t in titles]
            finally:
                if rt is not None:
                    try:
                        rt.destroy()
                    except Exception:  # noqa: BLE001
                        pass
            return groups, diags

        if kind == "js":
            rt = rt2 = None
            try:
                from script.vendor.spider_doctor.runtimes.js_runtime import JsRuntime
                call_timeout = max(5.0, self._title_timeout_for(deadline))
                init_call = ("init", {"api": source, "siteKey": site_key, "ext": ext})
                rt = JsRuntime(source, site_key, ext, timeout=call_timeout)
                calls = [init_call] + [("call", {"fn": "search", "args": [t, False, "1"]})
                                       for t in titles]
                results = rt.call_many(calls)
                picked = []
                for title, res in zip(titles, results[1:]):
                    if res.get("err"):
                        diags.append({"title": title, "status": "search_error",
                                      "reason": str(res.get("err"))[:80]})
                        continue
                    vod, note = _pick_title_vod(
                        get_list(parse_result(res.get("raw") or "")), title, self.title_recent_years)
                    if not vod:
                        diags.append({"title": title, "status": "no_result", "reason": note})
                        continue
                    picked.append((title, str(vod.get("vod_id") or ""), vod))
                if picked:
                    rt2 = JsRuntime(source, site_key, ext, timeout=call_timeout)
                    calls2 = [init_call] + [("call", {"fn": "detail", "args": [[vid]]})
                                            for _, vid, _ in picked]
                    results2 = rt2.call_many(calls2)
                    for (title, _, vod), res in zip(picked, results2[1:]):
                        if res.get("err"):
                            diags.append({"title": title, "status": "detail_error",
                                          "reason": str(res.get("err"))[:80],
                                          "vod_name": str(vod.get("vod_name") or "")[:80],
                                          "vod_id": str(vod.get("vod_id") or "")[:80],
                                          "match_score": int(vod.get("_match_score") or 0),
                                          "match_type": str(vod.get("_match_type") or ""),
                                          "match_year": int(vod.get("_match_year") or 0)})
                            continue
                        lines = extract_play_lines(res.get("raw") or "", limit=0)
                        if lines:
                            group = {"title": title, "lines": lines, "via": "js",
                                     "match": dict(vod)}
                            groups.append(group)
                            diags.append({
                                "title": title, "status": "lines", "lines": len(lines),
                                "vod_name": str(vod.get("vod_name") or "")[:80],
                                "vod_id": str(vod.get("vod_id") or "")[:80],
                                "match_score": int(vod.get("_match_score") or 0),
                                "match_type": str(vod.get("_match_type") or ""),
                                "match_year": int(vod.get("_match_year") or 0),
                            })
                            if on_group is not None and on_group(group):
                                break
                        else:
                            diags.append({"title": title, "status": "no_lines",
                                          "vod_name": str(vod.get("vod_name") or "")[:80],
                                          "vod_id": str(vod.get("vod_id") or "")[:80]})
            except Exception as exc:  # noqa: BLE001
                return groups, diags + [{"title": t, "status": "runtime_error",
                                          "reason": f"{type(exc).__name__}: {str(exc)[:80]}"}
                                         for t in titles]
            finally:
                for runtime in (rt2, rt):
                    if runtime is not None:
                        try:
                            runtime.destroy()
                        except Exception:  # noqa: BLE001
                            pass
            return groups, diags

        return groups, [{"title": t, "status": "unsupported", "reason": f"probe_kind={kind}"}
                        for t in titles]

    def _title_groups(self, item: Any, deadline: Optional[float] = None,
                      on_group=None) -> tuple:
        """按配置片名生成候选组；CMS/T4R 逐片名 search，py/js 批量 search。

        on_group 返回 True 时提前停止后续片名，用于“命中即停”。
        """
        if not self.title_probe or not self.title_list:
            return [], []
        titles = self.title_list[: self.title_max] if self.title_max > 0 else self.title_list
        extra = item.additional or {}
        kind = str(extra.get("probe_kind") or "")
        site_type = int(getattr(item, "type", 0) or 0)
        if kind in ("py", "js"):
            return self._dynamic_title_groups(item, titles, deadline=deadline, on_group=on_group)
        if kind == "t4":
            if str(extra.get("t4_kind") or "") != "remote":
                return [], [{"title": t, "status": "unsupported",
                             "reason": f"t4_kind={extra.get('t4_kind')}"} for t in titles]
        elif site_type != 1 and kind != "cms":
            return [], [{"title": t, "status": "unsupported", "reason": "非 CMS/T4R"}
                        for t in titles]
        groups, diags = [], []
        for title in titles:
            if deadline is not None and time.monotonic() >= deadline:
                diags.append({"title": title, "status": "budget_skipped",
                              "reason": "site_timeout"})
                break
            lines, diag = self._cms_search_title(item, title, deadline=deadline)
            diags.append(diag)
            if lines:
                group = {"title": title, "lines": lines, "via": "cms"}
                groups.append(group)
                if on_group is not None and on_group(group):
                    break
        # ---- 片名兜底：配置片名全部 search 落空时，用站点自身真实存在的片名再试 ----
        # 片名来自该站自己的 list 返回（cms_probe 记录 sample_vod_name），
        # 一定能被本站 search 命中，解决"空枪/走马上任"这类片名在小站不存在的问题。
        if not groups and self.last_fallback:
            own = str(extra.get("sample_vod_name") or "").strip()
            if own and own not in titles:
                # 只用剩余预算的一半，避免兜底把整站预算吃光
                sub_deadline = deadline
                if deadline is not None:
                    remain = deadline - time.monotonic()
                    if remain <= 3.0:
                        diags.append({"title": own, "status": "budget_skipped",
                                      "reason": "own_title_no_budget"})
                        return groups, diags
                    sub_deadline = time.monotonic() + min(remain * 0.6, self.title_timeout * 3)
                lines, diag = self._cms_search_title(item, own, deadline=sub_deadline)
                diag["via"] = "own_title"
                diags.append(diag)
                if lines:
                    groups.append({"title": own, "lines": lines, "via": "cms:own_title"})
                else:
                    diags.append({"title": own, "status": "own_title_no_lines",
                                  "reason": "site_own_title_failed"})
        return groups, diags

    def _fallback_candidates(self, extra: dict) -> List[dict]:
        """片名搜索未命中后的最后兜底：只使用站点已缓存的 play_url。

        不恢复“列表首个影片优先”：这里只拿 pipeline 已经验证过的一条
        play_url，且在片名搜索（含其详情线路）全部未确认 4K 后才执行。
        """
        if not self.last_fallback:
            return []
        url = str(extra.get("play_url") or "").strip()
        if not url or not is_http(url):
            return []
        return [{
            "flag": "fallback:play_url",
            "url": url,
            "ep_raw": url,
            "ep_name": "fallback",
            "ep_index": 1,
            "line_index": 1,
            "line_has_4k": False,
            "line_4k_tier": "none",
        }]

    def _select_episodes(self, line: dict, offset: int = 0) -> List[dict]:
        """给一条线路挑选最多 N 个剧集：4K 命名 → 正片首集 → 中间 → 末尾。"""
        episodes = line.get("episodes")
        if not isinstance(episodes, list) or not episodes:
            raw = str(line.get("ep_raw") or line.get("url") or "")
            if not raw:
                return []
            return [{"name": line.get("ep_name") or "01", "raw": raw, "index": 1}]

        def _name(ep: dict) -> str:
            return str(ep.get("name") or "")

        def _bad(name: str) -> bool:
            return bool(re.search(r"(预告|花絮|片花|枪版|抢先|试看|特辑|片段)", name, re.I))

        normal = [e for e in episodes if isinstance(e, dict) and not _bad(_name(e))]
        if not normal:
            normal = [e for e in episodes if isinstance(e, dict)]
        if not normal:
            return []
        # pick_episode 负责 4K 命名优先；再补正片首/中/末，避免只测到一集低码率。
        # offset>0 时把轮转集放到最前：episodes_per_line=1 时仍能逐轮换集，
        # 否则永远只测 pick_episode 选中的同一集。
        picked = []
        if offset:
            picked.append((_name(normal[offset % len(normal)]) or "01",
                           str(normal[offset % len(normal)].get("raw") or ""),
                           int(normal[offset % len(normal)].get("index") or 1)))
        picked.append(pick_episode(line))
        extra_idx = [0, len(normal) // 2, len(normal) - 1]
        if offset:
            extra_idx = [offset % len(normal),
                         (offset + len(normal) // 2) % len(normal),
                         (offset + len(normal) - 1) % len(normal)]
        for idx in extra_idx:
            if not (0 <= idx < len(normal)):
                continue
            ep = normal[idx]
            picked.append((_name(ep) or "01", str(ep.get("raw") or ""), int(ep.get("index") or idx + 1)))
        out, seen = [], set()
        # 强/中标签线路值得多测一集；弱标签/普通线路只取一个样本，
        # 避免一条 40 集线路被选中 2 集、再 x 多条线路把 4K 阶段拖成几小时。
        ep_limit = (self.episodes_per_line
                    if _line_4k_tier(line) in ("strong", "medium") else 1)
        for name, raw, idx in picked:
            if not raw or raw in seen:
                continue
            seen.add(raw)
            out.append({"name": name, "raw": raw, "index": idx})
            if len(out) >= ep_limit:
                break
        return out

    def _candidates_from_lines(self, lines: List[dict],
                               extra: Optional[dict] = None) -> List[dict]:
        """线路池 → 探测候选（保留原始 ep，不在这里丢非 http）。"""
        out: List[dict] = []
        offset = 0
        if extra is not None:
            try:
                offset = int(extra.get("4k_ep_offset") or 0)
            except (TypeError, ValueError):
                offset = 0
        for line in _sort_unique_lines([ln for ln in lines if isinstance(ln, dict)]):
            episodes = self._select_episodes(line, offset=offset)
            if extra is not None:
                offset += 1
            if not episodes:
                continue
            for ep in episodes:
                raw = str(ep.get("raw") or "")
                if not raw:
                    continue
                decoded = decode_play_ref(raw)
                out.append({
                    "flag": str(line.get("flag") or "线路"),
                    "url": decoded if decoded else (raw if is_http(raw) else ""),
                    "ep_raw": raw,
                    "ep_name": ep.get("name") or "01",
                    "ep_index": ep.get("index") or 1,
                    "line_index": line.get("line_index") or len(out) + 1,
                    "line_has_4k": _line_has_4k(line),
                    "line_4k_tier": _line_4k_tier(line),
                })
        if extra is not None:
            extra["4k_ep_offset"] = offset
        return out

    def _raw_play_page(self, play_raw: str) -> str:
        """从 playerContent 返回里取原始 url/playUrl 页面（用于 parse/jx 嗅探）。"""
        try:
            from script.vendor.spider_doctor.core.checker import parse_result
            doc = parse_result(play_raw)
            for key in ("url", "playUrl"):
                value = doc.get(key)
                if isinstance(value, str) and is_http(value):
                    return value.strip()
            if isinstance(value, dict):
                for inner in ("url", "playUrl", "v"):
                    got = value.get(inner)
                    if isinstance(got, str) and is_http(got):
                        return got.strip()
        except Exception:  # noqa: BLE001
            return ""
        return ""

    def _runtime_context(self, item: Any) -> tuple:
        extra = getattr(item, "additional", None) or {}
        kind = str(extra.get("probe_kind") or "")
        if kind not in ("py", "js"):
            return "", "", "", ""
        api = str(getattr(item, "api", "") or "")
        local = str(extra.get("py_path") if kind == "py" else extra.get("js_path") or "")
        # Docker/旧缓存可能把 /mnt/e/... 写进缓存；在 Windows 本机运行时映射回盘符，
        # 避免 4K fresh resolve 误去下载远端脚本。
        if local.startswith("/mnt/") and os.name == "nt":
            parts = local.split("/")
            if len(parts) >= 4 and len(parts[2]) == 1:
                local = parts[2].upper() + ":\\" + "\\".join(parts[3:])
        source = local if local and os.path.isfile(local) else api
        ext_value = getattr(item, "ext", "") or ""
        if isinstance(ext_value, dict):
            ext = json.dumps(ext_value, ensure_ascii=False)
        else:
            ext = str(ext_value)
        return kind, source, ext, str(getattr(item, "key", "") or "")

    def _resolve_py_candidates(self, item: Any, cands: List[dict],
                               deadline: Optional[float] = None) -> None:
        kind, source, ext, key = self._runtime_context(item)
        if kind != "py" or not source:
            return
        from script.vendor.spider_doctor.runtimes.py_runtime import PyRuntime
        from script.vendor.spider_doctor.core.checker import extract_media_url, local_proxy_request_headers, play_response_headers

        rt = None
        try:
            base_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "../../vendor"))
            call_timeout = self._call_timeout_for(deadline, floor=4.0)
            rt = PyRuntime(source, key, ext, timeout=call_timeout, base_root=base_root)
            rt.init(ext)
            for cand in cands:
                if deadline is not None and time.monotonic() >= deadline:
                    if not cand.get("url") and not cand.get("resolved_by"):
                        cand["resolve_error"] = "site_timeout"
                    continue
                raw = str(cand.get("ep_raw") or "")
                # 只有已经是明确媒体直链才跳过；http 播放页/parse 页/相对 ID 都必须先走
                # playerContent，返回 parse/jx 页面后再由 _probe_lines 解析或嗅探。
                if not raw or _is_media_url(raw):
                    continue
                try:
                    play_raw, _, err = rt.player_content(str(cand.get("flag") or ""), raw, [])
                except Exception as exc:  # noqa: BLE001
                    cand["resolve_error"] = f"{type(exc).__name__}: {str(exc)[:60]}"
                    continue
                if err:
                    cand["resolve_error"] = str(err)[:80]
                    continue
                url = extract_media_url(play_raw)
                page = self._raw_play_page(play_raw)
                hint = local_proxy_request_headers(page)
                if hint:
                    cand["proxy_headers"] = hint
                phead = play_response_headers(play_raw)
                if phead:
                    cand["play_headers"] = phead
                if url:
                    cand["url"] = url
                    cand["resolved_by"] = "py"
                elif page:
                    cand["url"] = page
                    cand["page_url"] = page
                    cand["resolved_by"] = "py:page"
                else:
                    cand["resolve_error"] = "playerContent 无 url/页面"
        except Exception as exc:  # noqa: BLE001
            for cand in cands:
                if not is_http(cand.get("url")) and not cand.get("resolved_by"):
                    cand["resolve_error"] = f"runtime:{type(exc).__name__}: {str(exc)[:50]}"
        finally:
            if rt is not None:
                try:
                    rt.destroy()
                except Exception:  # noqa: BLE001
                    pass

    def _call_timeout_for(self, deadline: Optional[float], floor: float = 4.0) -> float:
        """单次源码调用的硬超时：绝不超过站点剩余预算。"""
        if deadline is None:
            return max(floor, self.timeout)
        return max(floor, min(max(floor, self.timeout), deadline - time.monotonic()))

    def _resolve_js_candidates(self, item: Any, cands: List[dict],
                               deadline: Optional[float] = None) -> None:
        kind, source, ext, key = self._runtime_context(item)
        if kind != "js" or not source:
            return
        from script.vendor.spider_doctor.runtimes.js_runtime import JsRuntime
        from script.vendor.spider_doctor.core.checker import extract_media_url, local_proxy_request_headers, play_response_headers

        todo = [c for c in cands if str(c.get("ep_raw") or "")
                and not _is_media_url(str(c.get("ep_raw") or ""))]
        if not todo:
            return
        rt = None
        try:
            call_timeout = max(5.0, self._call_timeout_for(deadline, floor=5.0))
            rt = JsRuntime(source, key, ext, timeout=call_timeout)
            calls = [("init", {"api": source, "siteKey": key, "ext": ext})]
            calls.extend(("call", {"fn": "play", "args": [c.get("flag"), c.get("ep_raw"), []]})
                         for c in todo)
            results = rt.call_many(calls)
            for cand, res in zip(todo, results[1:]):
                if res.get("err"):
                    cand["resolve_error"] = str(res.get("err"))[:80]
                    continue
                raw_play = res.get("raw") or ""
                url = extract_media_url(raw_play)
                page = self._raw_play_page(raw_play)
                hint = local_proxy_request_headers(page)
                if hint:
                    cand["proxy_headers"] = hint
                phead = play_response_headers(play_raw)
                if phead:
                    cand["play_headers"] = phead
                if url:
                    cand["url"] = url
                    cand["resolved_by"] = "js"
                elif page:
                    cand["url"] = page
                    cand["page_url"] = page
                    cand["resolved_by"] = "js:page"
                else:
                    cand["resolve_error"] = "playerContent 无 url/页面"
        except Exception as exc:  # noqa: BLE001
            for cand in todo:
                cand["resolve_error"] = f"runtime:{type(exc).__name__}: {str(exc)[:50]}"
        finally:
            if rt is not None:
                try:
                    rt.destroy()
                except Exception:  # noqa: BLE001
                    pass

    def _resolve_candidates(self, item: Any, cands: List[dict],
                            deadline: Optional[float] = None) -> None:
        """在 ffprobe 前做一次 fresh resolve。

        重点：不要复用 pipeline 阶段验证过的 `play_url/speed_url`；pan1.php 这类
        token 很可能一次性/短时有效，校验请求消费后，后续 ffprobe 只会拿到 JSON 202。
        """
        if not cands:
            return
        if deadline is not None and time.monotonic() >= deadline:
            for cand in cands:
                if not cand.get("url") and not cand.get("resolved_by"):
                    cand["resolve_error"] = "site_timeout"
            return
        kind = str((getattr(item, "additional", None) or {}).get("probe_kind") or "")
        for cand in cands:
            if not cand.get("url"):
                decoded = decode_play_ref(cand.get("ep_raw") or "")
                if decoded:
                    cand["url"] = decoded
                    cand["resolved_by"] = "decode"
            if str(cand.get("ep_raw") or "") and not is_http(cand.get("ep_raw")):
                # 原始引用不是 http：py/js 必须重新 playerContent；CMS/T4 只保留解码结果
                if kind in ("py", "js"):
                    continue
                if not cand.get("url"):
                    cand["resolve_error"] = "unsupported_encoding"
        if kind == "py":
            self._resolve_py_candidates(item, cands, deadline=deadline)
        elif kind == "js":
            self._resolve_js_candidates(item, cands, deadline=deadline)

    def _probe_lines(self, cands: List[dict], extra: dict, limit: int,
                     source: str = "", api: str = "",
                     deadline: Optional[float] = None) -> dict:
        """嗅探 + ffprobe 一组候选线路；命中 width>=min_width 即停止。

        返回结构化结果，便于把 tested/resolve_failed/budget_skipped 分开统计。
        """
        result = {
            "hit": [], "best_h": 0, "best_w": 0, "opened": 0,
            "reasons": [], "tested": 0, "resolved": 0,
            "resolve_failed": 0, "budget_skipped": 0,
        }
        sniffed: List[dict] = []
        # 先按 host/path 去掉同一 CDN 的镜像候选，再按 limit 收口；否则
        # 大量 token 不同的重复线路会先占满 title_max_lines。
        selected: List[dict] = []
        seen_raw = set()
        for ln in (cands[:limit] if limit else cands):
            raw_key = str(ln.get("url") or ln.get("ep_raw") or "")
            key = _media_dedup_key(raw_key) if raw_key else ""
            if key and key in seen_raw:
                continue
            if key:
                seen_raw.add(key)
            selected.append(ln)
        for ln in selected:
            if deadline is not None and time.monotonic() >= deadline:
                result["budget_skipped"] += 1
                break
            url = str(ln.get("url") or "")
            flag = ln.get("flag") or "sample"
            if not url or not is_http(url):
                result["resolve_failed"] += 1
                result["reasons"].append("无 http 地址/编码未解")
                continue
            resolved_by = ""
            runtime_resolved = str(ln.get("resolved_by") or "")
            if not _is_media_url(url):
                page_like = _is_play_page(url)
                if page_like and self.parser_resolver is not None and getattr(self.parser_resolver, "available", False):
                    got = self.parser_resolver.resolve_any(url, timeout=min(self.timeout, 8))
                    if got.get("ok") and got.get("url"):
                        url = got["url"]
                        resolved_by = f"parser:{got.get('parser', '')}"
                    else:
                        extra.setdefault("parser_status", got.get("reason", ""))
                # parse/jx 页面同样要走嗅探；不能因为 detail/play 返回了 parse 标记就跳过。
                if not resolved_by and self.sniff:
                    got = get_hub().sniff(
                        url, min(self.timeout, 8),
                        browser_sniffer=self.browser_sniffer,
                        browser_timeout=self.browser_timeout,
                    )
                    if got:
                        url = got
                        resolved_by = "sniff"
                if not resolved_by and page_like:
                    result["resolve_failed"] += 1
                    result["reasons"].append("播放页/解析页未得到直链")
                    continue
            if not resolved_by and runtime_resolved:
                resolved_by = runtime_resolved
            if resolved_by:
                result["resolved"] += 1
                extra.setdefault("4k_resolved_by", resolved_by)
            sniffed.append({"flag": flag, "url": url, "ep_name": ln.get("ep_name"),
                            "proxy_headers": ln.get("proxy_headers") or {},
                            "play_headers": ln.get("play_headers") or {}})

        api_url = str(api or "")
        try:
            parsed = urlparse(api_url)
            base_headers = {"Referer": f"{parsed.scheme}://{parsed.netloc}/"} if parsed.netloc else {}
        except Exception:  # noqa: BLE001
            base_headers = {}

        unique_sniffed: List[dict] = []
        seen_media = set()
        for ln in sniffed:
            key = _media_dedup_key(ln.get("url") or "")
            if key and key in seen_media:
                continue
            if key:
                seen_media.add(key)
            unique_sniffed.append(ln)

        for ln in unique_sniffed:
            if deadline is not None and time.monotonic() >= deadline:
                result["budget_skipped"] += 1
                break
            result["tested"] += 1
            url = normalize_url(ln.get("url") or "")
            if not url or not is_safe_http_url(url, resolve_dns=True):
                if url:
                    result["reasons"].append("私网/非法地址")
                continue
            line_headers = dict(base_headers)
            line_headers.update(ln.get("proxy_headers") or {})
            line_headers.update(ln.get("play_headers") or {})
            test_url = _best_hls_variant(url, line_headers, min(self.timeout, 8))
            try:
                meta = get_hub().media_meta(test_url, timeout=self.timeout,
                                            headers=line_headers)
            except Exception as e:  # noqa: BLE001
                result["reasons"].append(f"open异常:{type(e).__name__}")
                continue
            if not meta.get("ok"):
                result["reasons"].append(str(meta.get("err") or "打不开")[:40])
                continue
            result["opened"] += 1
            h, w = int(meta.get("height") or 0), int(meta.get("width") or 0)
            result["best_h"], result["best_w"] = max(result["best_h"], h), max(result["best_w"], w)
            if w >= self.min_width:
                result["hit"].append(str(ln.get("flag") or "线路"))
                extra["4k_best_url"] = test_url
                if source:
                    extra["4k_source"] = source
                break
        return result

    def _probe_one(self, item: Any):
        extra = item.additional or {}
        # 复用缓存/上一轮结果时先清掉旧片名命中标记，避免本轮无命中仍残留 title:*。
        extra.pop("4k_title_hit", None)
        # 进入真实探测即清除“顺延”标记，避免旧标记让 absorb 把已测结果当没测。
        extra.pop("k4_deferred", None)
        extra["4k_source"] = ""
        extra["4k_confidence"] = "unknown"
        extra["4k_failure_stage"] = ""
        site_t0 = time.perf_counter()
        # 阶段级兜底超时已经把这站标记为放弃：排队中的任务不要再抢跑，
        # 正在跑的任务结束时也不要用旧结果覆盖 watchdog 写入的状态。
        if extra.get("_4k_abandoned"):
            extra["4k_verdict"] = "unconfirmed"
            return item, str(extra.get("4k_status") or "insufficient_sample")
        # 阶段预算已到点：排队站点直接标跳过，不判死
        if self.stage_deadline is not None and time.monotonic() >= self.stage_deadline:
            extra["4k_status"] = "budget_skipped"
            extra["4k_verdict"] = "skipped"
            extra["is_4k"] = False
            extra["4k_reason"] = "stage_budget"
            extra["budget_skipped"] = True
            extra["k4_deferred"] = True
            return item, "budget_skipped"
        extra["4k_lines"] = []
        extra["is_4k"] = False
        api_url = str(getattr(item, "api", "") or "")
        # 标记一：线路名/剧集名里的 4K 字样（不扫 URL，避免 token 随机串误报）
        raw_lines = _as_lines(extra.get("play_candidates_all")) or _as_lines(extra.get("play_lines"))
        label_lines = [str(ln.get("flag") or "") for ln in raw_lines
                       if isinstance(ln, dict) and _line_has_4k(ln)]
        label_tiers = {
            str(ln.get("flag") or ""): _line_4k_tier(ln)
            for ln in raw_lines
            if isinstance(ln, dict) and _line_has_4k(ln)
        }
        extra["has_4k_label"] = bool(label_lines)
        extra["4k_label_lines"] = label_lines
        extra["4k_label_tiers"] = label_tiers
        extra["4k_strong_label_lines"] = [
            flag for flag, tier in label_tiers.items() if tier == "strong"
        ]
        extra["4k_strong_label"] = bool(extra["4k_strong_label_lines"])
        extra["4k_fallback_used"] = False
        extra["4k_fallback_hit"] = False

        deadline = (time.monotonic() + self.site_timeout) if self.site_timeout else None
        if self.stage_deadline is not None:
            deadline = self.stage_deadline if deadline is None else min(deadline, self.stage_deadline)
        agg = {
            "hit": [], "best_h": 0, "best_w": 0, "opened": 0,
            "reasons": [], "tested": 0, "resolved": 0,
            "resolve_failed": 0, "budget_skipped": 0,
        }
        all_candidates: List[dict] = []
        title_diags: List[dict] = []
        title_groups: List[dict] = []
        title_hit = ""

        # 4K 只按片名搜索：不再使用 play_candidates_all / play_lines / CMS 列表
        # 的首个影片做候选；站点详情里的 4K 标签只用于导出标记，不进入实测。
        def _probe_title_group(group: dict) -> bool:
            nonlocal agg, title_hit
            group["_probed"] = True
            group_lines = group.get("lines") or []
            group_lines, _ = self._filter_excluded_lines(item, group_lines)
            if not group_lines:
                return False
            # 线路轮转：优先选本站还没测过的线路；全测过才回到强标签优先顺序。
            group_lines, skipped_lines = self._pending_lines(item, group_lines)
            if skipped_lines:
                extra["4k_lines_deferred"] = int(extra.get("4k_lines_deferred") or 0) + skipped_lines
            if not group_lines:
                return False
            # 只有强 4K 标签才允许绕过“普通线路 max_lines”上限；
            # 蓝光/超清/云盘等中弱标签仍受 title_max_lines 限制。
            group_strong = any(isinstance(ln, dict) and _line_4k_tier(ln) == "strong"
                               for ln in group_lines)
            if group_strong:
                title_limit = self.title_max_lines
            elif self.title_max_lines:
                title_limit = min(self.title_max_lines,
                                  self.max_lines or self.title_max_lines)
            else:
                title_limit = self.max_lines
            lines = _sort_unique_lines(group_lines, title_limit or 0)
            if not lines:
                return False
            g_cands = self._candidates_from_lines(lines, extra=extra)
            if not g_cands:
                return False
            all_candidates.extend(g_cands)
            self._resolve_candidates(item, g_cands, deadline=deadline)
            g_res = self._probe_lines(
                g_cands, extra, title_limit or 0,
                source=f"title:{group.get('title', '')}", api=api_url,
                deadline=deadline)
            self._mark_lines_probed(item, lines)
            agg = self._merge_probe_result(agg, g_res)
            if g_res["hit"]:
                agg["hit"] = g_res["hit"]
                title_hit = str(group.get("title") or "")
                extra["4k_title_hit"] = title_hit
                extra["4k_source"] = f"title:{title_hit}"
                extra["4k_status"] = "ok"
                return True
            return False

        if self.title_list and (deadline is None or time.monotonic() < deadline):
            title_groups, title_diags = self._title_groups(
                item, deadline=deadline, on_group=_probe_title_group)
            extra["4k_title_tried"] = title_diags
            extra["4k_title_count"] = len(title_groups)
            # 兜底：如果某个路径没有触发 on_group，仍按顺序处理未探测组。
            for group in title_groups:
                if deadline is not None and time.monotonic() >= deadline:
                    break
                if not group.get("_probed"):
                    if _probe_title_group(group):
                        break
        else:
            extra["4k_title_tried"] = title_diags
            extra["4k_title_count"] = 0

        # 最后兜底：片名搜索（含详情线路）没有确认 4K 时，只用一条已缓存的
        # play_url 再测一次；不恢复列表首个影片优先，也不使用 play_candidates_all。
        if not agg["hit"] and self.last_fallback and self.title_probe:
            fallback_cands = self._fallback_candidates(extra)
            if fallback_cands:
                extra["4k_fallback_used"] = True
                all_candidates.extend(fallback_cands)
                fallback_res = self._probe_lines(
                    fallback_cands, extra, 1,
                    source="fallback:play_url", api=api_url, deadline=deadline)
                agg = self._merge_probe_result(agg, fallback_res)
                if fallback_res["hit"]:
                    extra["4k_fallback_hit"] = True
                    extra["4k_source"] = "fallback:play_url"

        extra["4k_lines_total"] = len(raw_lines)
        extra["4k_labeled_lines"] = len(label_lines)
        extra["4k_strong_labeled_lines"] = len(extra["4k_strong_label_lines"])
        extra["4k_candidates_total"] = len(all_candidates)
        extra["4k_candidates_tested"] = agg["tested"]
        extra["4k_candidates_resolved"] = agg["resolved"]
        extra["4k_resolve_failed"] = agg["resolve_failed"]
        extra["4k_budget_skipped"] = agg["budget_skipped"]
        extra["4k_opened"] = agg["opened"]
        extra["4k_opened_ratio"] = (
            round(agg["opened"] / agg["tested"], 3) if agg["tested"] else 0.0
        )
        extra["4k_coverage"] = (
            round(agg["tested"] / len(all_candidates), 3) if all_candidates else 0.0
        )
        extra["4k_candidate_quality"] = {
            "strong": sum(1 for c in all_candidates if c.get("line_4k_tier") == "strong"),
            "medium": sum(1 for c in all_candidates if c.get("line_4k_tier") == "medium"),
            "weak": sum(1 for c in all_candidates if c.get("line_4k_tier") == "weak"),
            "none": sum(1 for c in all_candidates if c.get("line_4k_tier") == "none"),
        }
        extra["4k_sample_quality"] = (
            "sufficient" if agg["opened"] >= self.min_opened
            else ("low" if agg["opened"] > 0 else "none")
        )
        extra["max_height"] = agg["best_h"]
        extra["max_width"] = agg["best_w"]
        extra["is_4k"] = bool(agg["hit"])
        extra["4k_lines"] = agg["hit"]
        extra["4k_elapsed"] = round(time.perf_counter() - site_t0, 2)

        if extra.get("_4k_abandoned"):
            extra["4k_verdict"] = "unconfirmed"
            return item, str(extra.get("4k_status") or "insufficient_sample")

        # 线路全被关键词排除：这是主动跳过，不要记成 no_media，否则失败率会被带偏。
        if not all_candidates and extra.get("4k_line_filter_all") and not agg["hit"]:
            extra["4k_status"] = "skipped"
            extra["4k_reason"] = "all_lines_excluded_by_keyword"
            extra["4k_confidence"] = "unknown"
            extra["4k_failure_stage"] = "line_filter"
            extra["4k_verdict"] = "skipped"
            extra["is_4k"] = False
            return item, "skipped"

        if agg["hit"]:
            extra["4k_status"] = "ok"
            extra["4k_reason"] = "ok"
            extra["4k_confidence"] = "confirmed"
            extra["4k_failure_stage"] = ""
        elif not raw_lines and not title_groups and not all_candidates:
            extra["4k_status"] = "no_media"
            extra["4k_reason"] = (
                f"no_media:kind={extra.get('probe_kind')},type={getattr(item, 'type', 0)},"
                f"lines=0,api={str(getattr(item, 'api', ''))[:60]}"
            )
            extra["4k_confidence"] = "absent"
            extra["4k_failure_stage"] = "no_media"
        elif agg["budget_skipped"] and not agg["tested"]:
            extra["4k_status"] = "insufficient_sample"
            extra["4k_reason"] = f"budget_skipped:{agg['budget_skipped']}"
            extra["4k_confidence"] = "possible"
            extra["4k_failure_stage"] = "budget"
        elif agg["resolve_failed"] and not agg["opened"]:
            all_bad = agg["resolve_failed"] >= max(1, len(all_candidates))
            extra["4k_status"] = "unsupported_encoding" if all_bad else "resolver_error"
            extra["4k_reason"] = "resolve_fail:" + ("; ".join(agg["reasons"][:2]) or "编码/令牌解析失败")
            extra["4k_confidence"] = "unknown"
            extra["4k_failure_stage"] = "resolve"
        elif not agg["opened"]:
            # 有候选但一条都没打开，通常是 token/403/播放页失效，不能据此断言没有 4K。
            extra["4k_status"] = "insufficient_sample"
            extra["4k_reason"] = "open_fail:" + ("; ".join(agg["reasons"][:2]) or "无可用候选")
            extra["4k_confidence"] = "unknown"
            extra["4k_failure_stage"] = "open"
        elif agg["opened"] < self.min_opened:
            # 只打开 1 条不能证明“没有 4K”；尤其 24 个候选只开 1 个时，
            # 这属于采样不足，不是 label_only。
            extra["4k_status"] = "insufficient_sample"
            extra["4k_reason"] = (
                f"low_sample:opened={agg['opened']},tested={agg['tested']},"
                f"min_opened={self.min_opened},max_width={agg['best_w']}"
            )
            extra["4k_confidence"] = "possible"
            extra["4k_failure_stage"] = "sample"
        elif label_lines:
            extra["4k_status"] = "label_only"   # 线路标了 4K，且已有足够样本但宽度不够
            extra["4k_reason"] = (
                f"label_only:max_width={agg['best_w']},opened={agg['opened']},"
                f"tested={agg['tested']}"
            )
            extra["4k_confidence"] = "probable"
            extra["4k_failure_stage"] = "ffprobe"
        else:
            extra["4k_status"] = "none"
            extra["4k_reason"] = (
                f"width_below:max_width={agg['best_w']},opened={agg['opened']},"
                f"tested={agg['tested']}"
            )
            extra["4k_confidence"] = "absent"
            extra["4k_failure_stage"] = "ffprobe"
        status = str(extra.get("4k_status") or "")
        if status == "ok":
            extra["4k_verdict"] = "confirmed"
        elif status in ("none", "label_only"):
            extra["4k_verdict"] = "absent"
        elif status == "skipped":
            extra["4k_verdict"] = "skipped"
        else:
            # no_media / insufficient_sample / resolver_error / unsupported_encoding /
            # ffprobe_missing 都只说明“这次没测到”，不能算“没有 4K”。
            extra["4k_verdict"] = "unconfirmed"
        return item, extra["4k_status"]

    @staticmethod
    def _merge_probe_result(agg: dict, res: dict) -> dict:
        agg["hit"] = agg["hit"] or res.get("hit", [])
        agg["best_h"] = max(agg["best_h"], int(res.get("best_h") or 0))
        agg["best_w"] = max(agg["best_w"], int(res.get("best_w") or 0))
        agg["opened"] += int(res.get("opened") or 0)
        agg["tested"] += int(res.get("tested") or 0)
        agg["resolved"] += int(res.get("resolved") or 0)
        agg["resolve_failed"] += int(res.get("resolve_failed") or 0)
        agg["budget_skipped"] += int(res.get("budget_skipped") or 0)
        agg["reasons"].extend(list(res.get("reasons") or [])[:3])
        return agg

    def run(self, item_list: List[Any]) -> List[Any]:
        items = list(item_list or [])
        if not self.enable:
            log_info("FourKProbe 未启用（enable_4k=false），跳过 4K 线路探测")
            return items
        # CMS 采集站整站不参与 4K 探测：历史已确认 4K 的结果保留用于导出，
        # 但不再重新探测；没有历史结果的 CMS 直接标记 skipped。
        cms_skipped = 0
        cms_skip_ids = set()
        if self.exclude_cms:
            for it in items:
                if not _is_cms_site(it):
                    continue
                extra = getattr(it, "additional", None) or {}
                cms_skip_ids.add(id(it))
                extra["4k_cms_excluded"] = True
                if extra.get("4k_status") == "ok" or extra.get("is_4k") is True:
                    extra["4k_cms_reason"] = "cms_excluded:cached_ok"
                    continue
                extra["4k_status"] = "skipped"
                extra["4k_verdict"] = "skipped"
                extra["is_4k"] = False
                extra["4k_reason"] = "cms_excluded: CMS 站点不参与 4K 探测"
                cms_skipped += 1
            if cms_skip_ids:
                log_info(f"FourKProbe 跳过 CMS 站点 {len(cms_skip_ids)} 个"
                         f"（整站不参与 4K 探测，其中无历史4K={cms_skipped}）")
        targets = [it for it in items
                   if id(it) not in cms_skip_ids
                   and getattr(it, "additional", None) is not None
                   and (_probe_level(it) >= LEVEL_4K or _has_4k_material(it))
                   and _has_runtime_material(it)]
        # 网盘/P2P 拿不到 http 媒体流，无法 ffprobe；token/parse 允许走片名搜索解析。
        non_direct = [it for it in targets if _is_hard_non_direct(it)]
        if non_direct:
            skip_keys = {id(it) for it in non_direct}
            targets = [it for it in targets if id(it) not in skip_keys]
            for it in non_direct:
                it.additional["4k_status"] = "skipped"
                it.additional["4k_verdict"] = "skipped"
                it.additional["is_4k"] = False
                it.additional["4k_reason"] = "网盘/P2P 播放源，无法做实流 4K 探测"
            log_info(f"FourKProbe 跳过网盘/P2P 播放源 {len(non_direct)} 个")
        # jar 静态站（JarProbe 只校验 zip/dex/类名，probe_level=700 是"结构合格"，
        # 从来没有真实播放地址）不应参与 4K 探测：它们必然 no_media，会把失败率算歪
        jar_static = [it for it in items
                      if (getattr(it, "additional", None) or {}).get("probe_kind") == "jar"
                      and _probe_level(it) >= LEVEL_4K]
        if jar_static:
            for it in jar_static:
                it.additional["4k_status"] = "skipped"
                it.additional["4k_verdict"] = "skipped"
                it.additional["is_4k"] = False
                it.additional["4k_reason"] = "jar 静态校验站无播放素材，不做 4K 探测"
            log_info(f"FourKProbe 跳过 jar 静态站 {len(jar_static)} 个（仅结构校验，无播放地址）")

        # 4K 命中率低：优先强 4K 标签站，再中/弱标签，最后按探测等级排序；可选上限，
        # 避免每轮对 200 个高分站全部跑 ffprobe。
        for it in targets:
            flags = _line_flags(it)
            tiers = _line_tiers(it)
            it.additional["has_4k_label"] = bool(flags)
            it.additional["4k_label_lines"] = flags
            it.additional["4k_label_tiers"] = tiers
            it.additional["4k_strong_label"] = any(
                tier == "strong" for tier in tiers.values()
            )
            it.additional.pop("_4k_abandoned", None)
        targets.sort(key=lambda it: (
            0 if (getattr(it, "additional", None) or {}).get("4k_strong_label") else
            (1 if (getattr(it, "additional", None) or {}).get("has_4k_label") else 2),
            -_probe_level(it),
        ))

        def _label_rank(it: Any) -> int:
            add = getattr(it, "additional", None) or {}
            return 0 if add.get("4k_strong_label") else (1 if add.get("has_4k_label") else 2)

        if self.fair_rotation and targets:
            # 轮转优先：从未测过 → 最久没测过 → 强 4K 标签 → probe_level。
            # 只用固定排序 + sample_limit 时，尾部站点永远排不到前 30，这是原实现的覆盖盲区。
            now = time.time()

            def _rank(it: Any) -> tuple:
                ts = float(self.cursor.get(self._cursor_key(it)) or 0.0)
                never = 0 if ts <= 0 else 1
                age = -(now - ts) if ts > 0 else 0.0  # 越久没测越靠前
                return (never, age, _label_rank(it), -_probe_level(it))

            targets.sort(key=_rank)
        skipped_limit = 0
        if self.sample_limit and len(targets) > self.sample_limit:
            skipped_limit = len(targets) - self.sample_limit
            for it in targets[self.sample_limit:]:
                it.additional["4k_status"] = "skipped"
                it.additional["4k_verdict"] = "skipped"
                it.additional["is_4k"] = False
                it.additional["4k_reason"] = f"sample_limit={self.sample_limit}"
                # 因名额被截断不是“测过”，下一轮必须重新进入队列，否则要等 168h TTL 才回来。
                it.additional["k4_deferred"] = True
            targets = targets[:self.sample_limit]
            log_info(f"FourKProbe 达到 4k_sample_limit={self.sample_limit}，"
                     f"剩余 {skipped_limit} 个站点标记 skipped（优先保留带 4K 标签站点）")
        if not targets:
            log_info("FourKProbe 无 probe_level>=700 或带 4K 标签线路的站点，跳过")
            return items
        if not ffprobe_helper.ffprobe_available():
            for item in targets:
                item.additional["4k_status"] = "ffprobe_missing"
                item.additional["4k_verdict"] = "unconfirmed"
                item.additional["is_4k"] = False
                flags = _line_flags(item)
                item.additional["has_4k_label"] = bool(flags)
                item.additional["4k_label_lines"] = flags
            log_warn("⚠ffprobe 不可用，4K 线路探测跳过（可用 FFPROBE_BIN 指定路径）")
            return items

        workers = min(self.thread_pool, len(targets))
        log_info(f"FourKProbe 开始（片名搜索）：目标站={len(targets)} 并发={workers}")
        t0 = time.perf_counter()
        stats: dict = {}
        executor: Optional[ThreadPoolExecutor] = None
        phase_timed_out = False
        pending: set = set()
        futures: dict = {}
        try:
            executor = ThreadPoolExecutor(max_workers=workers)
            futures = {executor.submit(self._probe_one, it): it for it in targets}
            pending = set(futures)
            done = 0
            try:
                for fut in as_completed(futures, timeout=self.phase_timeout or None):
                    pending.discard(fut)
                    item = futures[fut]
                    try:
                        _, status = fut.result()
                    except Exception as e:  # noqa: BLE001
                        status = "error"
                        item.additional["4k_status"] = "error"
                        item.additional["4k_msg"] = str(e)[:120]
                    stats[status] = stats.get(status, 0) + 1
                    done += 1
                    if done % 20 == 0 or done == len(targets):
                        log_info(f"[FourKProbe] 进度 {done}/{len(targets)} 状态={dict(stats)}")
            except FuturesTimeout:
                phase_timed_out = True
                # 不能只 log 后继续等：as_completed 没返回的 future 可能永远不结束。
                # 标记放弃、取消排队任务，并让 finally 用 wait=False 收口。
                for fut, item in futures.items():
                    if fut.done() or fut.cancelled():
                        continue
                    extra = item.additional or {}
                    extra["_4k_abandoned"] = True
                    extra["4k_status"] = "insufficient_sample"
                    extra["4k_reason"] = (
                        f"phase_timeout:{self.phase_timeout:.0f}s "
                        f"(site_timeout={self.site_timeout:.0f}s)"
                    )
                    extra["4k_verdict"] = "unconfirmed"
                    extra["is_4k"] = False
                    fut.cancel()
                log_warn(
                    f"⚠[FourKProbe] 阶段总预算 {self.phase_timeout:.0f}s 已到，"
                    f"未完成 {len(pending)} 站标记 insufficient_sample，停止等待")
        except KeyboardInterrupt:
            log_warn("⚠收到 Ctrl-C，FourKProbe 停止派发新任务，等待 ffprobe 子进程回收……")
            raise
        finally:
            if executor is not None:
                # 正常完成时 wait=True 回收全部线程；阶段超时后绝不能再 wait=True，
                # 否则一个卡死的第三方调用会把主线程重新拖回无限等待。
                executor.shutdown(wait=not phase_timed_out, cancel_futures=True)
        log_info(f"FourKProbe 完成：探测={len(targets)} 确认4K={stats.get('ok', 0)} "
                 f"状态分布={dict(stats)} 耗时={time.perf_counter() - t0:.1f}s"
                 + ("（阶段超时收口）" if phase_timed_out else ""))
        if self.fair_rotation:
            now_ts = time.time()
            advanced = deferred = 0
            for it in targets:
                add = getattr(it, "additional", None) or {}
                # 被名额/预算顺延的站点不推进游标，下一轮仍在最前面。
                if add.get("k4_deferred") or add.get("budget_skipped"):
                    deferred += 1
                    continue
                key = self._cursor_key(it)
                if key:
                    self.cursor[key] = now_ts
                    advanced += 1
            self._save_cursor()
            log_info(f"FourKProbe 轮转游标：推进 {advanced} 站、顺延 {deferred} 站，"
                     f"累计 {len(self.cursor)} 站")

        filtered_sites = sum(1 for it in items
                             if (getattr(it, "additional", None) or {}).get("4k_line_filtered"))
        filtered_lines = sum(int((getattr(it, "additional", None) or {}).get("4k_line_filtered") or 0)
                             for it in items)
        if filtered_sites:
            log_info(f"FourKProbe 线路关键词过滤：{filtered_sites} 个 py/js 站，"
                     f"排除 {filtered_lines} 条线路（4K标签/历史4K线路已保留）")
        nm = stats.get("no_media", 0)
        if nm:
            kinds: dict = {}
            samples = []
            for it in targets:
                add = it.additional or {}
                if add.get("4k_status") != "no_media":
                    continue
                k = f"{add.get('probe_kind')}/type{getattr(it, 'type', 0)}"
                kinds[k] = kinds.get(k, 0) + 1
                if len(samples) < 5:
                    samples.append(str(add.get("4k_reason") or ""))
            log_warn(f"FourKProbe no_media={nm} 分布={dict(kinds)}")
            for s in samples:
                log_warn(f"  · {s}")
        return items


