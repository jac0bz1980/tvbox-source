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
    ffprobe_min_samples: int = 6        # 有效秒样本下限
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
    # ---------- 各类超时常量 ----------
    DOMAIN_PING_TIMEOUT: int = 3
    CMS_API_TIMEOUT: int = 7
    FFPROBE_RUN_TIMEOUT: int = 25
    PARSE_TEST_TIMEOUT: int = 6        # 解析器探测：读超时（秒），连接段内部再限 4s
    LIVE_CHECK_TIMEOUT: int = 5        # 直播源探测：读超时（秒）
    parse_thread_pool: int = 16        # 解析器探测并发
    parse_keep_unverified: bool = True # 解析器无样本/无浏览器时保留为 unverified
    parse_strict: bool = False         # 只导出 alive（严格模式，默认关闭）
    parse_samples_file: str = ""       # 官方平台测活样本，默认 config/parse_samples.json
    live_thread_pool: int = 12         # 直播源探测并发
    csp_thread_pool: int = 16          # CSP 连通性探测并发（按唯一URL并行）
    # ---------- 无头浏览器嗅探 ----------
    browser_sniff: bool = True         # 正则嗅探失败时用 Playwright 兜底
    browser_sniff_workers: int = 2     # 浏览器工作线程/Chromium 实例上限
    browser_sniff_timeout: int = 10    # 单页面浏览器嗅探超时（秒）
    # ---------- 第三层：视频直链测速 / 4K 线路探测 ----------
    video_thread_pool: int = 8         # 视频测速并发（ffprobe 进程数）
    video_sniff: bool = True           # 拿不到直链时是否做页面嗅探
    video_only_cms: bool = True        # 第三层只对 probe_kind=cms 的站点测速
    video_sample_limit: int = 0        # 本轮最多测速站点数（0=不限）
    video_max_attempts: int = 2        # 单站最多尝试几条播放线路（首条失败再试下一条）
    enable_4k_probe: bool = True       # 是否对 probe_level>=700 站点做 4K 线路探测
    k4_thread_pool: int = 6            # 4K 探测并发
    k4_timeout: int = 12               # 4K 单线路 ffprobe 读超时（秒）
    k4_min_width: int = 3000           # 4K 判定最小宽度（默认 3000；2K 源可设 2560）
    k4_max_lines: int = 4              # 单站最多探测几条线路（0=不限；4K 标记线路优先）
    k4_sample_limit: int = 80          # 本轮最多探测多少个站点（0=不限）
    # ---------- 4K 片名搜索补采（在现有素材探测不到 4K 时追加） ----------
    k4_title_probe: bool = False       # 是否启用片名 search→detail 补采
    k4_test_titles: List[str] = field(default_factory=list)  # 用户配置的测试片名
    k4_title_recent_years: int = 2     # 片名/详情年份上限（0=不过滤）
    k4_title_max: int = 0              # 单站最多尝试几个片名（0=列表全部）
    k4_title_max_lines: int = 0        # 单站片名详情最多探测多少条线路（0=全部）
    k4_title_timeout: float = 8.0      # 片名搜索/详情单次超时
    k4_site_timeout: float = 60.0      # 单站 4K 探测总时间预算（秒），0=不限
    k4_phase_timeout: float = 1200.0   # 整个 4K 阶段兜底预算（秒），防止个别调用永久卡死
    k4_episodes_per_line: int = 2      # 每条线路最多测几个剧集（首/中/末/4K命名）
    k4_exclude_cms: bool = True        # CMS 站点整站不参与 4K 探测
    k4_line_exclude_keywords: Optional[List[str]] = None  # py/js 线路排除词；None=内置清单，[]=关闭
    # ---------- 探测编排 ----------
    probe_parallel: bool = False       # 无依赖阶段（parse/live）是否并行；script_probe 固定在 parse 之后
    # ---------- 探测结果缓存 ----------
    enable_probe_cache: bool = True    # 是否启用 csp/cms 探测结果缓存
    probe_cache_ttl_hours: int = 24    # 本轮缺失的缓存站点沿用旧结果的时长（超过则重测）
    probe_cache_max_age_hours: int = 168  # 缓存条目最长保留时长（超过直接清理）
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
    blacklist_txt_path: str = ""
    siteclass_txt_path: str = ""
    export_json_path: str = ""  #【新增】export.json配置文件路径
    template_json_path: str = ""
    alias_txt_path: str = ""
    # ---------- 脚本真测活（ScriptProbe / spider-doctor 内核） ----------
    script_probe_timeout: int = 30      # 单源超时（秒），超时即 terminate 子进程
    script_probe_search: bool = True    # 是否做 search 级验证（关掉约省 1/4 时间）
    script_probe_enable_py: bool = True # 是否启用 py 运行时
    script_probe_enable_js: bool = False # 是否启用 js 运行时（需 Node>=18）
    script_probe_enable_jar: bool = True # 是否启用 jar 静态检测（zip/dex/类名三级结构校验）
    script_probe_github_proxy: str = ""  # 下载镜像前缀（仅 GitHub raw 重试时使用，空=关闭）
    download_host_limit: int = 0        # 同 host 并发上限（0=用 download_helper 内置默认）
    # ---------- [other] 其他开关 ----------
    alias_add_type_suffix: bool = True  # 改名时是否追加 [jar]/[py]/[js]/[t4]/[cms] 后缀
    av_category_keywords: List[str] = field(default_factory=list)  # 涉黄分类关键词

    # ---------- 兼容别名：FFMPEG_RUN_TIMEOUT 是旧名字，测速已换 ffprobe ----------
    @property
    def FFMPEG_RUN_TIMEOUT(self) -> int:
        return self.FFPROBE_RUN_TIMEOUT

