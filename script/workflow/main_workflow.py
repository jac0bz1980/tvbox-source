"""
main_workflow.py
【编排层】once 完整工作流，只调用 service 层对外 Manager 接口，不实现底层业务
全部数据流转使用 model 数据类实例，禁止裸 dict
返回 WorkflowRunResult，用于 gold-master 基线回归对比
涉黄检测已下沉到 CmsProbe（复用 list 接口文本打标），本层不再注册 AVFilter
"""
import functools
import threading
import time
from concurrent.futures import ThreadPoolExecutor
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
from script.service.probe.official_parser import (OfficialParserResolver,
                                                  declared_platform_parsers)
from script.service.probe import download_helper
from script.service.probe.probe_cache import ProbeCache
from script.service.probe.sample_hub import get_hub
from script.service.stage_budget import StageBudget
from script.service.export import ExportManager, TvBoxExporter, MoonTvExporter
from script.model.site_model import CspSite, CmsSite
from script.model.live_model import LiveItem
from script.model.parse_model import ParseItem
from script.model.extra_model import AdsItem, RulesItem, DohItem, FlagsItem
from script.utils.log_helper import log_info, log_warn, log_error
from script.utils.dedup_identity import dedupe_models, reset_stats, summary_lines as dedup_summary_lines
from script.utils.browser_sniffer import get_browser_sniffer
from script.service.probe import sample_health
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
    todo = [s for s in (sites or []) if isinstance(getattr(s, "additional", None), dict)]
    done = 0
    lock = threading.Lock()

    def _one(site) -> None:
        nonlocal done
        try:
            extra = getattr(site, "additional", None) or {}
            if not isinstance(extra, dict) or extra.get("play_mode") == "official_parser":
                return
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
                return
            got = resolver.resolve(page, timeout=min(8.0, float(timeout)))
            if not got.get("ok") or not got.get("url"):
                extra.setdefault("parser_status", got.get("reason", ""))
                return
            extra["play_page_url"] = page
            extra["play_url"] = got["url"]
            extra["play_kind"] = score.classify_play_kind(got["url"])
            extra["media_direct"] = score.kind_measurable(extra["play_kind"])
            extra["play_mode"] = "official_parser"
            extra["play_parser"] = got.get("parser", "")
        except Exception:  # noqa: BLE001
            pass
        finally:
            with lock:
                done += 1

    # 逐站串行 resolve 是纯等待；每站只写自己的 additional，互不冲突，可并发
    with ThreadPoolExecutor(max_workers=max(1, min(8, len(todo)))) as ex:
        list(ex.map(_one, todo))


def _uniq_sites(sites: List[Any]) -> List[Any]:
    """按对象身份去重，避免同一 site 被 repeated append 后重复测速/4K。"""
    seen, out = set(), []
    for site in sites:
        if id(site) in seen:
            continue
        seen.add(id(site))
        out.append(site)
    return out


def _format_elapsed(seconds: float) -> str:
    """把秒数格式化为便于阅读的运行时长。"""
    seconds = max(0.0, float(seconds))
    if seconds < 60:
        return f"{seconds:.1f} 秒"
    minutes, sec = divmod(int(seconds), 60)
    hours, minute = divmod(minutes, 60)
    if hours:
        return f"{seconds:.1f} 秒（{hours} 小时 {minute} 分 {sec} 秒）"
    return f"{seconds:.1f} 秒（{minute} 分 {sec} 秒）"


def _log_run_duration(func):
    """记录单次 run_once 的总耗时；正常、异常退出都会输出。"""
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        started_at = time.perf_counter()
        try:
            return func(*args, **kwargs)
        finally:
            elapsed = time.perf_counter() - started_at
            log_info(f"========== 本次运行结束，总耗时 {_format_elapsed(elapsed)} ==========")
    return wrapper


