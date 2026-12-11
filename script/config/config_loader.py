"""
读取 config.ini、blacklist.txt、template.json、subscribe.txt
组装并返回 AppSettings 对象。
已移除旧代码的兼容 getter（get_cms_speed_cfg 等），业务层直接读 AppSettings 属性。
"""
import os
import configparser
from typing import Set, List
from script.config.settings import AppSettings
# 项目根目录自动计算（本项目位于 <root>/src/config/）
BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "../../"))
# 路径常量定义
CONFIG_DIR = os.path.join(BASE_DIR, "config")
OUTPUT_DIR = os.path.join(BASE_DIR, "output")
# 允许低配部署使用独立配置（如 config.limit.ini），不覆盖本机配置
CONFIG_INI = os.environ.get("TVBOX_CONFIG_INI") or os.path.join(CONFIG_DIR, "config.ini")
SUBSCRIBE_TXT = os.path.join(CONFIG_DIR, "subscribe.txt")
BLACKLIST_TXT = os.path.join(CONFIG_DIR, "blacklist.txt")
# 新增 siteclass.txt 路径，与黑名单同目录
SITECLASS_TXT = os.path.join(CONFIG_DIR, "siteclass.txt")
EXPORT_JSON = os.path.join(CONFIG_DIR, "export.json")
TEMPLATE_JSON = os.path.join(CONFIG_DIR, "template.json")
ALIAS_TXT = os.path.join(CONFIG_DIR, "alias.txt")
# 内置默认常量（对应原 config_loader.py 常量）
MAX_RECURSION_DEPTH = 10
SPIDER_CHECK_TIMEOUT = 8
DOMAIN_PING_TIMEOUT_DEFAULT = 4
CMS_API_TIMEOUT_DEFAULT = 10
PARSE_TEST_TIMEOUT_DEFAULT = 6
LIVE_CHECK_TIMEOUT_DEFAULT = 5
PARSE_THREAD_POOL_DEFAULT = 4
LIVE_THREAD_POOL_DEFAULT = 4
CSP_THREAD_POOL_DEFAULT = 4
FFPROBE_RUN_TIMEOUT_DEFAULT = 30
FFPROBE_WINDOW_DEFAULT = 8.0
FFPROBE_MIN_SAMPLES_DEFAULT = 4


def _norm_rewrite_mode(raw: str) -> str:
    """把 [other] rewrite_local_path 归一化成三档：false / relative / url。

    - false / 0 / off / none → 不改写（保留上游 URL）
    - true / 1 / relative / local → 相对路径（../spider/...，要求发布目录同构）
    - url / absolute / remote → 绝对地址（rewrite_base_url + /spider/...，兼容性最好）
    未知值一律按 false 处理，避免把站点改坏。
    """
    v = str(raw or "").strip().lower()
    if v in ("false", "0", "no", "off", "none", "disable", "disabled", ""):
        return "false"
    if v in ("true", "1", "yes", "on", "relative", "rel", "local", "path"):
        return "relative"
    if v in ("url", "absolute", "abs", "remote", "http", "https"):
        return "url"
    return "false"


