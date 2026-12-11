"""
CMS 探测模块（第二层：深测活，只打标不剔除测速）：
- 请求 CMS 接口，自动识别 JSON/XML（JSON type=1，XML type=0）
- http list/detail/search 探测使用 ThreadPoolExecutor 并发
- 视频测速已上移到第三层 VideoProbe（总开关 [probe] open_speed_test），这里只落素材
- 涉黄检测复用 list 接口返回文本（utils.av_detector.detect_av），不再单独发起请求

规则：
1. api 为空、http 接口异常、接口解析失败、detail 解析失败或完全没有播放地址 → 剔除站点
   （播放地址是 token/网盘/解析型也算"有播放地址"，只标 play_kind，不判死）
2. 命中涉黄（域名黑名单 / 文本关键词）→ 打标 additional["is_av"]=True，站点保留
3. 分类名命中涉黄关键词 → **只记 additional["av_categories"]，不打 is_av**；
   站点照常进正常订阅，导出时把涉黄分类名从 categories 剔掉（av 订阅单独写这些分类）
4. 统一计分（score.py）：cms 无 home，steps = category(list) / detail / play(有播放地址，不限协议) / search(?wd=)
5. T4（type=4）站点本层只透传，由 T4Probe 判 remote / direct / page 并深测
6. 播放素材（play_url / play_lines）写入 additional，交第三层 VideoProbe 测速 / FourKProbe 探测 4K

性能约定（原实现每个站点新建带 2 次重试的 session、每条请求都能重试 3 遍）：
- 线程本地 session：每线程一个 `create_http_session(retries=0)`，复用连接池，死链不再重试 3 遍；
- `timeout=(connect, read)` 双超时，连接段 4s 快速失败；
- 同一 api_url 的 list 响应在本轮缓存（镜像站大量重复，只请求一次）；
- 所有请求 `verify=False`：证书域名不匹配/自签是常态，不该判死；
- 搜索关键词优先用站点自己返回的首个 vod_name（比固定"爱"准得多，命中率更高）；
- 播放样本取前 3 个 vod 依次尝试，减少"首个条目没有播放地址"造成的误杀；
- 每 25 个站点打一次进度，避免长时间静默。

站点附加信息（additional）：
    probe_kind   cms（T4 站点由 T4Probe 改写为 t4）
    probe_steps  {home:nt, category:ok, detail:ok, play:ok, search:ok}
    probe_level  U*100+B*10（见 score.py）
    probe_status ok / challenge / invalid ...
    cms_categories / av_categories  站点分类名 / 其中命中的涉黄分类名
    play_url / play_lines          第三层测速素材
    speed_*                        第三层写入的测速结果
"""
from typing import List, Any, Optional, Dict, Tuple
import copy
import json
import os
import re
import threading
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import quote, urlsplit

import requests

from script.service.probe.base_probe import BaseProbe
from script.service.probe import score
from script.utils.play_url_helper import extract_line_episodes
from script.utils.http_client import create_http_session
from script.utils.av_detector import (
    detect_av, match_av_categories, DEFAULT_AV_CATEGORY_KEYWORDS,
)
from script.utils.log_helper import log_info, log_warn
from script.utils.url_safety import is_private_host, normalize_url

# JSONP 包装：callback({"list":[...]}) / cb(...) —— 不少国内 CMS 默认这么回
_JSONP_RE = re.compile(r"^[A-Za-z_$][\w$\.]*\s*\((.*)\)\s*;?\s*$", re.S)