@_log_run_duration
def run_once(app_settings: AppSettings) -> WorkflowRunResult:
    """
    once 模式完整链路编排：crawler → filter → probe → export
    职责：组装参数、调用 service manager、统计计数、组装全局模型块。
    """
    wr = WorkflowRunResult()
    # 集合身份去重统计从零开始（每次运行一份，导出结束后统一打印）
    reset_stats()
    output_dir = Path(app_settings.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    wr.output_dir = str(output_dir.absolute())
    # 样本共享中心 + IO/CPU 并发分离（第五十一批）：一次运行内同 URL 的嗅探/测速/4K 元数据/接口
    # 结果只做一次；IO 槽与 CPU 槽分开配额度，避免慢 HTTP 与 ffprobe 互抢并发。
    hub = get_hub(enabled=app_settings.sample_share,
                  ttl_minutes=app_settings.sample_share_ttl_minutes)
    hub.configure_concurrency(
        io_limit=app_settings.io_thread_pool or app_settings.thread_pool,
        cpu_limit=app_settings.cpu_thread_pool or app_settings.thread_pool,
    )
    # 阶段预算与历史收益（可选）：默认关闭，开启后按 [budget] 限额并记录各阶段 ROI
    budget = StageBudget(
        path=str(output_dir / "cache" / "stage_stats.json"),
        enabled=app_settings.budget_enabled,
        total_minutes=app_settings.budget_total_minutes,
        stage_minutes={
            "script_probe": app_settings.budget_script_minutes,
            "video": app_settings.budget_video_minutes,
            "4k": app_settings.budget_4k_minutes,
        },
        history=app_settings.budget_history,
    )
    budget.start_run()
    if app_settings.budget_enabled:
        log_info("阶段预算：开启 "
                 f"总时长={app_settings.budget_total_minutes or '不限'}分钟 "
                 f"script={app_settings.budget_script_minutes or '不限'} "
                 f"video={app_settings.budget_video_minutes or '不限'} "
                 f"4k={app_settings.budget_4k_minutes or '不限'}")
    log_info(budget.summary())
    probe_cache = ProbeCache(
        output_dir / "cache" / "probe_cache.jsonl",
        ttl_hours=app_settings.probe_cache_ttl_hours,
        max_age_hours=app_settings.probe_cache_max_age_hours,
        enabled=app_settings.enable_probe_cache,
        same_site_ttl_hours=app_settings.probe_cache_same_site_ttl_hours,
        speed_ttl_hours=app_settings.probe_cache_speed_ttl_hours,
        k4_ttl_hours=app_settings.probe_cache_k4_ttl_hours,
        video_only_cms=app_settings.video_only_cms,
        negative_permanent_hours=app_settings.probe_negative_perm_hours,
        negative_backoff_hours=app_settings.probe_negative_backoff_hours,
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
        source_cache_path=app_settings.source_cache_path,
        source_cache_ttl_hours=app_settings.source_cache_ttl_hours,
        source_cache_enabled=app_settings.enable_source_cache,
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
        channel=app_settings.browser_channel,
    )
    # 官方平台样本是固定旧播放页，1~2 周就会失效；失效后 type0 解析器一律停在
    # browser_no_media。开跑前先检查样本健康度，只在过期/校验失效时按预算刷新，
    # 失败就沿用旧样本，不阻塞主流程。
    try:
        sample_health.maybe_refresh_samples(app_settings, browser, budget_seconds=240.0)
    except Exception as exc:  # noqa: BLE001
        log_warn(f"样本健康检查失败，继续使用现有样本：{type(exc).__name__}: {exc}")
    # 官方平台播放页解析器：按 parses.ext.flag 匹配平台，供脚本源/CMS 播放页复用。
    # 先用过滤后的完整 parses；ParseProbe 跑完后替换为有状态的有效解析器列表。
    parser_resolver = OfficialParserResolver(
        filtered_parses,
        timeout=app_settings.PARSE_TEST_TIMEOUT,
        browser_sniffer=browser,
        browser_timeout=app_settings.browser_sniff_timeout,
    )
    pm.register("csp", UrlProbe(timeout=app_settings.DOMAIN_PING_TIMEOUT,
                               workers=app_settings.csp_thread_pool,
                               cache_path=str(output_dir / "cache" / "url_cache.jsonl")))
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
        shape_cache_path=str(output_dir / "cache" / "cms_shapes.json"),
        shape_memory=app_settings.cms_shape_memory,
    ))
    script_probe = ScriptProbe(
        exec_timeout=app_settings.script_probe_timeout,
        workers=app_settings.thread_pool,
        do_search=app_settings.script_probe_search,
        search_words=app_settings.script_probe_search_words,
        enable_py=app_settings.script_probe_enable_py,
        enable_js=app_settings.script_probe_enable_js,
        parser_resolver=parser_resolver,
        retry_on_timeout=app_settings.script_probe_retry_on_timeout,
        retry_timeout=app_settings.script_probe_retry_timeout,
        batch_size=app_settings.script_probe_batch_size,
        drpy2_fallback=app_settings.script_probe_drpy2_fallback,
        source_dedupe=app_settings.probe_source_dedupe,
    )
    pm.register("script_probe", script_probe)
    parse_probe = ParseProbe(
        timeout=app_settings.PARSE_TEST_TIMEOUT,
        workers=app_settings.parse_thread_pool,
        type0_workers=app_settings.parse_type0_workers,
        config_dir=app_settings.config_dir,
        samples_path=app_settings.parse_samples_file,
        keep_unverified=app_settings.parse_keep_unverified,
        strict=app_settings.parse_strict,
        browser_sniffer=browser,
        browser_timeout=app_settings.browser_sniff_timeout,
        audit_path=str(output_dir / "report" / "parses_audit.md"),
    )
    pm.register("parse", parse_probe)
    pm.register("live", LiveProbe(live_check_timeout=app_settings.LIVE_CHECK_TIMEOUT,
                                  workers=app_settings.live_thread_pool,
                                  deep=app_settings.live_deep,
                                  deep_samples=app_settings.live_deep_samples,
                                  deep_timeout=app_settings.live_deep_timeout,
                                  deep_max_bytes=app_settings.live_deep_max_bytes))
    # 第二层补充：T4 站点 remote / direct / page 分类 + remote 深测（只打标）
    pm.register("t4", T4Probe(
        timeout=app_settings.CMS_API_TIMEOUT,
        workers=app_settings.t4_thread_pool,
        do_search=app_settings.cms_search,
        extra_search_words=(app_settings.k4_test_titles if app_settings.k4_title_probe else []),
        sniff=app_settings.video_sniff,
        browser_sniffer=browser,
        browser_timeout=app_settings.browser_sniff_timeout,
        parser_resolver=parser_resolver,
    ))
    # 第三层：视频直链测速（统一开关，只打标不剔除）
    video_probe = VideoProbe(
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
    )
    pm.register("video", video_probe)
    # 4K 线路探测（仅 probe_level>=700）
    fourk_probe = FourKProbe(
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
        min_opened=app_settings.k4_min_opened,
        last_fallback=app_settings.k4_last_fallback,
        exclude_cms=app_settings.k4_exclude_cms,
        line_exclude_keywords=app_settings.k4_line_exclude_keywords,
        fair_rotation=app_settings.k4_fair_rotation,
        line_rotation=app_settings.k4_line_rotation,
        cursor_path=str(output_dir / "cache" / "k4_cursor.json"),
    )
    pm.register("4k", fourk_probe)

    # 3.1/3.2/3.3 三段互不依赖：CMS 深测与 csp→jar 链路并行。
    # csp 只需 filtered_csp，jar 只依赖 csp 结果，cms 完全不依赖两者；
    # 原来 cms 排在 UrlProbe 之后（40s 白等），现在挂在后台线程里跑，
    # 用 UrlProbe 的 90s 把 CMS 的 40s 完全遮住。
    cms_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="cms-probe")
    cms_future = cms_worker.submit(pm.run_all, {"cms": filtered_cms})
    csp_ret: List[CspSite] = pm.run_all({"csp": filtered_csp})["csp"]
    jar_ret: List[CspSite] = pm.run_all({"jar": csp_ret}, parallel=False)["jar"]
    try:
        cms_ret: List[CmsSite] = cms_future.result()["cms"]
    except Exception as exc:  # noqa: BLE001
        log_error(f"CMS 并行探测异常，保留原列表继续: {type(exc).__name__}: {str(exc)[:200]}")
        cms_ret = filtered_cms
    finally:
        cms_worker.shutdown(wait=False)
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

    # 3.5 只把已验证出流的解析器交给 resolver（alive=2 条不同媒体，verified_single=1 条）；
    # 若本轮没有一条验证出流，保留 unverified/gated/blocked 作为兜底。
    confirmed_parses = [
        p for p in probed_parses
        if str((getattr(p, "additional", {}) or {}).get("parse_status")
               or getattr(p, "status", "") or "").lower() in ("alive", "verified_single")
    ]
    # 官方平台（iqiyi/youku/mgtv/bili）的播放页必须靠 ext.flag 匹配解析器，而 confirmed
    # 里往往只有零星平台。补一层"声明型"解析器：只用于把官方页解析成直链，
    # 解析成功也只证明可解析，不升级可用性（见 ScriptProbe._mark 的 confirmed 判定）。
    declared_parses = declared_platform_parsers(filtered_parses)
    if declared_parses:
        log_info(f"[Workflow] 解析器池：confirmed={len(confirmed_parses)} "
                 f"声明型兜底={len(declared_parses)}（仅用于官方页解析）")
    parser_resolver.set_parsers(confirmed_parses or probed_parses, declared=declared_parses)

    # 3.6 脚本真测活（py/js）与 T4 分类深测互不依赖：T4 只处理 type=4，
    # ScriptProbe 只处理 jar_ret 里的 py/js；并行执行可省掉一整段串行等待。
    probed_cms: List[CmsSite] = cms_ret
    # CMS 在 parse 前跑，只用于采集样本；这里再用确认后的 resolver 回填官方页真实地址。
    # 回填只写 additional（play_url/play_mode），和 ScriptProbe 写的 CSP 对象不相交，
    # 因此与下一段 script_probe 并行，把这段最多 30s 的串行等待藏进脚本探测里。
    # type=4 的 CMS 会被同批 T4Probe 写同一批 additional，留给 T4 之后单独回填。
    t4_sites = [s for s in probed_cms if getattr(s, "type", 0) == 4]
    _resolve_sites = [s for s in probed_cms if getattr(s, "type", 0) != 4]
    _resolve_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="cms-official")
    _resolve_future = _resolve_pool.submit(
        _resolve_cms_official_pages, _resolve_sites, parser_resolver,
        app_settings.PARSE_TEST_TIMEOUT)

    script_probe.set_deadline(budget.start_stage("script_probe"))
    if t4_sites:
        stage_ret = pm.run_all({"script_probe": jar_ret, "t4": t4_sites}, parallel=True)
        probed_csp: List[CspSite] = stage_ret["script_probe"]
    else:
        probed_csp = pm.run_all({"script_probe": jar_ret})["script_probe"]
    # 阶段收益：脚本阶段以 probe_level>=700 的真可用站计
    _script_ok = sum(1 for s in (probed_csp or [])
                     if int((getattr(s, "additional", None) or {}).get("probe_level") or 0) >= 700)
    budget.finish_stage("script_probe", useful=_script_ok)

    try:
        _resolve_future.result()
    except Exception as exc:  # noqa: BLE001
        log_warn(f"CMS 官方页并行回填失败（不影响主流程）：{type(exc).__name__}: {exc}")
    finally:
        _resolve_pool.shutdown(wait=False)
    if t4_sites:
        # T4 已经写完自己那批对象，这里补做官方页回填，语义与原来“先把全部 CMS 回填完再跑 T4”一致。
        _resolve_cms_official_pages(t4_sites, parser_resolver,
                                    timeout=app_settings.PARSE_TEST_TIMEOUT)

    wr.probed_cms_count = len(probed_cms)
    wr.probed_csp_count = len(probed_csp)

    # 3.7 第三层视频直链测速 + 4K 线路探测：只写 additional 标记，不增删站点。
    # 缓存复用站点默认不参与；但测速/4K 分层 TTL 到点后，只把这些站点补进对应层，
    # 不重新跑 ScriptProbe/CMS 核心深测。
    reused_sites = _uniq_sites(list(reused_csp) + list(reused_cms))
    speed_refresh = [
        s for s in reused_sites
        if (getattr(s, "additional", None) or {}).get("cache_need_speed")
    ]
    k4_refresh = [
        s for s in reused_sites
        if (getattr(s, "additional", None) or {}).get("cache_need_4k")
    ]
    speed_sites = _uniq_sites(list(probed_csp) + list(probed_cms) + speed_refresh)
    k4_sites = _uniq_sites(list(probed_csp) + list(probed_cms) + k4_refresh)

    # VideoProbe 默认只测 CMS，FourKProbe 默认排除 CMS/T4；两边目标不重叠时并行，
    # 任意一边配置成“全量”时退回串行，避免同一个站点被两个探针同时写 additional。
    def _video_target(site) -> bool:
        if not app_settings.video_only_cms:
            return True
        return str((getattr(site, "additional", None) or {}).get("probe_kind") or "") == "cms"

    def _k4_target(site) -> bool:
        if not app_settings.k4_exclude_cms:
            return True
        extra = getattr(site, "additional", None) or {}
        if str(extra.get("probe_kind") or "") == "cms":
            return False
        try:
            return int(getattr(site, "type", 0) or 0) != 1
        except (TypeError, ValueError):
            return True

    video_ids = {id(s) for s in speed_sites if _video_target(s)}
    k4_ids = {id(s) for s in k4_sites if _k4_target(s)}
    can_parallel = (
        app_settings.video_4k_parallel
        and bool(video_ids) and bool(k4_ids)
        and not (video_ids & k4_ids)
    )

    def _mark_stage_skipped(sites: List[Any], stage: str) -> int:
        """预算裁掉某阶段时，给目标站写跳过标记（不判死、不删站）。"""
        n = 0
        for site in sites:
            extra = getattr(site, "additional", None)
            if extra is None:
                continue
            if stage == "video" and not _video_target(site):
                continue
            if stage == "4k" and not _k4_target(site):
                continue
            if stage == "video":
                extra["speed_status"] = "budget_skipped"
                extra["video_ok"] = False
            else:
                extra["4k_status"] = "budget_skipped"
                extra["4k_verdict"] = "skipped"
                extra["is_4k"] = False
            extra["budget_skipped"] = True
            extra["budget_stage"] = stage
            n += 1
        return n

    # 阶段顺序按历史 ROI 排（有预算时）：先跑收益高的阶段，跑不完的尾部直接跳过。
    optional = ["video", "4k"]
    planned = budget.plan_optional(optional) if budget.enabled else optional
    if budget.enabled and set(planned) != set(optional):
        log_info(f"阶段预算：按历史收益排序={planned}，跳过={[s for s in optional if s not in planned]}")
    if "video" not in planned and speed_sites:
        n = _mark_stage_skipped(speed_sites, "video")
        log_info(f"阶段预算：视频测速整段跳过（{n} 站标 budget_skipped）")
        speed_sites = []
    if "4k" not in planned and k4_sites:
        n = _mark_stage_skipped(k4_sites, "4k")
        log_info(f"阶段预算：4K 整段跳过（{n} 站标 budget_skipped）")
        k4_sites = []

    video_useful = [0]
    k4_useful = [0]

    def _run_video() -> None:
        video_probe.set_deadline(budget.start_stage("video"))
        pm.run_all({"video": speed_sites})
        video_useful[0] = sum(
            1 for s in speed_sites
            if str((getattr(s, "additional", None) or {}).get("speed_status") or "") == "ok")
        budget.finish_stage("video", useful=video_useful[0])

    def _run_4k() -> None:
        fourk_probe.set_deadline(budget.start_stage("4k"))
        pm.run_all({"4k": k4_sites})
        k4_useful[0] = sum(
            1 for s in k4_sites
            if (getattr(s, "additional", None) or {}).get("is_4k") is True)
        budget.finish_stage("4k", useful=k4_useful[0])

    if can_parallel and set(planned) == set(optional):
        log_info(f"视频测速与 4K 目标不重叠，并行执行：video={len(video_ids)} 4k={len(k4_ids)}")
        video_probe.set_deadline(budget.start_stage("video"))
        fourk_probe.set_deadline(budget.start_stage("4k"))
        pm.run_all({"video": speed_sites, "4k": k4_sites}, parallel=True)
        video_useful[0] = sum(
            1 for s in speed_sites
            if str((getattr(s, "additional", None) or {}).get("speed_status") or "") == "ok")
        k4_useful[0] = sum(
            1 for s in k4_sites
            if (getattr(s, "additional", None) or {}).get("is_4k") is True)
        budget.finish_stage("video", useful=video_useful[0])
        budget.finish_stage("4k", useful=k4_useful[0])
    else:
        for stage in [s for s in budget.order(["video", "4k"]) if s in planned]:
            if stage == "video" and speed_sites:
                _run_video()
            elif stage == "4k" and k4_sites:
                _run_4k()
    budget.save()
    log_info(budget.summary())
    log_info(hub.summary())
    if speed_refresh or k4_refresh:
        log_info(f"缓存分层刷新：测速={len(speed_refresh)} 4K={len(k4_refresh)}")
    # 探测结果入库：本轮探测到的站点覆盖核心时间戳；分层刷新只更新时间戳，不动核心结果。
    probe_cache.absorb(probed_csp, probed_cms)
    probe_cache.absorb_layers(speed_refresh, "speed")
    probe_cache.absorb_layers(k4_refresh, "4k")
    # 本轮探测结果 + 缓存复用结果：合并前再按内容身份去重一次（评分高者保留），
    # 否则同一 key 会从“真探测”和“缓存复用”两条路各进一次
    merged_csp = dedupe_models(list(probed_csp) + list(reused_csp),
                               prefer="best", track=False)
    merged_cms = dedupe_models(list(probed_cms) + list(reused_cms),
                               prefer="best", track=False)
    if (len(merged_csp) != len(probed_csp) + len(reused_csp)
            or len(merged_cms) != len(probed_cms) + len(reused_cms)):
        log_info(f"探测后身份合并：csp {len(probed_csp) + len(reused_csp)}→{len(merged_csp)}，"
                 f"cms {len(probed_cms) + len(reused_cms)}→{len(merged_cms)}")
    probed_csp = merged_csp
    probed_cms = merged_cms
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
            "rewrite_local_path": app_settings.rewrite_local_path,
            "rewrite_base_url": app_settings.rewrite_base_url,
            "asset_gc_rounds": app_settings.asset_gc_rounds,
            "av_category_keywords": app_settings.av_category_keywords,
        },
    }
    em.run(export_payload, output_dir=str(output_dir))

    log_info("========== once模式全流程执行完成 ==========")
    return wr
