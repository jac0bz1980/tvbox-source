from dataclasses import dataclass, field
from typing import List, Optional, Set


@dataclass
class AppSettings:
    """全量应用配置对象，由 config_loader 组装，业务层直接读属性访问。"""
    # ---------- 视频测速（第三层，配置在 [probe]） ----------
    open_speed_test: bool               # 视频播放测速总开关（[probe] open_speed_test）
    speed_min_ratio: float              # 吞吐 / 内容码率 倍率下限
    speed_min_kbps: float               # 吞吐 KB/s 下限
    ffprobe_window: float = 8.0         # 测速读取窗口（秒）
    ffprobe_min_samples: int = 4        # 有效秒样本下限
    cms_search: bool = True             # cms 是否做 ?wd= 搜索级探测
    thread_pool: int = 4
    # ---------- Github 爬虫配置 ----------
    github_token: str = ""
    github_search_query_list: List[str] = field(default_factory=list)
    github_page_max: int = 3
    github_search_per_page: int = 50
    # ---------- 功能总开关 ----------
    open_tvbox_subscribe: bool = False
    open_github_source: bool = False
    enable_source_cache: bool = True  # 订阅源 last-good 原文缓存
    source_cache_ttl_hours: int = 168 # last-good 最长复用时长（小时）
    # ---------- 各类超时常量 ----------
    DOMAIN_PING_TIMEOUT: int = 4   # CSP/URL 连通性读超时（秒）：3s 会误杀首包慢的跨境/GitHub 源
    CMS_API_TIMEOUT: int = 10
    FFPROBE_RUN_TIMEOUT: int = 30
    PARSE_TEST_TIMEOUT: int = 6        # 解析器探测：读超时（秒），连接段内部再限 4s
    LIVE_CHECK_TIMEOUT: int = 5        # 直播源探测：读超时（秒）
    parse_thread_pool: int = 4         # 解析器探测并发（type1/2/3 + 基础请求）
    parse_type0_workers: int = 2       # type0 浏览器嗅探独立并发，不应超过 browser_sniff_workers
    parse_keep_unverified: bool = True # 解析器无样本/无浏览器时保留为 unverified
    parse_strict: bool = False         # 只导出 alive（严格模式，默认关闭）
    parse_samples_file: str = ""       # 官方平台测活样本，默认 config/parse_samples.json
    parse_samples_autorefresh: bool = True  # 样本过期/校验失效时，开跑前自动刷新（只刷有问题的平台）
    live_thread_pool: int = 4          # 直播源探测并发
    live_deep: bool = False            # 直播源深测活：抓播放列表并验证至少一条频道媒体
    live_deep_samples: int = 3         # 每个直播分组最多抽测几条频道
    live_deep_timeout: int = 6         # 深测单条播放列表/媒体读超时（秒）
    live_deep_max_bytes: int = 524288  # 播放列表最大读取字节
    csp_thread_pool: int = 4           # CSP 连通性探测并发（按唯一URL并行）
    # ---------- 无头浏览器嗅探 ----------
    browser_sniff: bool = False        # 正则嗅探失败时用 Playwright 兜底
    browser_sniff_workers: int = 1     # 浏览器工作线程/Chrome 实例上限
    browser_sniff_timeout: int = 15    # 单页面浏览器嗅探超时（秒）
    browser_channel: str = "chrome"    # chrome/auto/msedge/chromium；默认强制系统 Chrome（H.264/AAC 可用）
    # ---------- 第三层：视频直链测速 / 4K 线路探测 ----------
    video_thread_pool: int = 2         # 视频测速并发（ffprobe 进程数）
    video_4k_parallel: bool = True     # 视频测速与 4K 目标不重叠时是否并行
    video_sniff: bool = True           # 拿不到直链时是否做页面嗅探
    video_only_cms: bool = True        # 第三层只对 probe_kind=cms 的站点测速
    video_sample_limit: int = 0        # 本轮最多测速站点数（0=不限）
    video_max_attempts: int = 3        # 单站最多尝试几条播放线路（首条失败再试下一条）
    t4_thread_pool: int = 3            # T4 站点 remote/direct/page 探测并发
    enable_4k_probe: bool = True       # 是否对 probe_level>=700 站点做 4K 线路探测
    k4_thread_pool: int = 2            # 4K 探测并发
    k4_timeout: int = 15               # 4K 单线路 ffprobe 读超时（秒）
    k4_min_width: int = 3000           # 4K 判定最小宽度（默认 3000；2K 源可设 2560）
    k4_max_lines: int = 2              # 单站最多探测几条线路（0=不限；4K 标记线路优先）
    k4_sample_limit: int = 40          # 本轮最多探测多少个站点（0=不限）
    k4_fair_rotation: bool = True      # 站点轮转：从未测/最久未测优先，保证多轮覆盖全部站点
    k4_line_rotation: bool = True      # 线路/剧集轮转：每轮优先测没测过的线路与集数
    # ---------- 4K 片名搜索探测（唯一候选来源） ----------
    k4_title_probe: bool = True        # 是否启用片名 search→detail（关闭则 4K 不探测）
    k4_test_titles: List[str] = field(default_factory=list)  # 用户配置的测试片名
    k4_title_recent_years: int = 0     # 片名/详情年份上限（0=不过滤）
    k4_title_max: int = 0              # 单站最多尝试几个片名（0=列表全部）
    k4_title_max_lines: int = 3        # 单站片名详情最多探测多少条去重线路（0=全部）
    k4_title_timeout: float = 5.0      # 片名搜索/详情单次超时
    k4_site_timeout: float = 50.0      # 单站 4K 探测总时间预算（秒），0=不限
    k4_phase_timeout: float = 900.0    # 整个 4K 阶段兜底预算（秒），防止个别调用永久卡死
    k4_episodes_per_line: int = 1      # 每条线路最多测几个剧集（首/中/末/4K命名）
    k4_min_opened: int = 2             # 未命中时至少打开几条样本，才允许判 label_only/none
    k4_last_fallback: bool = True      # 片名搜索未确认 4K 时，是否用 play_url 做最后兜底
    k4_exclude_cms: bool = True        # CMS 站点整站不参与 4K 探测
    k4_line_exclude_keywords: Optional[List[str]] = None  # py/js 线路排除词；None=内置清单，[]=关闭
    # ---------- 探测编排 ----------
    probe_parallel: bool = False       # 无依赖阶段（parse/live）是否并行；script_probe 固定在 parse 之后
    # ---------- 探测结果缓存 ----------
    enable_probe_cache: bool = True    # 是否启用 csp/cms 探测结果缓存
    probe_cache_ttl_hours: int = 36    # 本轮缺失的缓存站点沿用旧结果的时长（超过则重测）
    probe_cache_max_age_hours: int = 168  # 缓存条目最长保留时长（超过直接清理）
    probe_cache_same_site_ttl_hours: int = 72  # 同 key + 指纹不变时复用核心结果；0=关闭
    probe_cache_speed_ttl_hours: int = 24  # 复用站点多久刷新一次测速；0=不单独刷新
    probe_cache_k4_ttl_hours: int = 168   # 复用站点多久刷新一次 4K；0=不单独刷新
    # ---------- 探测效率（第五十批） ----------
    probe_source_dedupe: bool = True      # 同驱动 sha + 同 ext 规则只真测活一次，结果扇出
    probe_negative_perm_hours: int = 168  # 永久失败（404/非 JS 等）负缓存小时数；0=关闭
    probe_negative_backoff_hours: int = 3 # 瞬态失败（超时/5xx）退避小时数；0=关闭
    cms_shape_memory: bool = True         # 记住每个 API 成功的 detail/search 参数形状，先打已验证
    # ---------- 效率与调度（第五十一批） ----------
    sample_share: bool = True             # 跨阶段复用嗅探/测速/4K元数据/接口结果（同 URL 只做一次）
    sample_share_ttl_minutes: int = 720   # 样本共享在本轮的有效期（分钟）
    io_thread_pool: int = 0               # 全局 HTTP 并发槽（0=跟随 thread_pool）
    cpu_thread_pool: int = 0              # 全局 ffprobe/CPU 槽（0=跟随 thread_pool）
    budget_enabled: bool = False          # 阶段预算开关（关闭时各阶段全量跑）
    budget_total_minutes: float = 0.0     # 整轮时间上限（0=不限）
    budget_script_minutes: float = 0.0    # 脚本阶段预算（0=不限）
    budget_video_minutes: float = 0.0     # 视频测速预算（0=不限）
    budget_4k_minutes: float = 0.0        # 4K 阶段预算（0=不限）
    budget_history: bool = True           # 记录阶段收益历史（output/cache/stage_stats.json）
    # ---------- 黑名单 ----------
    blacklist_set: Set[str] = field(default_factory=set)
    # ---------- 定时调度配置 ----------
    tz: str = "Asia/Shanghai"
    update_mode: str = "interval"
    run_on_startup: bool = False
    update_interval_hour: int = 12
    cron_time_list: List[str] = field(default_factory=list)
    # ---------- 文件路径配置 ----------
    config_dir: str = ""
    output_dir: str = ""
    subscribe_txt_path: str = ""
    source_cache_path: str = ""
    blacklist_txt_path: str = ""
    siteclass_txt_path: str = ""
    export_json_path: str = ""  #【新增】export.json配置文件路径
    template_json_path: str = ""
    alias_txt_path: str = ""
    # ---------- 脚本真测活（ScriptProbe / spider-doctor 内核） ----------
    script_probe_timeout: int = 35      # 单源超时（秒），超时即 terminate 子进程
    script_probe_retry_on_timeout: bool = True  # 超时源是否用更长预算复测一次（低配机防误杀）
    script_probe_retry_timeout: int = 90  # 超时复测预算（秒）
    script_probe_search: bool = True    # 是否做 search 级验证（关掉约省 1/4 时间）
    script_probe_search_words: List[str] = field(default_factory=list)  # 额外搜索词（首个为空时按序回退）
    script_probe_enable_py: bool = True # 是否启用 py 运行时
    script_probe_enable_js: bool = False # 是否启用 js 运行时（需 Node>=18）
    script_probe_enable_jar: bool = True # 是否启用 jar 静态检测（zip/dex/类名三级结构校验）
    script_probe_batch_size: int = 6    # 每个子进程打包几个源（1=每站一进程；Windows 上 spawn+import 约 519ms/次）
    script_probe_batch_concurrency: int = 0  # 批量子进程并发（0=跟随 thread_pool）
    script_probe_github_proxy: str = ""  # 下载镜像前缀（仅 GitHub raw 重试时使用，空=关闭）
    script_probe_drpy2_fallback: str = ""  # drpy2 主地址返回 m3u8/HTML 时的备用驱动 URL（空=关闭）
    download_host_limit: int = 2        # 同 host 并发上限（0=用 download_helper 内置默认）
    # ---------- [other] 其他开关 ----------
    alias_add_type_suffix: bool = True  # 改名时是否追加 [jar]/[py]/[js]/[t4]/[cms] 后缀
    # 导出时 jar/api/ext 的本地改写模式：false=不改；relative=../spider/...；
    # url=rewrite_base_url + /spider/...（绝对地址，公网客户端最稳）
    rewrite_local_path: str = "false"
    rewrite_base_url: str = ""          # mode=url 时的发布根地址（如 https://cdn.xx/tvbox），末尾不带 /
    # 内容寻址去重：同字节资源（raw/gh-proxy 镜像、多站共用同一 jar）只下载、只存一份
    asset_gc_rounds: int = 2            # 连续 N 轮未被导出 JSON 引用才回收；0=只统计不删
    av_category_keywords: List[str] = field(default_factory=list)  # 涉黄分类关键词

    # ---------- 兼容别名：FFMPEG_RUN_TIMEOUT 是旧名字，测速已换 ffprobe ----------
    @property
    def FFMPEG_RUN_TIMEOUT(self) -> int:
        return self.FFPROBE_RUN_TIMEOUT

