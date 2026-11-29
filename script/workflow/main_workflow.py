"""
main_workflow.py
【编排层】once 完整工作流，只调用 service 层对外 Manager 接口，不实现底层业务
全部数据流转使用 model 数据类实例，禁止裸 dict
返回 WorkflowRunResult，用于 gold-master 基线回归对比
涉黄检测已下沉到 CmsProbe（复用 list 接口文本打标），本层不再注册 AVFilter
"""
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Any
from script.config.settings import AppSettings
from script.service.crawler import (
    CrawlerManager, GithubCrawler, SubSourceCrawler, SubRawResult,
)
from script.service.filter import (FilterManager, BlacklistFilter, ParseBlacklistFilter,
                                   DedupFilter, SiteClassFilter)
from script.service.probe import (ProbeManager, UrlProbe, CmsProbe, ParseProbe,
                                  LiveProbe, ScriptProbe, JarProbe, VideoProbe,
                                  FourKProbe, T4Probe, score)
from script.service.probe.official_parser import OfficialParserResolver
from script.service.probe import download_helper
from script.service.probe.probe_cache import ProbeCache
from script.service.export import ExportManager, TvBoxExporter, MoonTvExporter, AvExporter
from script.model.site_model import CspSite, CmsSite
from script.model.live_model import LiveItem
from script.model.parse_model import ParseItem
from script.model.extra_model import AdsItem, RulesItem, DohItem, FlagsItem
from script.utils.log_helper import log_info, log_warn
from script.utils.browser_sniffer import get_browser_sniffer
import os


@dataclass
class WorkflowRunResult:
    """工作流统计结果对象，用于 gold-master 对比校验。"""
    # 爬虫原始
    raw_cms_count: int = 0
    raw_csp_count: int = 0
    raw_parse_count: int = 0
    raw_live_count: int = 0
    raw_ad_count: int = 0
    raw_flag_count: int = 0
    raw_doh_count: int = 0
    raw_rule_count: int = 0
    # filter 之后
    filtered_cms_count: int = 0
    filtered_csp_count: int = 0
    filtered_parse_count: int = 0
    filtered_live_count: int = 0
    filtered_ad_count: int = 0
    filtered_flag_count: int = 0
    filtered_doh_count: int = 0
    filtered_rule_count: int = 0
    # probe 探测之后
    probed_cms_count: int = 0
    probed_csp_count: int = 0
    # 输出目录
    output_dir: str = ""
    # 全局附加模型块(lives/parses/doh/rules/ads/flags)
    global_blocks: Dict[str, Any] = field(default_factory=dict)


def _resolve_cms_official_pages(sites: List[CmsSite], resolver,
                                timeout: float = 6.0) -> None:
    """ParseProbe 完成后，对 CMS 已拿到的官方播放页补一次真实地址解析。

    CmsProbe 在 ParseProbe 之前跑（为了给 ParseProbe 提供 CMS 样本），此时还没有
    probed_parses；解析完后再统一回填，避免重新抓一遍 CMS 接口。
    """
    if resolver is None or not getattr(resolver, "available", False):
        return
    for site in sites or []:
        extra = getattr(site, "additional", None) or {}
        if not isinstance(extra, dict) or extra.get("play_mode") == "official_parser":
            continue
        page = ""
        for key in ("play_page_url", "play_url", "sniff_url"):
            value = extra.get(key)
            if (isinstance(value, str) and value
                    and score.classify_play_kind(value) == "html"
                    and resolver.platform_for(value)):
                page = value
                break
        if not page:
            for line in (extra.get("play_lines") or [])[:4]:
                value = line.get("url") if isinstance(line, dict) else ""
                if (isinstance(value, str) and value
                        and score.classify_play_kind(value) == "html"
                        and resolver.platform_for(value)):
                    page = value
                    break
        if not page:
            continue
        got = resolver.resolve(page, timeout=min(8.0, float(timeout)))
        if not got.get("ok") or not got.get("url"):
            extra.setdefault("parser_status", got.get("reason", ""))
            continue
        extra["play_page_url"] = page
        extra["play_url"] = got["url"]
        extra["play_kind"] = score.classify_play_kind(got["url"])
        extra["media_direct"] = score.kind_measurable(extra["play_kind"])
        extra["play_mode"] = "official_parser"
        extra["play_parser"] = got.get("parser", "")


