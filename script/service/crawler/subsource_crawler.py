"""
subsource_crawler：订阅源爬虫
职责：拉取订阅、脏 json 清洗解析、相对路径处理、spider 转 jar、递归嵌套订阅、dict 转模型
变更点：
1. 移除订阅源内部所有独立去重，全局去重交给上层 DedupFilter
2. 模型区分严格依据 type 字段：type=0/1 → CmsSite；type=3 → CspSite
3. SubRawResult.flags 修改为 List[FlagsItem]
4. 顶层 subscribe_url_list 使用 ThreadPoolExecutor 并发抓取；内部嵌套子订阅保持单线程递归
5. 每个 worker 独立创建 session，不再全局共享 session
已移除：黑名单过滤、live 可用性探测（下沉 Filter/Probe 层）
输出：List[SubRawResult] 原始未过滤未探测模型实例
"""
from dataclasses import dataclass
from typing import List, Set, Union, Any, Optional
import json5, re
import demjson3
import time
import requests
from concurrent.futures import ThreadPoolExecutor, as_completed
from script.service.crawler.base_crawler import BaseCrawler
from script.service.crawler.source_cache import SourceCache
from script.model.site_model import CspSite, CmsSite
from script.model.live_model import LiveItem
from script.model.parse_model import ParseItem
from script.model.extra_model import AdsItem, RulesItem, FlagsItem, DohItem
from script.utils import (
    clean_json_raw_text, get_url_dir, process_relative_path,
    normalize_site_item, normalize_live_item, normalize_simple_dict,
    is_chinese_domain,
)
from script.config.config_loader import MAX_RECURSION_DEPTH
from script.utils.log_helper import log_info, log_warn
from script.utils.host_helper import extract_real_host

@dataclass
class SubRawResult:
    """单个订阅源解析结果，全部为原始模型实例，未经过滤未探测。"""
    csp_sites: List[CspSite]
    cms_sites: List[CmsSite]
    lives: List[LiveItem]
    parses: List[ParseItem]
    doh: List[DohItem]
    rules: List[RulesItem]
    ads: List[AdsItem]
    flags: List[FlagsItem]