def _inner_load_blacklist(file_path: str) -> Set[str]:
    """读取 blacklist.txt，# 开头为注释，返回字符串集合。"""
    bl_set: Set[str] = set()
    if not os.path.exists(file_path):
        return bl_set
    with open(file_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            if line.startswith("#"):
                continue
            bl_set.add(line)
    return bl_set


def load_app_settings() -> AppSettings:
    """主入口：加载全部配置，组装 AppSettings 对象。"""
    cfg = configparser.ConfigParser()
    cfg.read(CONFIG_INI, encoding="utf-8")
    # -------- cms section --------
    sec_cms = "cms"
    speed_min_ratio = cfg.getfloat(sec_cms, "speed_min_ratio", fallback=0.8)
    speed_min_kbps = cfg.getfloat(sec_cms, "speed_min_kbps", fallback=300.0)
    ffprobe_window = cfg.getfloat(sec_cms, "ffprobe_window", fallback=FFPROBE_WINDOW_DEFAULT)
    ffprobe_min_samples = cfg.getint(sec_cms, "ffprobe_min_samples", fallback=FFPROBE_MIN_SAMPLES_DEFAULT)
    cms_search = cfg.getboolean(sec_cms, "cms_search", fallback=True)
    cms_api_timeout = cfg.getint(sec_cms, "api_timeout", fallback=CMS_API_TIMEOUT_DEFAULT)
    github_token = cfg.get(sec_cms, "github_token", fallback="").strip()
    github_search_query_raw = cfg.get(sec_cms, "github_search_query", fallback="provide/vod").strip()
    github_search_query_list = [q.strip() for q in github_search_query_raw.split(",") if q.strip()]
    github_page_max = cfg.getint(sec_cms, "github_max_page", fallback=3)
    github_search_per_page = cfg.getint(sec_cms, "github_search_per_page", fallback=50)
    # -------- sources section --------
    sec_src = "sources"
    open_tvbox_subscribe = cfg.getboolean(sec_src, "open_tvbox_subscribe", fallback=False)
    open_github_source = cfg.getboolean(sec_src, "open_github_source", fallback=False)
    enable_source_cache = cfg.getboolean(sec_src, "enable_source_cache", fallback=True)
    source_cache_ttl_hours = cfg.getint(sec_src, "source_cache_ttl_hours", fallback=168)
    source_cache_path = os.path.join(OUTPUT_DIR, "cache", "subsource_last_good.jsonl")

    # -------- scheduled_task --------
    sec_sched = "scheduled_task"
    tz = cfg.get(sec_sched, "time_zone", fallback="Asia/Shanghai").strip()
    update_mode = cfg.get(sec_sched, "update_mode", fallback="interval").strip()
    run_on_startup = cfg.getboolean(sec_sched, "run_on_startup", fallback=False)
    update_interval_hour = cfg.getint(sec_sched, "update_interval_hour", fallback=12)
    cron_time_raw = cfg.get(sec_sched, "cron_time_list", fallback="03:00,15:00").strip()
    cron_time_list = [x.strip() for x in cron_time_raw.split(",") if x.strip()]
    # -------- spider_probe section（脚本真测活） -------------
    sec_sp = "spider_probe"
    script_probe_timeout = cfg.getint(sec_sp, "SCRIPT_PROBE_TIMEOUT", fallback=35)
    script_probe_retry_on_timeout = cfg.getboolean(sec_sp, "retry_on_timeout", fallback=True)
    script_probe_retry_timeout = cfg.getint(sec_sp, "retry_timeout", fallback=90)
    script_probe_search = cfg.getboolean(sec_sp, "search", fallback=True)
    script_probe_search_words = [
        x.strip() for x in cfg.get(sec_sp, "search_words", fallback="").split(",")
        if x.strip()
    ]
    script_probe_enable_py = cfg.getboolean(sec_sp, "enable_py", fallback=True)
    script_probe_enable_js = cfg.getboolean(sec_sp, "enable_js", fallback=False)
    script_probe_enable_jar = cfg.getboolean(sec_sp, "enable_jar", fallback=True)
    script_probe_batch_size = cfg.getint(sec_sp, "batch_size", fallback=6)
    script_probe_batch_concurrency = cfg.getint(sec_sp, "batch_concurrency", fallback=0)
    thread_pool = cfg.getint(sec_sp, "thread_pool", fallback=4)
    # 下载限流 / 镜像（GitHub raw 503 "Backend.max_conn reached" 相关）
    download_host_limit = cfg.getint(sec_sp, "download_host_limit", fallback=2)
    script_probe_github_proxy = cfg.get(sec_sp, "github_proxy", fallback="").strip()
    # drpy2 主地址（如 tvbox.catvod.com）被上游换成 m3u8/HTML 时，用这份备用驱动替代；
    # 留空=不启用，站点 ext 规则不变，只在驱动本体失效时生效。
    script_probe_drpy2_fallback = cfg.get(sec_sp, "drpy2_fallback", fallback="").strip()
    # -------- [probe] 解析器/直播源探测（HTTP 可达性） --------
    sec_probe = "probe"
    parse_test_timeout = cfg.getint(sec_probe, "parse_timeout", fallback=PARSE_TEST_TIMEOUT_DEFAULT)
    parse_thread_pool = cfg.getint(sec_probe, "parse_thread_pool", fallback=PARSE_THREAD_POOL_DEFAULT)
    parse_type0_workers = cfg.getint(sec_probe, "parse_type0_workers", fallback=2)
    parse_keep_unverified = cfg.getboolean(sec_probe, "parse_keep_unverified", fallback=True)
    parse_strict = cfg.getboolean(sec_probe, "parse_strict", fallback=False)
    parse_samples_file = cfg.get(sec_probe, "parse_samples_file", fallback="").strip()
    parse_samples_autorefresh = cfg.getboolean(sec_probe, "parse_samples_autorefresh", fallback=True)
    live_check_timeout = cfg.getint(sec_probe, "live_timeout", fallback=LIVE_CHECK_TIMEOUT_DEFAULT)
    live_thread_pool = cfg.getint(sec_probe, "live_thread_pool", fallback=LIVE_THREAD_POOL_DEFAULT)
    live_deep = cfg.getboolean(sec_probe, "live_deep", fallback=True)
    live_deep_samples = cfg.getint(sec_probe, "live_deep_samples", fallback=3)
    live_deep_timeout = cfg.getint(sec_probe, "live_deep_timeout", fallback=6)
    live_deep_max_bytes = cfg.getint(sec_probe, "live_deep_max_bytes", fallback=524288)
    csp_thread_pool = cfg.getint(sec_probe, "csp_thread_pool", fallback=CSP_THREAD_POOL_DEFAULT)
    csp_timeout = cfg.getint(sec_probe, "csp_timeout", fallback=DOMAIN_PING_TIMEOUT_DEFAULT)
    browser_sniff = cfg.getboolean(sec_probe, "browser_sniff", fallback=False)
    browser_sniff_workers = cfg.getint(sec_probe, "browser_sniff_workers", fallback=1)
    browser_sniff_timeout = cfg.getint(sec_probe, "browser_sniff_timeout", fallback=15)
    browser_channel = (
        os.environ.get("TVBOX_BROWSER_CHANNEL")
        or cfg.get(sec_probe, "browser_channel", fallback="chrome")
    ).strip().lower() or "chrome"
    # 视频播放测速总开关已从 [cms] 迁到 [probe]（旧位置保留兼容读取）
    open_speed_test = cfg.getboolean(
        sec_probe, "open_speed_test",
        fallback=cfg.getboolean(sec_cms, "open_speed_test", fallback=True),
    )
    video_thread_pool = cfg.getint(sec_probe, "video_thread_pool", fallback=2)
    ffprobe_run_timeout = cfg.getint(sec_probe, "ffprobe_timeout", fallback=FFPROBE_RUN_TIMEOUT_DEFAULT)
    video_4k_parallel = cfg.getboolean(sec_probe, "video_4k_parallel", fallback=True)
    video_sniff = cfg.getboolean(sec_probe, "video_sniff", fallback=True)
    video_only_cms = cfg.getboolean(sec_probe, "video_only_cms", fallback=True)
    video_sample_limit = cfg.getint(sec_probe, "video_sample_limit", fallback=0)
    video_max_attempts = cfg.getint(sec_probe, "video_max_attempts", fallback=2)
    t4_thread_pool = cfg.getint(sec_probe, "t4_thread_pool", fallback=3)
    enable_4k_probe = cfg.getboolean(sec_probe, "enable_4k", fallback=True)
    k4_thread_pool = cfg.getint(sec_probe, "4k_thread_pool", fallback=2)
    k4_timeout = cfg.getint(sec_probe, "4k_timeout", fallback=15)
    k4_min_width = cfg.getint(sec_probe, "4k_min_width", fallback=3000)
    k4_max_lines = cfg.getint(sec_probe, "4k_max_lines", fallback=2)
    k4_sample_limit = cfg.getint(sec_probe, "4k_sample_limit", fallback=40)
    k4_fair_rotation = cfg.getboolean(sec_probe, "4k_fair_rotation", fallback=True)
    k4_line_rotation = cfg.getboolean(sec_probe, "4k_line_rotation", fallback=True)
    # 4K 只按片名搜索探测；CMS/T4 remote、py/js 支持，jar/direct 不适用
    k4_title_probe = cfg.getboolean(sec_probe, "4k_title_probe", fallback=True)
    k4_title_raw = cfg.get(sec_probe, "4k_test_titles", fallback="")
    k4_test_titles: List[str] = []
    for chunk in str(k4_title_raw or "").replace("，", ",").replace("\r", "\n").splitlines():
        for part in chunk.split(","):
            title = part.strip()
            if title and title not in k4_test_titles:
                k4_test_titles.append(title)
    k4_title_recent_years = cfg.getint(sec_probe, "4k_title_recent_years", fallback=2)
    k4_title_max = cfg.getint(sec_probe, "4k_title_max", fallback=0)
    k4_title_max_lines = cfg.getint(sec_probe, "4k_title_max_lines", fallback=3)
    k4_title_timeout = cfg.getfloat(sec_probe, "4k_title_timeout", fallback=8.0)
    k4_site_timeout = cfg.getfloat(sec_probe, "4k_site_timeout", fallback=30.0)
    k4_phase_timeout = cfg.getfloat(sec_probe, "4k_phase_timeout", fallback=600.0)
    k4_episodes_per_line = cfg.getint(sec_probe, "4k_episodes_per_line", fallback=1)
    k4_min_opened = cfg.getint(sec_probe, "4k_min_opened", fallback=2)
    k4_last_fallback = cfg.getboolean(sec_probe, "4k_last_fallback", fallback=True)
    k4_exclude_cms = cfg.getboolean(sec_probe, "4k_exclude_cms", fallback=True)
    # None=未配置，FourKProbe 使用内置清单；空字符串/[]=显式关闭线路过滤。
    k4_line_exclude_raw = cfg.get(sec_probe, "4k_line_exclude_keywords", fallback=None)
    if k4_line_exclude_raw is None:
        k4_line_exclude_keywords = None
    else:
        k4_line_exclude_keywords: List[str] = []
        for chunk in str(k4_line_exclude_raw).replace("，", ",").replace("\r", "\n").splitlines():
            for part in chunk.split(","):
                word = part.strip()
                if word and word not in k4_line_exclude_keywords:
                    k4_line_exclude_keywords.append(word)
    probe_parallel = cfg.getboolean(sec_probe, "parallel_probes", fallback=False)
    # 探测结果缓存（csp/cms）：本次没有的站点沿用上次结果，过期后自动重测
    enable_probe_cache = cfg.getboolean(sec_probe, "enable_probe_cache", fallback=True)
    probe_cache_ttl_hours = cfg.getint(sec_probe, "cache_ttl_hours", fallback=36)
    probe_cache_max_age_hours = cfg.getint(sec_probe, "cache_max_age_hours", fallback=168)
    probe_cache_same_site_ttl_hours = cfg.getint(sec_probe, "cache_same_site_ttl_hours", fallback=0)
    probe_cache_speed_ttl_hours = cfg.getint(sec_probe, "cache_speed_ttl_hours", fallback=24)
    probe_cache_k4_ttl_hours = cfg.getint(sec_probe, "cache_4k_ttl_hours", fallback=168)
    # 效率（第五十批）：源级去重 + 失败负缓存 + CMS 端点形状记忆
    probe_source_dedupe = cfg.getboolean(sec_probe, "source_dedupe", fallback=True)
    probe_negative_perm_hours = cfg.getint(
        sec_probe, "negative_cache_permanent_hours", fallback=168)
    probe_negative_backoff_hours = cfg.getint(
        sec_probe, "negative_cache_backoff_hours", fallback=3)
    cms_shape_memory = cfg.getboolean(sec_probe, "cms_shape_memory", fallback=True)
    # 效率与调度（第五十一批）：样本共享 / IO-CPU 分离 / 阶段预算
    sample_share = cfg.getboolean(sec_probe, "sample_share", fallback=True)
    sample_share_ttl_minutes = cfg.getint(sec_probe, "sample_share_ttl_minutes", fallback=720)
    io_thread_pool = cfg.getint(sec_probe, "io_thread_pool", fallback=0)
    cpu_thread_pool = cfg.getint(sec_probe, "cpu_thread_pool", fallback=0)
    sec_budget = "budget"
    budget_enabled = False
    budget_total_minutes = 0.0
    budget_script_minutes = 0.0
    budget_video_minutes = 0.0
    budget_4k_minutes = 0.0
    budget_history = True
    if cfg.has_section(sec_budget):
        budget_enabled = cfg.getboolean(sec_budget, "enabled", fallback=False)
        budget_total_minutes = cfg.getfloat(sec_budget, "total_minutes", fallback=0.0)
        budget_script_minutes = cfg.getfloat(sec_budget, "script_minutes", fallback=0.0)
        budget_video_minutes = cfg.getfloat(sec_budget, "video_minutes", fallback=0.0)
        budget_4k_minutes = cfg.getfloat(sec_budget, "4k_minutes", fallback=0.0)
        budget_history = cfg.getboolean(sec_budget, "record_history", fallback=True)
    # -------- [other] 其他开关 --------
    sec_other = "other"
    alias_add_type_suffix = cfg.getboolean(sec_other, "alias_add_type_suffix", fallback=True)
    # 本地路径改写三档：false / relative / url（true 兜底映射为 relative，兼容旧配置）
    rewrite_local_path = _norm_rewrite_mode(cfg.get(sec_other, "rewrite_local_path", fallback="false"))
    rewrite_base_url = cfg.get(sec_other, "rewrite_base_url", fallback="").strip().rstrip("/")
    # 内容寻址去重（第四十三批）：同字节资源只存一份；GC 连续 N 轮未引用才删
    asset_gc_rounds = cfg.getint(sec_other, "asset_gc_rounds", fallback=2)
    av_category_raw = cfg.get(sec_other, "av_category_keywords", fallback="").strip()
    av_category_keywords = [x.strip() for x in av_category_raw.replace("，", ",").split(",") if x.strip()]
    # -------- 读取黑名单 --------
    blacklist_set = _inner_load_blacklist(BLACKLIST_TXT)
    settings = AppSettings(
        open_speed_test=open_speed_test,
        speed_min_ratio=speed_min_ratio,
        speed_min_kbps=speed_min_kbps,
        ffprobe_window=ffprobe_window,
        ffprobe_min_samples=ffprobe_min_samples,
        cms_search=cms_search,
        thread_pool=thread_pool,
        github_token=github_token,
        github_search_query_list=github_search_query_list,
        github_page_max=github_page_max,
        github_search_per_page=github_search_per_page,
        open_tvbox_subscribe=open_tvbox_subscribe,
        open_github_source=open_github_source,
        enable_source_cache=enable_source_cache,
        source_cache_ttl_hours=source_cache_ttl_hours,
        DOMAIN_PING_TIMEOUT=csp_timeout,
        CMS_API_TIMEOUT=cms_api_timeout,
        FFPROBE_RUN_TIMEOUT=ffprobe_run_timeout,
        PARSE_TEST_TIMEOUT=parse_test_timeout,
        LIVE_CHECK_TIMEOUT=live_check_timeout,
        parse_thread_pool=parse_thread_pool,
        parse_type0_workers=parse_type0_workers,
        parse_keep_unverified=parse_keep_unverified,
        parse_strict=parse_strict,
        parse_samples_file=parse_samples_file,
        parse_samples_autorefresh=parse_samples_autorefresh,
        browser_sniff=browser_sniff,
        browser_sniff_workers=browser_sniff_workers,
        browser_sniff_timeout=browser_sniff_timeout,
        browser_channel=browser_channel,
        live_thread_pool=live_thread_pool,
        live_deep=live_deep,
        live_deep_samples=live_deep_samples,
        live_deep_timeout=live_deep_timeout,
        live_deep_max_bytes=live_deep_max_bytes,
        csp_thread_pool=csp_thread_pool,
        video_thread_pool=video_thread_pool,
        video_4k_parallel=video_4k_parallel,
        video_sniff=video_sniff,
        video_only_cms=video_only_cms,
        video_sample_limit=video_sample_limit,
        video_max_attempts=video_max_attempts,
        t4_thread_pool=t4_thread_pool,
        enable_4k_probe=enable_4k_probe,
        k4_thread_pool=k4_thread_pool,
        k4_timeout=k4_timeout,
        k4_min_width=k4_min_width,
        k4_max_lines=k4_max_lines,
        k4_sample_limit=k4_sample_limit,
        k4_fair_rotation=k4_fair_rotation,
        k4_line_rotation=k4_line_rotation,
        k4_title_probe=k4_title_probe,
        k4_test_titles=k4_test_titles,
        k4_title_recent_years=k4_title_recent_years,
        k4_title_max=k4_title_max,
        k4_title_max_lines=k4_title_max_lines,
        k4_title_timeout=k4_title_timeout,
        k4_site_timeout=k4_site_timeout,
        k4_phase_timeout=k4_phase_timeout,
        k4_episodes_per_line=k4_episodes_per_line,
        k4_min_opened=k4_min_opened,
        k4_last_fallback=k4_last_fallback,
        k4_exclude_cms=k4_exclude_cms,
        k4_line_exclude_keywords=k4_line_exclude_keywords,
        probe_parallel=probe_parallel,
        enable_probe_cache=enable_probe_cache,
        probe_cache_ttl_hours=probe_cache_ttl_hours,
        probe_cache_max_age_hours=probe_cache_max_age_hours,
        probe_cache_same_site_ttl_hours=probe_cache_same_site_ttl_hours,
        probe_cache_speed_ttl_hours=probe_cache_speed_ttl_hours,
        probe_cache_k4_ttl_hours=probe_cache_k4_ttl_hours,
        probe_source_dedupe=probe_source_dedupe,
        probe_negative_perm_hours=probe_negative_perm_hours,
        probe_negative_backoff_hours=probe_negative_backoff_hours,
        cms_shape_memory=cms_shape_memory,
        sample_share=sample_share,
        sample_share_ttl_minutes=sample_share_ttl_minutes,
        io_thread_pool=io_thread_pool,
        cpu_thread_pool=cpu_thread_pool,
        budget_enabled=budget_enabled,
        budget_total_minutes=budget_total_minutes,
        budget_script_minutes=budget_script_minutes,
        budget_video_minutes=budget_video_minutes,
        budget_4k_minutes=budget_4k_minutes,
        budget_history=budget_history,
        blacklist_set=blacklist_set,
        tz=tz,
        update_mode=update_mode,
        run_on_startup=run_on_startup,
        update_interval_hour=update_interval_hour,
        cron_time_list=cron_time_list,
        config_dir=CONFIG_DIR,
        output_dir=OUTPUT_DIR,
        subscribe_txt_path=SUBSCRIBE_TXT,
        source_cache_path=source_cache_path,
        blacklist_txt_path=BLACKLIST_TXT,
        siteclass_txt_path=SITECLASS_TXT,
        alias_txt_path=ALIAS_TXT,
        export_json_path=EXPORT_JSON,
        template_json_path=TEMPLATE_JSON,
        script_probe_timeout=script_probe_timeout,
        script_probe_retry_on_timeout=script_probe_retry_on_timeout,
        script_probe_retry_timeout=script_probe_retry_timeout,
        script_probe_search=script_probe_search,
        script_probe_search_words=script_probe_search_words,
        script_probe_enable_py=script_probe_enable_py,
        script_probe_enable_js=script_probe_enable_js,
        script_probe_enable_jar=script_probe_enable_jar,
        script_probe_batch_size=script_probe_batch_size,
        script_probe_batch_concurrency=script_probe_batch_concurrency,
        script_probe_github_proxy=script_probe_github_proxy,
        script_probe_drpy2_fallback=script_probe_drpy2_fallback,
        download_host_limit=download_host_limit,
        alias_add_type_suffix=alias_add_type_suffix,
        rewrite_local_path=rewrite_local_path,
        rewrite_base_url=rewrite_base_url,
        asset_gc_rounds=max(0, asset_gc_rounds),
        av_category_keywords=av_category_keywords,
    )
    return settings