class CmsProbe(BaseProbe):
    def __init__(self, timeout: int, ffprobe_timeout: int, sample_count: int = 3,
                 thread_pool: int = 4, speed_min_kbps: float = 300.0, open_speed_test: bool = True,
                 speed_min_ratio: float = 0.8, search_word: str = "爱", do_search: bool = True,
                 window_seconds: float = 8.0, speed_sample_limit: int = 0,
                 av_category_keywords: Optional[List[str]] = None,
                 shape_cache_path: str = "", shape_memory: bool = True):
        self.timeout = timeout
        self.connect_timeout = min(4, max(1, int(timeout)))
        self.ffprobe_timeout = ffprobe_timeout
        # sample_count 即「有效秒样本下限」，原实现里被硬编码成 4 且该参数从未被使用
        self.sample_count = max(2, int(sample_count))
        self.thread_pool = thread_pool
        self.speed_min_ratio = speed_min_ratio
        self.speed_min_kbps = speed_min_kbps if speed_min_kbps > 0 else 300.0
        self.open_speed_test = open_speed_test
        self.search_word = search_word
        self.do_search = do_search
        self.window_seconds = window_seconds
        self.speed_sample_limit = speed_sample_limit
        # 涉黄分类关键词（来自 config.ini [other] av_category_keywords；空则用内置默认）
        self.av_category_keywords = av_category_keywords or DEFAULT_AV_CATEGORY_KEYWORDS
        # 线程本地 session：每线程一个、不重试、连接池可复用
        self._local = threading.local()
        # list 响应缓存：api_url -> (text, latency)，镜像站大量复用同一地址
        self._list_cache: Dict[str, Tuple[str, float]] = {}
        self._list_lock = threading.Lock()
        # 端点形状记忆：记录每个 API 上次成功的 detail 参数（ids/id）和 search 参数（wd/search），
        # 下一轮先打已验证形状，成功即停；失败仍走完整兜底，不改变判定结果。
        self.shape_memory = bool(shape_memory)
        self.shape_cache_path = str(shape_cache_path or "")
        self._shapes: Dict[str, Dict[str, str]] = {}
        self._shape_lock = threading.Lock()
        self._shape_dirty = False
        if self.shape_memory and self.shape_cache_path:
            self._load_shapes()

    # ---------------- 端点形状记忆 ----------------
    @staticmethod
    def _shape_key(api_url: str) -> str:
        try:
            parts = urlsplit(api_url or "")
            return f"{(parts.hostname or '').lower()}{parts.path}".rstrip("/")
        except Exception:  # noqa: BLE001
            return (api_url or "").lower()

    def _load_shapes(self) -> None:
        if not self.shape_cache_path:
            return
        try:
            with open(self.shape_cache_path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                self._shapes = {
                    str(k): {str(a): str(b) for a, b in (v or {}).items()}
                    for k, v in raw.items() if isinstance(v, dict)
                }
        except FileNotFoundError:
            return
        except Exception as exc:  # noqa: BLE001
            log_warn(f"[CmsProbe] 端点形状缓存读取失败，忽略: {type(exc).__name__}: {exc}")

    def _shape_get(self, api_url: str, name: str, allowed: Tuple[str, ...]) -> str:
        if not self.shape_memory:
            return ""
        with self._shape_lock:
            val = (self._shapes.get(self._shape_key(api_url)) or {}).get(name, "")
        return val if val in allowed else ""

    def _shape_set(self, api_url: str, name: str, value: str) -> None:
        if not self.shape_memory or not value:
            return
        key = self._shape_key(api_url)
        with self._shape_lock:
            row = self._shapes.setdefault(key, {})
            if row.get(name) != value:
                row[name] = value
                self._shape_dirty = True

    def _save_shapes(self) -> None:
        if not (self.shape_memory and self.shape_cache_path and self._shape_dirty):
            return
        try:
            os.makedirs(os.path.dirname(self.shape_cache_path) or ".", exist_ok=True)
            tmp = self.shape_cache_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self._shapes, f, ensure_ascii=False, sort_keys=True, indent=1)
            os.replace(tmp, self.shape_cache_path)
            self._shape_dirty = False
        except Exception as exc:  # noqa: BLE001
            log_warn(f"[CmsProbe] 端点形状缓存写入失败: {type(exc).__name__}: {exc}")

    # ---------------- 会话 ----------------
    def _session(self):
        s = getattr(self._local, "session", None)
        if s is None:
            s = create_http_session(retries=0, pool_size=max(10, self.thread_pool * 2))
            self._local.session = s
        return s

    # ---------------- 基础解析 ----------------
    def _parse_response(self, resp_text: str) -> tuple[int, Any]:
        """自动识别返回内容：JSON 成功 -> type=1，XML 成功 -> type=0，失败返回 -1。

        容错：去掉 BOM、解包 JSONP（callback({...})）后再试一次。
        """
        if not resp_text or not isinstance(resp_text, str):
            return -1, None
        text = resp_text.lstrip("\ufeff").strip()
        try:
            return 1, json.loads(text)
        except json.JSONDecodeError:
            pass
        m = _JSONP_RE.match(text)
        if m:
            try:
                return 1, json.loads(m.group(1))
            except json.JSONDecodeError:
                pass
        try:
            return 0, ET.fromstring(text)
        except Exception:  # noqa: BLE001
            return -1, None

    @staticmethod
    def _list_len(parsed: Any, data_type: int) -> int:
        """list 结构里的条目数（json / xml 两种）。"""
        if parsed is None:
            return 0
        try:
            if data_type == 1:
                if isinstance(parsed, dict):
                    if isinstance(parsed.get("list"), list):
                        return len(parsed["list"])
                    # 少数接口直接返回列表 / {data:[...]}
                    if isinstance(parsed.get("data"), list):
                        return len(parsed["data"])
                    return 0
                return 0
            items = parsed.findall("./channel/list/video", {})
            if not items:
                items = parsed.findall(".//video", {})
            return len(items)
        except Exception:  # noqa: BLE001
            return 0

    @staticmethod
    def _extract_categories(parsed: Any, data_type: int) -> List[str]:
        """从 list 接口提取站点分类名（json: class[].type_name；xml: class/ty 文本）。"""
        names: List[str] = []
        try:
            if data_type == 1:
                if isinstance(parsed, dict):
                    cls = parsed.get("class")
                    if isinstance(cls, list):
                        for c in cls:
                            if isinstance(c, dict):
                                nm = c.get("type_name") or c.get("name") or c.get("type_id")
                            else:
                                nm = c
                            if isinstance(nm, str) and nm.strip():
                                names.append(nm.strip())
            else:
                nodes = parsed.findall("./class/ty", {})
                if not nodes:
                    nodes = parsed.findall(".//ty", {})
                for node in nodes:
                    if node.text and node.text.strip():
                        names.append(node.text.strip())
        except Exception:  # noqa: BLE001
            return []
        # 去重保序
        out: List[str] = []
        seen = set()
        for n in names:
            if n not in seen:
                seen.add(n)
                out.append(n)
        return out

    @staticmethod
    def _vod_items(parsed: Any, data_type: int) -> List[Any]:
        """取 list 里的条目（json dict 列表 / xml video 元素列表）。"""
        if parsed is None:
            return []
        try:
            if data_type == 1:
                if isinstance(parsed, dict) and isinstance(parsed.get("list"), list):
                    return [x for x in parsed["list"] if isinstance(x, dict)]
                if isinstance(parsed, dict) and isinstance(parsed.get("data"), list):
                    return [x for x in parsed["data"] if isinstance(x, dict)]
                return []
            items = parsed.findall("./channel/list/video", {})
            if not items:
                items = parsed.findall(".//video", {})
            return items
        except Exception:  # noqa: BLE001
            return []

    # ---------------- 搜索级 ----------------
    def _probe_search(self, session, api_url: str, word: str) -> tuple[bool, str]:
        """CMS 搜索级：`?wd=` / `?search=` 任一生效且能返回列表即通过。"""
        if not self.do_search:
            return False, "配置关闭 search"
        # 形状记忆：上次成功的参数先打；失败仍回落到另一个参数
        pref = self._shape_get(api_url, "search", ("wd", "search"))
        params = [pref] if pref else []
        for p in ("wd", "search"):
            if p not in params:
                params.append(p)
        for p in params:
            url = f"{api_url}{'&' if '?' in api_url else '?'}{p}={quote(word)}"
            try:
                resp = self._get_with_retry(session, url, retries=1)
                if resp.status_code != 200:
                    continue
                flag, parsed = self._parse_response(resp.text)
                if flag == -1:
                    continue
                if self._list_len(parsed, flag) > 0:
                    self._shape_set(api_url, "search", p)
                    return True, f"search ok（{p}={word}）"
            except Exception as e:  # noqa: BLE001
                log_warn(f"CMS search 探测异常 {api_url} param={p} err={str(e)[:100]}")
        return False, f"search 无结果（{word}）"

    # ---------------- 打标 ----------------
    @staticmethod
    def _mark(item: Any, steps: dict, extra: str = "") -> None:
        info = score.compute(steps)
        item.additional["probe_kind"] = "cms"
        item.additional["probe_steps"] = info["steps"]
        item.additional["probe_level"] = info["level"]
        item.additional["probe_grade"] = info["grade"]
        item.additional["probe_usable"] = info["usable"]
        # cms 天然没有 home（结构使然），不按"浏览层缺失"判降级
        item.additional["probe_degraded"] = False
        item.additional["probe_bits"] = {"u": info["u"], "b": info["b"], "sig": info["sig"]}
        item.additional["probe_status"] = "ok" if info["usable"] else info["grade"].lower()
        item.additional["probe_msg"] = (
            f"{info['sig']} level={info['level']} grade={info['grade']}"
            + (f" | {extra}" if extra else "")
        )

    # ---------------- list 请求（带本轮缓存） ----------------
    _TRANSIENT_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})

    def _get_with_retry(self, session, url: str, retries: int = 1):
        """只为连接超时/连接错误/瞬时 5xx 重试一次；404、解析失败不重试。"""
        last_exc = None
        for attempt in range(retries + 1):
            try:
                resp = session.get(url, timeout=(self.connect_timeout, self.timeout),
                                   allow_redirects=True, verify=False)
                if resp.status_code in self._TRANSIENT_STATUS and attempt < retries:
                    time.sleep(0.4 + 0.2 * attempt)
                    continue
                return resp
            except (requests.Timeout, requests.ConnectionError) as exc:
                last_exc = exc
                if attempt >= retries:
                    raise
                time.sleep(0.4 + 0.2 * attempt)
        if last_exc is not None:
            raise last_exc
        raise requests.RequestException(f"CMS request failed: {url}")

    def _fetch_list(self, session, api_url: str) -> Tuple[str, float]:
        # 标准 MacCMS：裸 api 或已带 ac=list 都能回数据；没带 ac 参数时补 ?ac=list
        url = api_url
        if "ac=" not in url.lower():
            url = api_url + ("&" if "?" in api_url else "?") + "ac=list"
        with self._list_lock:
            hit = self._list_cache.get(url)
        if hit is not None:
            return hit
        t0 = time.perf_counter()
        resp = self._get_with_retry(session, url, retries=1)
        resp.raise_for_status()
        text = resp.text
        lat = resp.elapsed.total_seconds() if resp.elapsed else round(time.perf_counter() - t0, 3)
        with self._list_lock:
            self._list_cache[url] = (text, lat)
        return text, lat

    @staticmethod
    def _first_type_id(parsed: Any, data_type: int) -> Optional[str]:
        """取第一个分类 id，用于 ac=list 不带 list 时兜底拉一页真实列表。"""
        try:
            if data_type == 1 and isinstance(parsed, dict):
                for c in (parsed.get("class") or []):
                    if isinstance(c, dict) and str(c.get("type_id") or "").strip():
                        return str(c["type_id"]).strip()
            elif data_type != 1:
                for node in parsed.findall(".//ty"):
                    tid = node.find("id")
                    if tid is not None and (tid.text or "").strip():
                        return tid.text.strip()
        except Exception:  # noqa: BLE001
            return None
        return None

    # ---------------- 单站点 worker ----------------
    def _worker_http_probe(self, item: Any):
        """
        【http 探测 worker，使用线程本地 session】
        返回：(is_success:bool, item, play_sample_url:str, log_msg:str)
        """
        key = getattr(item, "key", "unknown")
        session = self._session()
        api_url = normalize_url(getattr(item, "api", None))
        site_type = getattr(item, "type", 0)

        # ========= type=4 T4：交给 T4Probe 做 remote/direct/page 判定（L2），这里只透传 =========
        if site_type == 4:
            item.additional.setdefault("probe_kind", "t4")
            item.additional["probe_layers"] = {
                **(item.additional.get("probe_layers") or {}), "deep": "pending_t4",
            }
            return True, item, "", ""

        # ========= 普通 CMS：list → detail →（search） =========
        if not api_url:
            item.additional["probe_kind"] = "cms"
            item.additional["probe_level"] = 0
            item.additional["probe_status"] = "invalid"
            item.additional["probe_layers"] = {"deep": "fail"}
            # 没有 api 地址的 CMS 是结构性无效站点，留着只会被导出成空接口，直接剔除
            return False, item, "", f"CMS站点无api地址，剔除 key={key}"
        if is_private_host(api_url, resolve_dns=True):
            item.additional["probe_kind"] = "cms"
            item.additional["probe_level"] = 0
            item.additional["probe_status"] = "invalid"
            item.additional["probe_layers"] = {"deep": "fail"}
            return False, item, "", f"CMS站点api为私网/本地地址，剔除 key={key}"
        try:
            resp_text, http_latency = self._fetch_list(session, api_url)
            item.resp_raw_text = resp_text
            # ---- 涉黄打标：复用本次已抓取的文本，不再单独请求 ----
            is_av, av_msg = detect_av(api_url, resp_text)
            if is_av:
                item.additional["is_av"] = True
                log_warn(f"CmsSite 判定涉黄 key={key} 原因:{av_msg}，标记 is_av=True，站点保留")
            # ---- 解析 list 接口 ----
            type_flag, parsed_list_data = self._parse_response(resp_text)
            if type_flag == -1 or parsed_list_data is None:
                self._mark(item, {"category": "fail"}, "list 解析失败")
                return True, item, "", f"CMS接口解析失败，保留并记 fail key={key}"
            item.type = type_flag
            # ---- 分类名提取 + 分类级涉黄打标（只记 av_categories，不打 is_av） ----
            cms_categories = self._extract_categories(parsed_list_data, type_flag)
            if cms_categories:
                item.additional["cms_categories"] = cms_categories
                hit_cats = match_av_categories(cms_categories, self.av_category_keywords)
                if hit_cats:
                    # 分类命中只做"分类名过滤"：涉黄分类名记 av_categories，
                    # 不标 is_av（站点仍进正常订阅，导出时只把这些分类名从 categories 剔掉）
                    item.additional["av_categories"] = hit_cats
                    item.additional["av_reason"] = f"分类命中: {','.join(hit_cats)}"
                    log_warn(f"CmsSite 分类涉黄 key={key} 分类命中:{','.join(hit_cats)} → av_categories={len(hit_cats)} 个")
            # ---- 取首个 vod：id / name（name 用作搜索关键词）----
            vods = self._vod_items(parsed_list_data, type_flag)
            # 部分站点 ac=list 只回 class 不回 list：按首个分类兜底拉一页 detail 列表
            if not vods:
                tid = self._first_type_id(parsed_list_data, type_flag)
                if tid:
                    sep = "&" if "?" in api_url else "?"
                    fallback_url = f"{api_url}{sep}ac=detail&t={tid}&pg=1"
                    try:
                        fb_resp = self._get_with_retry(session, fallback_url, retries=1)
                        if fb_resp.status_code == 200:
                            fb_flag, fb_data = self._parse_response(fb_resp.text)
                            fb_vods = self._vod_items(fb_data, fb_flag) if fb_flag != -1 else []
                            if fb_vods:
                                parsed_list_data, type_flag = fb_data, fb_flag
                                vods = fb_vods
                    except Exception:  # noqa: BLE001
                        pass
            vod_id = None
            vod_name = ""
            first_play_raw = ""
            # 候选片单：首条 detail 偶发 500/空响应时不要整站判 fail，
            # 换第 2、第 3 条再试（每条只是多一次请求，成本远低于丢掉一个站）。
            vod_cands: List[Tuple[str, str, str]] = []
            if vods:
                for v0 in vods[:3]:
                    cid, cname, cplay = "", "", ""
                    if type_flag == 1:
                        cid = str(v0.get("vod_id") or "").strip()
                        cname = str(v0.get("vod_name") or "")
                        cplay = str(v0.get("vod_play_url") or "")
                    else:
                        eid = v0.find("id")
                        if eid is not None and eid.text:
                            cid = eid.text.strip()
                        enm = v0.find("name")
                        if enm is not None and enm.text:
                            cname = enm.text.strip()
                    if cid and cid not in [c[0] for c in vod_cands]:
                        vod_cands.append((cid, cname, cplay))
                if vod_cands:
                    vod_id, vod_name, first_play_raw = vod_cands[0]
            if not vod_id:
                self._mark(item, {"category": "fail"}, "list 无 vod_id")
                return True, item, "", f"CMS list接口获取不到vod_id，保留并记 fail key={key}"
            # ---- detail 接口：兼容 ids / id；记忆上次成功的参数顺序，失败仍双参数兜底 ----
            sep = "&" if "?" in api_url else "?"
            detail_type_flag = -1
            parsed_detail_data = None
            detail_parsed = False
            detail_text = ""
            resp_detail = None
            detail_attempts: List[Dict[str, Any]] = []
            pref_param = self._shape_get(api_url, "detail", ("ids", "id"))
            d_params = [pref_param] if pref_param else []
            for p in ("ids", "id"):
                if p not in d_params:
                    d_params.append(p)
            for cand_id, cand_name, cand_play in (vod_cands or [(vod_id, vod_name, first_play_raw)]):
                for param in d_params:
                    d_url = f"{api_url}{sep}ac=detail&{param}={cand_id}"
                    try:
                        r1 = self._get_with_retry(session, d_url, retries=1)
                    except Exception as exc:  # noqa: BLE001
                        detail_attempts.append({"vod_id": cand_id, "src": param,
                                                "http": 0, "parsed": False, "has_play": False})
                        log_warn(f"CMS detail 请求异常 key={key} param={param} err={str(exc)[:80]}")
                        continue
                    d_text = r1.text
                    t_flag, t_data = self._parse_response(d_text)
                    t_parsed = (t_flag != -1 and t_data is not None)
                    has_p = bool(self._first_play_url_any(t_data, t_flag)) if t_parsed else False
                    detail_attempts.append({"vod_id": cand_id, "src": param,
                                            "http": r1.status_code, "parsed": t_parsed,
                                            "has_play": has_p})
                    if r1.status_code != 200 or len(d_text) < 30 or not (t_parsed and has_p):
                        continue
                    detail_text, resp_detail = d_text, r1
                    detail_type_flag, parsed_detail_data = t_flag, t_data
                    detail_parsed = True
                    vod_id, vod_name, first_play_raw = cand_id, cand_name, cand_play
                    self._shape_set(api_url, "detail", param)
                    break
                if detail_parsed:
                    break
            if vod_cands:
                item.additional["detail_attempts"] = detail_attempts
            if not detail_parsed:
                http_fail = bool(detail_attempts) and all(
                    a.get("http") not in (200, 201) for a in detail_attempts)
                msg = "detail 请求失败" if http_fail else (
                    "detail 解析失败" if not any(a.get("parsed") for a in detail_attempts)
                    else "无播放地址")
                self._mark(item, {"category": "ok", "detail": "fail"}, msg)
                return True, item, "", f"CMS {msg}（已试 {len(detail_attempts)} 条片单）key={key}"
            # 播放地址存在性（不限协议）：token / 网盘 / 解析型也算"源声称能播"，
            # 不能因为不是 http 直链就判 detail fail（大量可播源会被误杀）
            play_any = ""
            if detail_parsed:
                play_any = self._first_play_url_any(parsed_detail_data, detail_type_flag)
            if not play_any and first_play_raw:
                play_any = self._first_play_url_any(
                    {"list": [{"vod_play_url": first_play_raw}]}, 1)
            play_kind = self._play_kind_of(play_any)
            has_play = bool(play_any)
            # 只有直连（或可嗅探的 html 页）才落测速素材；token/网盘/解析只记录类型
            play_sample_url = None
            if has_play and play_kind in ("direct", "html"):
                if detail_parsed:
                    play_sample_url = self._extract_sample_video(parsed_detail_data, detail_type_flag)
                if not play_sample_url and play_kind == "direct":
                    play_sample_url = self._parse_play_url_str(first_play_raw)
                if not play_sample_url and play_kind == "html":
                    play_sample_url = play_any
            if not detail_parsed:
                self._mark(item, {"category": "ok", "detail": "fail"}, "detail 解析失败")
                return True, item, "", f"CMS detail 解析失败，保留并记 fail key={key}"
            if not has_play:
                # 走到这里说明候选片单都没 play，按无播放地址记 fail（保留站点）
                self._mark(item, {"category": "ok", "detail": "fail"}, "无播放地址")
                return True, item, "", f"CMS 无播放地址，保留并记 fail key={key}"
            # ---- search 级（优先用站点自己的首个片名做关键词，命中率更高）----
            search_word = (vod_name or self.search_word or "爱").strip()[:20]
            # 站点自身真实片名：供 FourKProbe 在配置片名全部搜不到时兜底（一定存在于本站）
            if vod_name:
                item.additional["sample_vod_name"] = vod_name.strip()[:60]
                item.additional["sample_vod_id"] = str(vod_id)
            search_ok, search_msg = self._probe_search(session, api_url, search_word)
            item.latency = http_latency
            self._mark(item, {
                "home": "nt", "category": "ok",
                "detail": "ok",
                "play": "ok", "search": "ok" if search_ok else "fail",
            }, search_msg)
            # ---- 第三层（视频测速）素材：只放可直测/可嗅探地址，本层不做测速/剔除 ----
            item.additional["play_kind"] = play_kind
            item.additional["media_direct"] = play_kind in ("direct", "html")
            if play_sample_url:
                item.additional["play_url"] = play_sample_url
            lines = self._extract_play_lines(parsed_detail_data, detail_type_flag) if detail_parsed else []
            candidates = self._extract_play_candidates_all(parsed_detail_data, detail_type_flag) if detail_parsed else []
            if candidates:
                item.additional["play_candidates_all"] = candidates
            if not lines and play_sample_url:
                lines = [{"flag": "sample", "url": play_sample_url}]
            if lines:
                item.additional["play_lines"] = lines
            item.additional["net_latency"] = http_latency
            return True, item, play_sample_url or "", ""
        except Exception as e:  # noqa: BLE001
            err_msg = f"CMS接口请求异常 {key} err:{str(e)[:120]}"
            item.additional.setdefault("probe_kind", "cms")
            if item.additional.get("probe_level") is None:
                self._mark(item, {"category": "fail"}, "请求异常")
            item.additional["probe_layers"] = {"deep": "fail"}
            # 请求异常属于网络层失败（超时/连接被拒）：这是唯一允许剔除的情形
            return False, item, "", err_msg

    # ---------------- 主流程 ----------------
    def run(self, item_list: List[Any]) -> List[Any]:
        valid_items: List[Any] = []
        http_executor: Optional[ThreadPoolExecutor] = None
        total = len(item_list)
        # ---- 源级去重：同一 api（同 type）只真测活一次，其余站点克隆结论 ----
        # 实测 153 个 CMS 站点只有 57 个唯一 api，重复站点的 list/detail/search 完全一样。
        # key/name/ext 不参与归组，因为 CMS 探测只用 api；同 api 不同 type 需要分开（T4 透传）。
        groups: Dict[str, List[Any]] = {}
        for item in item_list:
            api = normalize_url(getattr(item, "api", None)) or ""
            if not api:
                continue
            gkey = f"{api.lower()}|{getattr(item, 'type', 0)}"
            groups.setdefault(gkey, []).append(item)
        reps: List[Any] = []
        grouped_cnt = 0
        seen_ids: set = set()
        for members in groups.values():
            reps.append(members[0])
            for m in members:
                seen_ids.add(id(m))
            grouped_cnt += len(members) - 1
        for item in item_list:
            if id(item) not in seen_ids:
                reps.append(item)
                seen_ids.add(id(item))
        if grouped_cnt:
            log_info(f"[CmsProbe] 源级去重：{total} 站 → {len(reps)} 个唯一 api"
                     f"（合并 {grouped_cnt} 站）")
        try:
            log_info(f"CMS http 并发校验开始，待校验站点数: {len(reps)}（原始 {total}），"
                     f"thread_pool={self.thread_pool}，"
                     f"连接超时={self.connect_timeout}s 读超时={self.timeout}s 不重试")
            http_executor = ThreadPoolExecutor(max_workers=self.thread_pool)
            future_to_item = {http_executor.submit(self._worker_http_probe, item): item for item in reps}
            # 代表站 → 同源站点列表（含代表自己），用于克隆结论
            members_of = {id(m[0]): m for m in groups.values() if m}
            done = 0
            t0 = time.perf_counter()
            fail_cnt = 0
            for fut in as_completed(future_to_item):
                rep_item = future_to_item[fut]
                ok, item, play_sample_url, log_msg = fut.result()
                done += 1
                if log_msg:
                    fail_cnt += 1
                    log_warn(log_msg)
                members = members_of.get(id(rep_item), [rep_item])
                # 只测了代表站：把探测状态（additional/type/latency）克隆给同源站点
                if isinstance(getattr(item, "additional", None), dict):
                    for alias in members:
                        if alias is item:
                            continue
                        if not isinstance(getattr(alias, "additional", None), dict):
                            alias.additional = {}
                        alias.additional.update(copy.deepcopy(item.additional))
                        alias.additional["probe_shared"] = True
                        alias.additional["probe_shared_from"] = str(getattr(item, "key", "") or "")
                        if hasattr(item, "type"):
                            alias.type = item.type
                        if hasattr(item, "latency"):
                            alias.latency = item.latency
                        if hasattr(item, "resp_raw_text"):
                            alias.resp_raw_text = item.resp_raw_text
                if ok:
                    for alias in members:
                        valid_items.append((alias, play_sample_url))
                if done % 25 == 0 or done == len(reps):
                    log_info(f"[CmsProbe] http进度 {done}/{len(reps)}：通过={len(valid_items)} 失败={fail_cnt} "
                             f"耗时={time.perf_counter() - t0:.1f}s")
        except KeyboardInterrupt:
            log_warn("\n⚠收到 Ctrl-C 中断信号，请求停止探测，ffprobe 子进程由全局 signal 处理器强制回收，请稍候……")
            raise
        finally:
            if http_executor is not None:
                http_executor.shutdown(wait=True)

        # 第三层（视频测速）由 VideoProbe 统一执行，总开关 [probe] open_speed_test：
        # 本层只落「可测素材」并打 deep 标记，测速结果在第三层写入 additional，不在这里剔除。
        processed = [item for item, _ in valid_items]
        for item in processed:
            item.speed_val = 0.0
            item.additional.setdefault("speed_status", "layer3")
            layers = dict(item.additional.get("probe_layers") or {})
            layers["deep"] = "ok" if item.additional.get("probe_usable") else "fail"
            item.additional["probe_layers"] = layers
        log_info(f"CMS 深测完成，输出站点数: {len(processed)}（视频测速交由 VideoProbe）")

        # ========== 排序：吞吐从高到低；无测速数据的按 ttfb/latency 兜底 ==========
        def sort_key(o):
            return (
                -getattr(o, "speed_val", 0),
                o.additional.get("speed_ttfb_ms", 0) if hasattr(o, "additional") else 0,
                getattr(o, "latency", 999.0),
            )
        processed.sort(key=sort_key)
        lv = {}
        for o in processed:
            lv[(o.additional or {}).get("probe_level", 0)] = lv.get((o.additional or {}).get("probe_level", 0), 0) + 1
        log_info(f"CMS 探测完成：输入={total} 存活={len(processed)} "
                 f"剔除={total - len(processed)} 等级分布={dict(sorted(lv.items(), reverse=True))}")
        self._save_shapes()
        return processed

    def _parse_play_url_str(self, play_raw: str):
        """兼容 $ $$ $$$ 多种分隔符，过滤 html 链接。"""
        if not play_raw or not isinstance(play_raw, str):
            return None
        parts = play_raw.split("#")
        for item in parts:
            clean_item = re.sub(r"\${1,3}", "$", item)
            if "$" in clean_item:
                _, url_candidate = clean_item.split("$", maxsplit=1)
                url_candidate = url_candidate.strip()
                if url_candidate.startswith(("http://", "https://")) and ("$" not in url_candidate):
                    lower_url = url_candidate.lower()
                    if lower_url.endswith(".html") or lower_url.endswith(".htm"):
                        continue
                    return url_candidate
        return None

    # 播放地址形态分类统一走 score.classify_play_kind（direct 才真正可测速）
    def _play_kind_of(self, url: str) -> str:
        """把播放地址归一成 direct / html / parse / cloud / p2p / stream / token。"""
        return score.classify_play_kind(url)

    def _first_play_url_any(self, parsed_data, data_type: int) -> str:
        """取详情/列表里第一条播放地址，不限协议（token/网盘也要能识别出来）。"""
        for vod in self._vod_items(parsed_data, data_type):
            if data_type == 1:
                play_raw = vod.get("vod_play_url") or vod.get("vod_play_link") or ""
            else:
                vlink_el = vod.find("vlink")
                plink_el = vod.find("plink")
                play_raw = (vlink_el.text.strip() if vlink_el is not None and vlink_el.text else
                            (plink_el.text.strip() if plink_el is not None and plink_el.text else ""))
            if not str(play_raw or "").strip():
                continue
            for chunk in str(play_raw).split("#"):
                clean = re.sub(r"\${1,3}", "$", chunk)
                if "$" in clean:
                    cand = clean.split("$", maxsplit=1)[1].strip()
                else:
                    cand = clean.strip()
                if cand:
                    return cand
        return ""

    def _extract_sample_video(self, parsed_data, data_type: int) -> Optional[str]:
        """提取 cms 视频播放样例链接。data_type=1 json；data_type=0 xml(苹果cms rss xml)。

        依次尝试前 3 个 vod（首个条目没播放地址时不再直接判死，减少误杀）。
        """
        vods = self._vod_items(parsed_data, data_type)
        for vod in vods[:3]:
            play_raw = None
            if data_type == 1:
                play_raw = vod.get("vod_play_url") or vod.get("vod_play_link")
            else:
                vlink_el = vod.find("vlink")
                plink_el = vod.find("plink")
                if vlink_el is not None and vlink_el.text:
                    play_raw = vlink_el.text.strip()
                elif plink_el is not None and plink_el.text:
                    play_raw = plink_el.text.strip()
            if play_raw:
                url = self._parse_play_url_str(play_raw)
                if url:
                    return url
        return None

    def _extract_play_candidates_all(self, parsed_data, data_type: int, limit: int = 0) -> list:
        """JSON CMS 的完整线路池（含相对 ID/加密串），供 4K 探测使用。"""
        if data_type != 1:
            return []
        for vod in self._vod_items(parsed_data, data_type):
            if not isinstance(vod, dict) or not str(vod.get("vod_play_url") or "").strip():
                continue
            lines = extract_line_episodes(vod, limit_lines=limit)
            if lines:
                return lines
        return []

    def _extract_play_lines(self, parsed_data, data_type: int, limit: int = 8) -> list:
        """抽取线路列表（每条线路取第一集）：[{"flag","url"}]，供 L3 测速 / 4K 探测使用。"""
        out: list = []
        for vod in self._vod_items(parsed_data, data_type):
            if data_type == 1:
                flags = str(vod.get("vod_play_from") or "").split("$$$")
                play_raw = vod.get("vod_play_url") or vod.get("vod_play_link") or ""
            else:
                flags = []
                vlink_el = vod.find("vlink")
                plink_el = vod.find("plink")
                play_raw = (vlink_el.text.strip() if vlink_el is not None and vlink_el.text else
                            (plink_el.text.strip() if plink_el is not None and plink_el.text else ""))
            if not isinstance(play_raw, str) or not play_raw:
                continue
            for i, chunk in enumerate(re.split(r"\$\$\$", play_raw)):
                url = self._parse_play_url_str(chunk)
                if not url:
                    continue
                flag = flags[i].strip() if i < len(flags) and flags[i].strip() else f"线路{i + 1}"
                out.append({"flag": flag, "url": url})
                if len(out) >= limit:
                    return out
            if out:
                break
        return out