class SubSourceCrawler(BaseCrawler):
    def __init__(
        self,
        subscribe_url_list: list[str],
        request_timeout: int = 15,
        request_delay: float = 0.8,
        max_workers: int = 4,
        source_cache_path: str = "",
        source_cache_ttl_hours: int = 168,
        source_cache_enabled: bool = True,
    ):
        self.subscribe_url_list = subscribe_url_list
        self.request_timeout = request_timeout
        self.request_delay = request_delay
        self.max_workers = max_workers
        self.source_cache = (
            SourceCache(source_cache_path, ttl_hours=source_cache_ttl_hours,
                        enabled=source_cache_enabled)
            if source_cache_path and source_cache_enabled else None
        )

    def _parse_sub_site_dict_to_model(self, item: dict) -> CspSite | CmsSite | None:
        """dict -> CspSite / CmsSite 模型。规则：type=0/1 → CmsSite；type=3/4 → CspSite。"""
        key = item.get("key", "")
        if not key or not isinstance(key, str):
            return None
        site_type = item.get("type", 1)
        try:
            site_type = int(site_type)
        except (ValueError, TypeError):
            site_type = 1
        if site_type == 3:
            return CspSite(
                key=key,
                api=item.get("api", ""),
                jar=item.get("jar"),
                type=site_type,
                name=item.get("name"),
                ext=item.get("ext"),
                playerType=item.get("playerType"),
                searchable=item.get("searchable"),
                quickSearch=item.get("quickSearch"),
                filterable=item.get("filterable"),
                changeable=item.get("changeable"),
            )
        elif site_type in (0, 1, 4):
            cms = CmsSite(
                key=key,
                api=item.get("api"),
                type=site_type,
                name=item.get("name"),
                ext=item.get("ext"),
                playerType=item.get("playerType"),
                searchable=item.get("searchable"),
                quickSearch=item.get("quickSearch"),
                filterable=item.get("filterable"),
                changeable=item.get("changeable"),
            )
            cms._real_host = extract_real_host(cms.api)
            return cms
        else:
            log_warn(f"站点key={key} 未知type={site_type}，跳过")
            return None

    def _parse_live_dict_to_model(self, raw: dict) -> LiveItem:
        standard_keys = {"name", "type", "url", "playerType", "epg", "logo", "ua"}
        item = LiveItem(
            name=raw.get("name", ""),
            type=raw.get("type", 0),
            url=raw.get("url", ""),
            playerType=raw.get("playerType"),
            epg=raw.get("epg"),
            logo=raw.get("logo"),
            ua=raw.get("ua"),
        )
        for k, v in raw.items():
            if k not in standard_keys:
                item.additional[k] = v
        return item


    def _parse_parse_dict_to_model(self, raw: dict) -> ParseItem:
        standard_keys = {"name", "type", "url", "ext"}
        item = ParseItem(
            name=raw.get("name"),
            type=raw.get("type"),
            url=raw.get("url", ""),
            ext=raw.get("ext"),
        )
        for k, v in raw.items():
            if k not in standard_keys:
                item.additional[k] = v
        return item


    def _parse_doh_dict_to_model(self, raw: dict) -> DohItem:
        standard_keys = {"name", "url", "ips"}
        item = DohItem(
            name=raw.get("name"),
            url=raw.get("url"),
            ips=raw.get("ips"),
        )
        for k, v in raw.items():
            if k not in standard_keys:
                item.additional[k] = v
        return item

    def _as_list(self, val: Union[None, str, List[Any]]) -> Optional[List[str]]:
        """兼容 rules 字段：字符串转数组，数组直接返回，None 返回 None。"""
        if val is None:
            return None
        if isinstance(val, str):
            return [val]
        if isinstance(val, list):
            return [str(x) for x in val]
        return None

    def _parse_rules_dict_to_model(self, raw: dict) -> RulesItem:
        regex_val = raw.get("regex")
        if regex_val is None:
            regex_val = raw.get("rule")
        item = RulesItem(
            name=raw.get("name"),
            regex=self._as_list(regex_val),
            script=self._as_list(raw.get("script")),
            exclude=self._as_list(raw.get("exclude")),
        )
        standard_keys = {"name", "hosts", "regex", "rule", "script", "exclude"}
        for k, v in raw.items():
            if k not in standard_keys:
                item.additional[k] = v
        return item

    def _parse_ads_str_to_model(self, raw_str: str) -> AdsItem:
        return AdsItem(value=raw_str)

    def _parse_flags_str_to_model(self, raw_str: str) -> FlagsItem:
        return FlagsItem(value=raw_str)

    def _decode_subscribe_text(self, raw_text: str) -> Optional[dict]:
        """把订阅原文解析成 dict；json5 失败后用 demjson3 容错。"""
        if not raw_text:
            return None
        match_json_obj = re.search(r"\{[\s\S]*\}", raw_text)
        work_text = match_json_obj.group(0) if match_json_obj else raw_text
        try:
            data = json5.loads(work_text)
        except Exception as e1:  # noqa: BLE001
            log_warn(f"json5解析失败:{str(e1)}")
            try:
                data = demjson3.decode(work_text)
            except Exception as e2:  # noqa: BLE001
                log_warn(f"❌整体JSON解析全部失败，json5_err={str(e1)} demjson3_err={str(e2)}")
                return None
        return data if isinstance(data, dict) else None

    def _load_subscribe_data(self, source_url: str, req_timeout: int) -> Optional[dict]:
        """拉取并解析订阅；请求或解析失败时回退到 last-good 原文缓存。"""
        raw_text = ""
        session = requests.Session()
        session.headers["User-Agent"] = "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
        try:
            resp = session.get(source_url, timeout=req_timeout, allow_redirects=True)
            resp.raise_for_status()
            raw_text = resp.content.decode("utf-8-sig", errors="ignore")
        except Exception as exc:  # noqa: BLE001
            log_warn(f"❌订阅请求失败 {source_url}: {str(exc)}")
        finally:
            session.close()

        if raw_text:
            data = self._decode_subscribe_text(raw_text)
            if data is not None:
                if self.source_cache:
                    self.source_cache.put(source_url, raw_text)
                return data

        if self.source_cache:
            cached = self.source_cache.get(source_url)
            if cached:
                data = self._decode_subscribe_text(cached)
                if data is not None:
                    return data
        return None

    def _parse_one_subscribe(self, source_url: str, fetched_urls: Set[str], depth: int, req_timeout: int):
        """
        解析单个订阅源（递归，子订阅保持单线程）。
        :param source_url: 当前订阅链接
        :param fetched_urls: 当前顶层订阅源内部的已抓取 url 集合，防循环嵌套
        :param depth: 当前递归深度
        :param req_timeout: http 超时
        """
        csp_model_list: List[CspSite] = []
        cms_model_list: List[CmsSite] = []
        live_model_list: List[LiveItem] = []
        parse_model_list: List[ParseItem] = []
        doh_model_list: List[DohItem] = []
        rules_model_list: List[RulesItem] = []
        ads_model_list: List[AdsItem] = []
        flags_model_list: List[FlagsItem] = []

        if depth >= MAX_RECURSION_DEPTH:
            log_warn(f"⚠超过递归深度跳过 {source_url} | depth={depth} max={MAX_RECURSION_DEPTH}")
            return (csp_model_list, cms_model_list, live_model_list, parse_model_list,
                    doh_model_list, rules_model_list, ads_model_list, flags_model_list)
        if is_chinese_domain(source_url):
            log_warn(f"🚫跳过中文域名源: {source_url}")
            return (csp_model_list, cms_model_list, live_model_list, parse_model_list,
                    doh_model_list, rules_model_list, ads_model_list, flags_model_list)
        if source_url in fetched_urls:
            return (csp_model_list, cms_model_list, live_model_list, parse_model_list,
                    doh_model_list, rules_model_list, ads_model_list, flags_model_list)
        fetched_urls.add(source_url)

        raw_data = self._load_subscribe_data(source_url, req_timeout)
        if raw_data is None:
            return (csp_model_list, cms_model_list, live_model_list, parse_model_list,
                    doh_model_list, rules_model_list, ads_model_list, flags_model_list)

        try:
            base_dir = get_url_dir(source_url)
            process_relative_path(raw_data, base_dir)
            sc, sm, lv, pa, dh, ru, ad, fl = self._parse_dict_content(raw_data, base_dir)
            csp_model_list.extend(sc)
            cms_model_list.extend(sm)
            live_model_list.extend(lv)
            parse_model_list.extend(pa)
            doh_model_list.extend(dh)
            rules_model_list.extend(ru)
            ads_model_list.extend(ad)
            flags_model_list.extend(fl)

            # 递归嵌套 subs / urls，子订阅继续单线程递归
            for sub in raw_data.get("subs", []):
                if isinstance(sub, str) and sub.strip():
                    sub_ret = self._parse_one_subscribe(sub.strip(), fetched_urls, depth + 1, req_timeout)
                    sc, sm, lv, pa, dh, ru, ad, fl = sub_ret
                    csp_model_list.extend(sc)
                    cms_model_list.extend(sm)
                    live_model_list.extend(lv)
                    parse_model_list.extend(pa)
                    doh_model_list.extend(dh)
                    rules_model_list.extend(ru)
                    ads_model_list.extend(ad)
                    flags_model_list.extend(fl)
            for uitem in raw_data.get("urls", []):
                if isinstance(uitem, dict) and "url" in uitem:
                    sub_u = uitem.get("url", "").strip()
                    if sub_u:
                        sub_ret = self._parse_one_subscribe(sub_u, fetched_urls, depth + 1, req_timeout)
                        sc, sm, lv, pa, dh, ru, ad, fl = sub_ret  # ← ru 与返回元组第 6 位 rules 对应
                        csp_model_list.extend(sc)
                        cms_model_list.extend(sm)
                        live_model_list.extend(lv)
                        parse_model_list.extend(pa)
                        doh_model_list.extend(dh)
                        rules_model_list.extend(ru)
                        ads_model_list.extend(ad)
                        flags_model_list.extend(fl)
        except Exception as e:
            log_warn(f"❌订阅解析异常 {source_url}: {str(e)}")

        return (csp_model_list, cms_model_list, live_model_list, parse_model_list,
                doh_model_list, rules_model_list, ads_model_list, flags_model_list)

    def _parse_dict_content(self, raw_data: dict, base_dir: str):
        """公共内部函数：解析一份已加载完成的 tvbox dict 对象，返回各 model 列表。"""
        csp_model_list: List[CspSite] = []
        cms_model_list: List[CmsSite] = []
        live_model_list: List[LiveItem] = []
        parse_model_list: List[ParseItem] = []
        doh_model_list: List[DohItem] = []
        rules_model_list: List[RulesItem] = []
        ads_model_list: List[AdsItem] = []
        flags_model_list: List[FlagsItem] = []
        source_top_spider = raw_data.get("spider")

        if isinstance(source_top_spider, str):
            temp_dict = {"tmp": source_top_spider}
            process_relative_path(temp_dict, base_dir)
            source_top_spider = temp_dict["tmp"]
            raw_data["spider"] = source_top_spider

        sites_list = raw_data.get("sites", [])
        for origin in sites_list:
            if not isinstance(origin, dict):
                continue
            sit = normalize_site_item(dict(origin))
            key = sit.get("key", "")
            if not key or not isinstance(key, str):
                log_warn(f"🗑本条站点缺失合法key，跳过")
                continue
            api = sit.get("api", "")
            jar = sit.get("jar")
            ext_raw = sit.get("ext")

            # ========== jar字段相对路径补齐（原有代码不动） ==========
            if isinstance(jar, str):
                temp_dict = {"tmp": jar}
                process_relative_path(temp_dict, base_dir)
                jar = temp_dict["tmp"]
                sit["jar"] = jar

            # ========== type=3 外部py/js脚本爬虫：api相对路径补全 ==========
            site_type_raw = sit.get("type", 1)
            try:
                st = int(site_type_raw)
            except (ValueError, TypeError):
                st = 1
            is_js_spider = False
            if st == 3 and isinstance(api, str):
                api_strip = api.strip().lower()
                if api_strip.endswith(".py") or api_strip.endswith(".js"):
                    temp_api = {"tmp": api}
                    process_relative_path(temp_api, base_dir)
                    sit["api"] = temp_api["tmp"]
                    api = sit["api"]
                    # 标记：当前是js爬虫（api后缀js）
                    is_js_spider = api_strip.endswith(".js")

            # =====================【更新】JS爬虫 ext单链接补全 =====================
            # 仅 type=3 + api是js爬虫，ext为单个链接，不是多逗号分割
            if is_js_spider and isinstance(ext_raw, str) and ext_raw.strip():
                tmp_obj = {"tmp": ext_raw.strip()}
                process_relative_path(tmp_obj, base_dir)
                sit["ext"] = tmp_obj["tmp"]
            # ======================================================================
            if api.startswith("csp") and not jar:
                if isinstance(source_top_spider, str) and source_top_spider.strip():
                    sit["jar"] = source_top_spider.strip()
                    jar = sit["jar"]
                    if isinstance(jar, str):
                        temp_dict = {"tmp": jar}
                        process_relative_path(temp_dict, base_dir)
                        sit["jar"] = temp_dict["tmp"]
            if api.startswith("csp") and not jar:
                log_warn(f"🗑CSP站点jar为空(源+顶层spider均无jar)，剔除站点 key={key}")
                continue
            model_obj = self._parse_sub_site_dict_to_model(sit)
            if model_obj is None:
                continue
            if isinstance(model_obj, CspSite):
                csp_model_list.append(model_obj)
            elif isinstance(model_obj, CmsSite):
                cms_model_list.append(model_obj)

        parses = raw_data.get("parses", [])
        for p in parses:
            if not isinstance(p, dict):
                continue
            if p.get("type") == 4:
                continue
            item = normalize_simple_dict(p)
            parse_model_list.append(self._parse_parse_dict_to_model(item))

        lives = raw_data.get("lives", [])
        for live in lives:
            if not isinstance(live, dict):
                continue
            li = normalize_live_item(dict(live))
            live_model_list.append(self._parse_live_dict_to_model(li))

        for s in raw_data.get("ads", []):
            s = str(s).strip()
            if s:
                ads_model_list.append(self._parse_ads_str_to_model(s))
        for s in raw_data.get("flags", []):
            s = str(s).strip()
            if s:
                flags_model_list.append(self._parse_flags_str_to_model(s))
        for obj in raw_data.get("rules", []):
            obj_n = normalize_simple_dict(obj)
            rules_model_list.append(self._parse_rules_dict_to_model(obj_n))
        for obj in raw_data.get("doh", []):
            obj_n = normalize_simple_dict(obj)
            doh_model_list.append(self._parse_doh_dict_to_model(obj_n))
        return (csp_model_list, cms_model_list, live_model_list, parse_model_list,
                doh_model_list, rules_model_list, ads_model_list, flags_model_list)

    def _worker_single_sub(self, sub_url: str) -> SubRawResult:
        """线程池 worker：处理单个顶层订阅源。"""
        log_info(f"👉 处理订阅源：{sub_url}")
        fetched_urls: Set[str] = set()
        ret = self._parse_one_subscribe(
            source_url=sub_url,
            fetched_urls=fetched_urls,
            depth=0,
            req_timeout=self.request_timeout,
        )
        time.sleep(self.request_delay)
        csp_list, cms_list, live_list, parse_list, doh_list, rules_list, ads_list, flags_list = ret
        return SubRawResult(
            csp_sites=csp_list,
            cms_sites=cms_list,
            lives=live_list,
            parses=parse_list,
            doh=doh_list,
            rules=rules_list,
            ads=ads_list,
            flags=flags_list,
        )

    def crawl(self) -> List[SubRawResult]:
        """入口：并发遍历 subscribe_url_list，每个 url 产出一个 SubRawResult。"""
        result_list: List[SubRawResult] = []
        url_total = len(self.subscribe_url_list)
        log_info(f"订阅源爬虫启动，共 {url_total} 个订阅链接，max_workers={self.max_workers}")

        with ThreadPoolExecutor(max_workers=self.max_workers) as executor:
            future_map = {executor.submit(self._worker_single_sub, url): url for url in self.subscribe_url_list}
            for fut in as_completed(future_map):
                try:
                    result_list.append(fut.result())
                except Exception as e:
                    url = future_map[fut]
                    log_warn(f"订阅源任务异常 url={url} err={str(e)}")

        log_info(f"订阅源爬虫结束，获取 {len(result_list)} 个订阅源原始数据")
        if self.source_cache:
            self.source_cache.save()
        return result_list