def run_once(app_settings: AppSettings) -> WorkflowRunResult:
    """
    once 模式完整链路编排：crawler → filter → probe → export
    职责：组装参数、调用 service manager、统计计数、组装全局模型块。
    """
    wr = WorkflowRunResult()
    output_dir = Path(app_settings.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    wr.output_dir = str(output_dir.absolute())
    probe_cache = ProbeCache(
        output_dir / "cache" / "probe_cache.json",
        ttl_hours=app_settings.probe_cache_ttl_hours,
        max_age_hours=app_settings.probe_cache_max_age_hours,
        enabled=app_settings.enable_probe_cache,
    )

    log_info("========== [1] 爬虫阶段 ==========")
    cm = CrawlerManager()

    # GithubCrawler：直接读 AppSettings 属性
    if app_settings.open_github_source:
        gh_crawler = GithubCrawler(
            keyword_list=app_settings.github_search_query_list,
            github_token=app_settings.github_token,
            page_size=app_settings.github_search_per_page,
            max_page=app_settings.github_page_max,
            request_delay=1.2,
            proxy_prefix=app_settings.script_probe_github_proxy,
            workers=max(4, int(app_settings.thread_pool or 8)),
        )
        cm.register(gh_crawler)

    # 订阅源 url 列表读取
    subscribe_url_list: List[str] = []
    if app_settings.open_tvbox_subscribe:
        if os.path.exists(app_settings.subscribe_txt_path):
            with open(app_settings.subscribe_txt_path, "r", encoding="utf-8") as f:
                for line in f:
                    ln = line.strip()
                    if ln and not ln.startswith("#"):
                        subscribe_url_list.append(ln)
            log_info(f"📖读取订阅源文件 {app_settings.subscribe_txt_path}，有效订阅链接数量: {len(subscribe_url_list)}")
        else:
            log_warn(f"⚠订阅源文件不存在 {app_settings.subscribe_txt_path}")

    sub_crawler = SubSourceCrawler(
        subscribe_url_list=subscribe_url_list,
        request_timeout=15,
        request_delay=0.8,
        max_workers=app_settings.thread_pool,
    )
    if subscribe_url_list:
        cm.register(sub_crawler)

    crawl_ret = cm.run_all()
    github_cms_list: List[CmsSite] = crawl_ret.get("GithubCrawler", [])
    sub_raw_result_list: List[SubRawResult] = crawl_ret.get("SubSourceCrawler", [])

    sub_csp_list: List[CspSite] = []
    sub_cms_list: List[CmsSite] = []
    all_lives: List[LiveItem] = []
    all_parses: List[ParseItem] = []
    all_doh: List[DohItem] = []
    all_rules: List[RulesItem] = []
    all_ads: List[AdsItem] = []
    all_flags: List[FlagsItem] = []

    for sub_res in sub_raw_result_list:
        sub_csp_list.extend(sub_res.csp_sites)
        sub_cms_list.extend(sub_res.cms_sites)
        all_lives.extend(sub_res.lives)
        all_parses.extend(sub_res.parses)
        all_doh.extend(sub_res.doh)
        all_rules.extend(sub_res.rules)
        all_ads.extend(sub_res.ads)
        all_flags.extend(sub_res.flags)

    raw_all_cms: List[CmsSite] = github_cms_list + sub_cms_list
    raw_all_csp: List[CspSite] = sub_csp_list
    crawled_cms_count, crawled_csp_count = len(raw_all_cms), len(raw_all_csp)
    # 探测缓存：本轮没有的站点沿用旧结果；超过 TTL 的旧站点插入本轮重新探测
    raw_all_csp, raw_all_cms, cache_reuse_csp, cache_reuse_cms = probe_cache.split(
        raw_all_csp, raw_all_cms)
    if cache_reuse_csp or cache_reuse_cms:
        log_info(f"探测缓存沿用：csp={len(cache_reuse_csp)} cms={len(cache_reuse_cms)}（不再重复请求）")

    wr.raw_cms_count = crawled_cms_count
    wr.raw_csp_count = crawled_csp_count
    wr.raw_live_count = len(all_lives)
    wr.raw_parse_count = len(all_parses)
    wr.raw_doh_count = len(all_doh)
    wr.raw_rule_count = len(all_rules)
    wr.raw_ad_count = len(all_ads)
    wr.raw_flag_count = len(all_flags)

    global_blocks = {
        "lives": all_lives,
        "parses": all_parses,
        "doh": all_doh,
        "rules": all_rules,
        "ads": all_ads,
        "flags": all_flags,
    }
    wr.global_blocks = global_blocks
    log_info(f"爬虫原始统计：cms={wr.raw_cms_count}, csp={wr.raw_csp_count}, lives={wr.raw_live_count}, "
             f"parses={wr.raw_parse_count}, doh={wr.raw_doh_count}, rules={wr.raw_rule_count}, "
             f"ads={wr.raw_ad_count}, flags={wr.raw_flag_count}")

    # ========== 2. Filter 过滤层：FilterManager ==========
    log_info("========== [2] Filter过滤阶段 ==========")
    fm = FilterManager()
    fm.register(BlacklistFilter(black_set=app_settings.blacklist_set))
    fm.register(DedupFilter())    
    fm.register(SiteClassFilter(siteclass_file_path=app_settings.siteclass_txt_path))

    filtered_cms: List[CmsSite] = fm.run(raw_all_cms)
    filtered_csp: List[CspSite] = fm.run(raw_all_csp)
    filtered_lives: List[LiveItem] = fm.run(all_lives)
    filtered_ads: List[AdsItem] = fm.run(all_ads)
    filtered_flags: List[FlagsItem] = fm.run(all_flags)
    filtered_rules: List[RulesItem] = fm.run(all_rules)
    filtered_doh: List[DohItem] = fm.run(all_doh)

    # parses 使用独立过滤链：爬取完成后先过黑名单，再去重；与站点过滤分层一致。
    parse_fm = FilterManager()
    parse_fm.register(ParseBlacklistFilter(black_set=app_settings.blacklist_set))
    parse_fm.register(DedupFilter())
    filtered_parses: List[ParseItem] = parse_fm.run(all_parses)
    # 缓存复用的站点也要过一遍过滤（黑名单/去重/站点分类不能因为“来自缓存”就绕过）
    reused_csp: List[CspSite] = fm.run(cache_reuse_csp) if cache_reuse_csp else []
    reused_cms: List[CmsSite] = fm.run(cache_reuse_cms) if cache_reuse_cms else []

    wr.filtered_cms_count = len(filtered_cms)
    wr.filtered_csp_count = len(filtered_csp)
    wr.filtered_live_count = len(filtered_lives)
    wr.filtered_parse_count = len(filtered_parses)
    wr.filtered_ad_count = len(filtered_ads)
    wr.filtered_flag_count = len(filtered_flags)
    wr.filtered_rule_count = len(filtered_rules)
    wr.filtered_doh_count = len(filtered_doh)
    log_info(f"Filter后统计：cms={wr.filtered_cms_count}, csp={wr.filtered_csp_count}, "
             f"lives={wr.filtered_live_count}, parses={wr.filtered_parse_count}, "
             f"doh={wr.filtered_doh_count}, rules={wr.filtered_rule_count}, "
             f"ads={wr.filtered_ad_count}, flags={wr.filtered_flag_count}")

    # ========== 3. Probe 探测测速层：ProbeManager ==========
    log_info("========== [3] Probe探测测速阶段 ==========")
    # 记录本轮实际要探测的 key：探测失败的站点会从缓存里删掉，防止下一轮又被复用复活
    probe_cache.begin(filtered_csp, filtered_cms)
    # 下载限流 / 镜像：GitHub raw 有每 IP 并发上限（503 Backend.max_conn reached），
    # 统一走 download_helper 限流+重试，配置项见 [spider_probe] download_host_limit / github_proxy
    download_helper.configure(
        proxy_prefix=app_settings.script_probe_github_proxy,
        raw_host_limit=app_settings.download_host_limit,
    )
    pm = ProbeManager()
    browser = get_browser_sniffer(
        enabled=app_settings.browser_sniff,
        workers=app_settings.browser_sniff_workers,
        timeout=app_settings.browser_sniff_timeout,
    )
    # 官方平台播放页解析器：按 parses.ext.flag 匹配平台，供脚本源/CMS 播放页复用。
    # 先用过滤后的完整 parses；ParseProbe 跑完后替换为有状态的有效解析器列表。
    parser_resolver = OfficialParserResolver(
        filtered_parses,
        timeout=app_settings.PARSE_TEST_TIMEOUT,
        browser_sniffer=browser,
        browser_timeout=app_settings.browser_sniff_timeout,
    )
    pm.register("csp", UrlProbe(timeout=app_settings.DOMAIN_PING_TIMEOUT,
                               workers=app_settings.csp_thread_pool))
    pm.register("jar", JarProbe(
        timeout=app_settings.DOMAIN_PING_TIMEOUT,
        workers=app_settings.thread_pool,
        enable_jar=app_settings.script_probe_enable_jar,
    ))
    pm.register("cms", CmsProbe(
        timeout=app_settings.CMS_API_TIMEOUT,
        ffprobe_timeout=app_settings.FFPROBE_RUN_TIMEOUT,
        sample_count=app_settings.ffprobe_min_samples,
        thread_pool=app_settings.thread_pool,
        speed_min_ratio=app_settings.speed_min_ratio,
        speed_min_kbps=app_settings.speed_min_kbps,
        do_search=app_settings.cms_search,
        window_seconds=app_settings.ffprobe_window,
        open_speed_test=app_settings.open_speed_test,
        av_category_keywords=app_settings.av_category_keywords,
    ))
    pm.register("script_probe", ScriptProbe(
        exec_timeout=app_settings.script_probe_timeout,
        workers=app_settings.thread_pool,
        do_search=app_settings.script_probe_search,
        enable_py=app_settings.script_probe_enable_py,
        enable_js=app_settings.script_probe_enable_js,
        parser_resolver=parser_resolver,
    ))
    parse_probe = ParseProbe(
        timeout=app_settings.PARSE_TEST_TIMEOUT,
        workers=app_settings.parse_thread_pool,
        config_dir=app_settings.config_dir,
        samples_path=app_settings.parse_samples_file,
        keep_unverified=app_settings.parse_keep_unverified,
        strict=app_settings.parse_strict,
        browser_sniffer=browser,
        browser_timeout=app_settings.browser_sniff_timeout,
    )
    pm.register("parse", parse_probe)
    pm.register("live", LiveProbe(live_check_timeout=app_settings.LIVE_CHECK_TIMEOUT,
                                  workers=app_settings.live_thread_pool))
    # 第二层补充：T4 站点 remote / direct / page 分类 + remote 深测（只打标）
    pm.register("t4", T4Probe(
        timeout=app_settings.CMS_API_TIMEOUT,
        workers=app_settings.video_thread_pool,
        do_search=app_settings.cms_search,
        extra_search_words=(app_settings.k4_test_titles if app_settings.k4_title_probe else []),
        sniff=app_settings.video_sniff,
        browser_sniffer=browser,
        browser_timeout=app_settings.browser_sniff_timeout,
        parser_resolver=parser_resolver,
    ))
    # 第三层：视频直链测速（统一开关，只打标不剔除）
    pm.register("video", VideoProbe(
        ffprobe_timeout=app_settings.FFPROBE_RUN_TIMEOUT,
        window_seconds=app_settings.ffprobe_window,
        min_samples=app_settings.ffprobe_min_samples,
        thread_pool=app_settings.video_thread_pool,
        open_speed_test=app_settings.open_speed_test,
        speed_min_kbps=app_settings.speed_min_kbps,
        speed_min_ratio=app_settings.speed_min_ratio,
        sample_limit=app_settings.video_sample_limit,
        max_attempts=app_settings.video_max_attempts,
        sniff=app_settings.video_sniff,
        only_cms=app_settings.video_only_cms,
        browser_sniffer=browser,
        browser_timeout=app_settings.browser_sniff_timeout,
        parser_resolver=parser_resolver,
    ))
    # 4K 线路探测（仅 probe_level>=700）
    pm.register("4k", FourKProbe(
        thread_pool=app_settings.k4_thread_pool,
        timeout=app_settings.k4_timeout,
        min_width=app_settings.k4_min_width,
        sniff=app_settings.video_sniff,
        browser_sniffer=browser,
        browser_timeout=app_settings.browser_sniff_timeout,
        enable=app_settings.enable_4k_probe,
        max_lines=app_settings.k4_max_lines,
        sample_limit=app_settings.k4_sample_limit,
        parser_resolver=parser_resolver,
        title_probe=app_settings.k4_title_probe,
        title_list=app_settings.k4_test_titles,
        title_recent_years=app_settings.k4_title_recent_years,
        title_max=app_settings.k4_title_max,
        title_max_lines=app_settings.k4_title_max_lines,
        title_timeout=app_settings.k4_title_timeout,
        site_timeout=app_settings.k4_site_timeout,
        phase_timeout=app_settings.k4_phase_timeout,
        episodes_per_line=app_settings.k4_episodes_per_line,
        exclude_cms=app_settings.k4_exclude_cms,
        line_exclude_keywords=app_settings.k4_line_exclude_keywords,
    ))

    # 3.1 连通性粗筛：UrlProbe（api / jar / ext 可达性 + 延迟）
    csp_ret: List[CspSite] = pm.run_all({"csp": filtered_csp})["csp"]

    # 3.2 jar 结构校验：下载 + zip/dex/类名，通过后落盘 output/spider/jar
    jar_ret: List[CspSite] = pm.run_all({"jar": csp_ret})["jar"]

    # 3.3 CMS 深测先跑：解析器的官方样本仍优先，这里只收集“域名恰好是官方平台”的播放页作补充
    cms_ret: List[CmsSite] = pm.run_all({"cms": filtered_cms})["cms"]
    cms_samples: List[str] = []
    for site in cms_ret:
        extra = getattr(site, "additional", None) or {}
        for key in ("play_page_url", "play_url", "sniff_url"):
            value = extra.get(key)
            if isinstance(value, str) and value.lower().startswith(("http://", "https://")):
                cms_samples.append(value)
        for line in (extra.get("play_lines") or [])[:4]:
            value = line.get("url") if isinstance(line, dict) else ""
            if isinstance(value, str) and value.lower().startswith(("http://", "https://")):
                cms_samples.append(value)
    parse_probe.set_cms_samples(list(dict.fromkeys(cms_samples)))

    # 3.4 解析器优先真测活：先用 parse_samples + CMS 样本确认哪些解析器可用。
    # 解析器必须在脚本站点之前完成，这样 ScriptProbe 的官方页解析才能用 probed_parses。
    pre_ret = pm.run_all({"parse": filtered_parses, "live": filtered_lives},
                         parallel=app_settings.probe_parallel)
    probed_parses: List[ParseItem] = pre_ret["parse"]
    probed_lives: List[LiveItem] = pre_ret["live"]

    # 3.5 只把 alive 解析器交给 resolver；若本轮没有 alive，保留 unverified/blocked 作为兜底。
    confirmed_parses = [
        p for p in probed_parses
        if str((getattr(p, "additional", {}) or {}).get("parse_status")
               or getattr(p, "status", "") or "").lower() == "alive"
    ]
    parser_resolver.set_parsers(confirmed_parses or probed_parses)

    # 3.6 脚本真测活（py/js）：此时 resolver 已经是本轮确认过的解析器。
    probed_csp: List[CspSite] = pm.run_all({"script_probe": jar_ret})["script_probe"]
    probed_cms: List[CmsSite] = cms_ret
    # CMS 在 parse 前跑，只用于采集样本；这里再用确认后的 resolver 回填官方页真实地址。
    _resolve_cms_official_pages(probed_cms, parser_resolver,
                                timeout=app_settings.PARSE_TEST_TIMEOUT)

    wr.probed_cms_count = len(probed_cms)
    wr.probed_csp_count = len(probed_csp)

    # 3.7 T4 站点分类深测（remote / direct / page），只写 additional 标记
    def _uniq_sites(lst):
        seen, out = set(), []
        for s in lst:
            if id(s) in seen:
                continue
            seen.add(id(s))
            out.append(s)
        return out

    all_deep_sites = _uniq_sites(list(probed_csp) + list(probed_cms))
    t4_sites = [s for s in all_deep_sites if getattr(s, "type", 0) == 4]
    if t4_sites:
        pm.run_all({"t4": t4_sites})

    # 3.8 第三层视频直链测速 + 4K 线路探测：只写 additional 标记，不增删站点
    if all_deep_sites:
        pm.run_all({"video": all_deep_sites})
        pm.run_all({"4k": all_deep_sites})
    # 探测结果入库：本轮探测到的站点覆盖缓存（时间戳更新）；缓存复用的站点保持旧时间戳，到期后自动重测
    probe_cache.absorb(probed_csp, probed_cms)
    probed_csp = list(probed_csp) + list(reused_csp)
    probed_cms = list(probed_cms) + list(reused_cms)
    probe_cache.save()
    log_info(probe_cache.summary())
    wr.probed_cms_count = len(probed_cms)
    wr.probed_csp_count = len(probed_csp)
    # 探测完成后的 parses/lives 回写全局块
    global_blocks["lives"] = probed_lives
    global_blocks["parses"] = probed_parses
    log_info(f"Probe探测后统计：cms={wr.probed_cms_count}, csp={wr.probed_csp_count}, "
             f"lives={len(probed_lives)}, parses={len(probed_parses)}")

    # ========== 4. Export 导出层：ExportManager ==========
    log_info("========== [4] Export导出阶段 ==========")
    em = ExportManager()
    em.register(TvBoxExporter())
    em.register(MoonTvExporter())
    em.register(AvExporter())


    export_payload = {
        "csp": probed_csp,
        "cms": probed_cms,
        "parses": probed_parses,
        "lives": probed_lives,
        "ads": filtered_ads,
        "rules": filtered_rules,
        "doh": filtered_doh,
        "flags": filtered_flags,
        "setting": {
            "export_json_path": app_settings.export_json_path,
            "config_dir": app_settings.config_dir,
            "alias_txt_path": app_settings.alias_txt_path,
            "alias_add_type_suffix": app_settings.alias_add_type_suffix,
            "av_category_keywords": app_settings.av_category_keywords,
        },
    }
    em.run(export_payload, output_dir=str(output_dir))

    log_info("========== once模式全流程执行完成 ==========")
    return wr
