# tvbox-source 用户使用说明

本项目为个人自用使用AI编写的tvbox源定制工具。本项目不带任何影视内容和订阅源，只是个定制工具。

`tvbox-source` 是一个 TVBox 订阅源生成工具：从订阅地址或 GitHub 抓取站点，清洗去重后做连通性、真测活、视频测速和 4K 探测，最后按 `config/export.json` 生成 TVBox / MoonTV 可用的 JSON。

> 当前版本基线（第五十三批）：集合去重改为**内容身份**（csp = type+api+jar+ext，cms = 完整接口 URL，live/parse = 归一化 URL），同 key 不同源不再静默丢弃、导出时自动改名 `key#2`；`[other] rewrite_local_path` 支持 `false` / `relative` / `url` 三档（当前 `config.ini` 用 `relative`）；js 源只分 `catvod_abi`（CatVod ABI spider）与 `drpy`（drpy2 模板源）两类。逐批改动见 `docs/`，索引在第 11 节。
>
> 本文档已按当前源码逐节校对（2026-12-11）：命令行、工作流四阶段、输出文件、`export.json` 全部字段、去重与 key 冲突、代码结构、缓存与本地端口均与代码一致；如文档与 `config/config.ini` 注释冲突，以配置文件为准。

## 1. 运行环境

| 组件 | 要求 | 作用 |
|---|---|---|
| Python | 3.11+，推荐 3.12 | 主程序 |
| Node.js | 18+，推荐 22 | py/js 脚本源真测活 |
| ffmpeg / ffprobe | 测速 / 4K 必需 | 视频测速、4K 探测；`ffprobe` 随 ffmpeg 一起安装 |
| Playwright + Chrome | 可选，推荐安装 | 解析器/播放页无头浏览器嗅探；未安装时自动降级为正则嗅探 |
| Docker | 可选 | 不想装 Python/Node/ffmpeg/Chrome 时使用 |

`ffprobe` 不是 Python 包，`pip install` 不会安装它。需要视频测速或 4K 探测时，先按系统安装 ffmpeg：

```bash
# Windows PowerShell（安装后重开终端让 PATH 生效）
winget install --id Gyan.FFmpeg -e

# macOS
brew install ffmpeg

# Debian / Ubuntu
sudo apt update && sudo apt install -y ffmpeg

# CentOS / RHEL / Fedora
sudo dnf install -y ffmpeg
```

安装后确认两个命令都能执行：

```bash
ffmpeg -version
ffprobe -version
```

`ffprobe` 不在 `PATH` 时，可以设置环境变量：

```bash
export FFPROBE_BIN=/path/to/ffprobe
```

Windows PowerShell：

```powershell
$env:FFPROBE_BIN = "C:\path\to\ffprobe.exe"
```

## 2. 本地快速开始

在项目根目录执行，不要进入 `script/` 目录：

```bash
# 0) 先确认 ffprobe 可用；没有的话按上一节安装 ffmpeg
ffprobe -version

python -m venv .venv
source .venv/bin/activate          # Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -r script/requirements.txt

# 可选：安装无头浏览器，用于解析器和播放页嗅探（默认用系统 Chrome，带 H.264/AAC）
python -m playwright install chrome
# Linux 服务器（无桌面环境）建议：python -m playwright install --with-deps chrome
# ARM64 没有官方 Chrome 包：python -m playwright install --with-deps chromium，并设 browser_channel=chromium

# 跑一轮
python -m script.main --mode once

# 常驻定时（读 config/config.ini 的 [scheduled_task]）
python -m script.main --mode schedule

# 定时 + HTTP 静态文件服务（默认 8000 端口）
python -m script.main --mode schedule --http --http-port 8000
```

`--mode once --http` 跑完一轮后不会退出，会继续提供 HTTP 服务；只跑一次就不要加 `--http`。

如果 `ffprobe` 不可用，程序仍能完成抓取和部分探测，但视频测速与 4K 探测会被跳过，相关站点会标成 `ffprobe_missing`。

### 2.1 命令行参数与环境变量

入口只有 `python -m script.main`，参数固定为下面四个（源码 `script/main.py`）：

| 参数 | 默认值 | 说明 |
|---|---|---|
| `--mode` | 必填 | `once` 跑一轮就退出；`schedule` 按 `[scheduled_task]` 常驻调度 |
| `--http` | 关闭 | 以 `output/` 为根起静态文件服务；`once --http` 跑完后不退出，进程留在前台 |
| `--http-host` | `0.0.0.0` | 静态服务监听地址；只给本机用可改 `127.0.0.1` |
| `--http-port` | `8000` | 静态服务端口，访问示例 `http://127.0.0.1:8000/tvbox/tvbox.json` |

静态服务只做目录映射并防路径穿越，**仅供内网/本机使用，不要暴露公网**。

环境变量：

| 变量 | 作用 |
|---|---|
| `FFPROBE_BIN` | 指定 `ffprobe` 路径（不在 `PATH` 时用） |
| `TVBOX_CONFIG_INI` | 指定另一份 `config.ini`，用于在同一份代码上跑多套参数（Docker 的 limit 镜像就是靠它切换） |
| `TVBOX_BROWSER_CHANNEL` | 覆盖 `browser_channel`，如 `chrome` / `msedge` / `chromium` |
| `TVBOX_LOG_LEVEL` | `DEBUG` / `INFO` / `WARN` / `ERROR`，默认 `INFO`；排查逐站过滤、超时明细时设 `DEBUG` |

**本地 9978 代理**：fongmi 的 `proxyUrl()` 返回 `http://127.0.0.1:9978/proxy?...`，安卓端由 App 自己提供；桌面探针为了让这类源能被真实验证，`script/main.py` 启动时会拉起一个最小可用的本地服务（`script/utils/local_proxy.py`，默认 `127.0.0.1:9978`，端口被占用时回退随机端口并通过 `SD_PROXY_BASE` 告知运行时）。它不是订阅服务，不需要手动访问。

### 2.2 一轮都做了什么（工作流四阶段）

`python -m script.main --mode once` 的执行顺序固定，日志里对应 `[1]`~`[4]` 四段：

| 阶段 | 做什么 | 主要模块 |
|---|---|---|
| [1] 爬虫 | 读 `subscribe.txt` 拉订阅、可选走 GitHub 搜 CMS 接口；拆分出 `csp/cms/parses/lives/doh/rules/ads/flags`；拿不到原文时用 last-good 缓存兜底 | `service/crawler/*` |
| [2] 过滤 | 黑名单、按**内容身份**去重（见 4.1）、站点分类 `siteclass.txt`；解析器另有一套黑名单 + 去重 | `service/filter/*` |
| [3] 探测测速 | 先并入探测缓存（本轮缺失的站沿用旧结果）；再按类型探测：CSP 连通 `UrlProbe`、jar 静态校验 `JarProbe`、CMS 接口 `CmsProbe`、脚本真测活 `ScriptProbe`（py/js）、解析器 `ParseProbe`、直播 `LiveProbe`、T4 `T4Probe`；然后视频直链测速 `VideoProbe`，最后 4K `FourKProbe` | `service/probe/*` |
| [4] 导出 | `TvBoxExporter` 按 `export.json` 逐任务过滤/改名/改写路径并写 `output/tvbox/*.json`；`MoonTvExporter` 写 `output/moontv/*` | `service/export/*` |

几条固定编排规则（调并发前先看这几条）：

- `ScriptProbe` 固定在 `ParseProbe` 之后跑，避免和解析器抢浏览器 / Node；`parallel_probes=true` 只并行 `parse` 与 `live` 两个无依赖阶段。
- `VideoProbe` 与 `FourKProbe` 默认串行（`video_4k_parallel=true` 且两批站不重叠时才并行），低配机建议保持串行。
- 探测结果统一写 `output/cache/probe_cache.jsonl`，分层 TTL 各自独立：核心结果 `cache_same_site_ttl_hours`、测速 `cache_speed_ttl_hours`、4K `cache_4k_ttl_hours`；失败不覆盖 last-good。
- 本机（8 核 12 线程 + Chrome）全流程约 28~29 分钟；3 核/6GB 用 `config.limit.ini`，时长更长但准确率优先。


## 3. 配置目录

所有可调项都在 `config/`，改完不需要改代码。

| 文件 | 作用 |
|---|---|
| `config.ini` | 总开关、并发、超时、测速、4K、定时 |
| `subscribe.txt` | 订阅源 URL，一行一个；`#` 开头为注释 |
| `blacklist.txt` | 黑名单关键词，命中 `key/jar/name/api/url/ext` 即删站 |
| `siteclass.txt` | 站点分类规则，`[分类名]` 分段，下面一行一个关键词 |
| `export.json` | 导出任务：生成哪些文件、过滤阈值、数量上限 |
| `template.json` | 输出 JSON 的骨架；`sites/parses/lives/...` 会与结果合并 |
| `parse_samples.json` | 解析器官方平台测活样本；按 `ext.flag` 匹配腾讯/爱奇艺/优酷/芒果/B站，可 CLI 刷新 |
| `parse_samples_pool.json` | 每个平台最多 8 条备选播放页，样本失效时从这里补位 |
| `alias.txt` | 站点改名规则：`新名称,匹配词1,匹配词2,...`，名称需完全匹配 |
| `demo.txt` | `DemoFile` 任务的关键词过滤，按关键词出现顺序排序 |
| `config.limit.ini` | 性能受限（3 核/6GB 等）参数集，Docker limit 镜像靠 `TVBOX_CONFIG_INI` 加载它 |

### 最常改的几项

```ini
[sources]
open_tvbox_subscribe = true   ; 是否读 subscribe.txt
open_github_source = false    ; 是否从 GitHub 搜 CMS 接口
enable_source_cache = true    ; 订阅源请求/解析失败时复用上次成功原文
source_cache_ttl_hours = 168  ; last-good 最长复用时长

[cms]
api_timeout = 8               ; CMS API 单次读超时；低配/慢网络可 12~15

[probe]
open_speed_test = true        ; 视频测速总开关
video_only_cms = true         ; 只测 CMS 类站点；false 时 cms/py/js/t4 有素材的站点都测
video_sample_limit = 0        ; >0 时本轮最多测多少个站，调小可快速出结果
video_max_attempts = 2        ; 单站最多尝试几条播放线路
ffprobe_timeout = 20          ; 单次 ffprobe 超时；低配机低于 15 容易误判
enable_4k = true              ; 4K 线路探测
4k_exclude_cms = true         ; CMS 整站不参与 4K 探测
4k_sample_limit = 30          ; 本轮最多探测多少个站（0=不限），优先线路名带 4K 标签的站
4k_title_probe = true         ; 4K 只用片名 search→detail 探测；不再取站点列表首个影片
4k_test_titles = 空枪,走马上任,伟大的长征
4k_title_max = 0              ; 单站最多试几个片名（0=全部）；命中即停
4k_title_timeout = 5          ; 单次 search/detail 读超时
4k_site_timeout = 50          ; 单站 4K 总预算，覆盖多个片名的 search/detail
4k_phase_timeout = 600        ; 整个 4K 阶段兜底预算，到点退出不再卡死
4k_last_fallback = true       ; 片名未确认时，用一条 play_url 最后兜底
video_4k_parallel = true      ; 视频测速与 4K 目标不重叠时并行；性能受限环境卡顿可改 false
t4_thread_pool = 4            ; T4 remote/direct 独立并发，不再共用视频测速线程
parallel_probes = true        ; parse/live 是否并行；本机 12 线程建议 true
enable_probe_cache = true     ; 复用上一轮探测结果
cache_ttl_hours = 48          ; 缺失站点兜底复用时长
cache_same_site_ttl_hours = 72 ; 同 key 指纹未变时复用核心结果；0=关闭
cache_speed_ttl_hours = 48    ; 复用站点多久刷新一次测速；0=不单独刷新
cache_4k_ttl_hours = 168      ; 复用站点多久刷新一次 4K；0=不单独刷新
; 失败不会覆盖 last-good：测速/4K 刷新失败时保留上次成功值，
; 只有 ok/below_threshold（测速）或 ok（4K）才推进 last_speed_ts/last_4k_ts
parse_keep_unverified = true  ; 保留未能完成功能验证但 HTTP 可达的解析器
parse_strict = false          ; true 时只保留功能验证成功的解析器；本机建议 false，避免 0 alive 时整批删除
browser_sniff = true          ; 直链正则失败时用 Chrome 兜底
browser_sniff_workers = 3     ; 每个 worker 一个 Chrome；本机 3，性能受限环境 1
browser_sniff_timeout = 10    ; 单页面浏览器嗅探超时
; 脚本源首次超时后用更长预算复测；404/语法错误不重试
retry_on_timeout = true
retry_timeout = 50

[spider_probe]
enable_py = true              ; py 源真测活
enable_js = true              ; js 源真测活，需要 Node
enable_jar = true             ; jar 静态结构校验
batch_size = 6                ; 每个子进程打包几个源；1=每站一进程，Windows 上 6 可省约四成启动开销
drpy2_fallback =              ; 可选：drpy2 主地址返回 m3u8/HTML 时的备用驱动 URL；空=不启用

[other]
alias_add_type_suffix = true  ; 改名时是否追加 [jar]/[py]/[js]/[t4]/[cms] 后缀
rewrite_local_path = relative ; jar/api/ext 改写成本地缓存：false / relative / url（见下节）
rewrite_base_url =             ; mode=url 时的发布根地址，如 https://sub.example.com
asset_gc_rounds = 2            ; 连续 N 轮无导出引用才回收已下载资源；0=只统计不删除

[scheduled_task]
update_mode = interval        ; interval 或 time
update_interval_hour = 24     ; interval 模式间隔小时
cron_time_list = 03:00,15:00  ; time 模式的时间点
```

### 本地路径改写（`rewrite_local_path`）

三档取值（`config_loader._norm_rewrite_mode` 归一化，`true/1` 等同 `relative`）：

| 取值 | 导出里的 `jar` / `api` / `ext` | 适用场景 |
|---|---|---|
| `false` | 保持原始网络地址 | 产物给公网客户端，又不发布本地资源 |
| `relative` | `../spider/jar/xxx.jar`、`../spider/js/ext/xxx.js`（相对导出文件所在目录） | 客户端能读到同构的 `output/` 目录（本地/内网 HTTP 同源部署） |
| `url` | `rewrite_base_url` + `/spider/jar/xxx.jar`（绝对地址） | GitHub Actions / 公网 HTTP：资源由仓库或站点对外提供 |

当前 `config/config.ini` 是 `relative`；配 `url` 时必须同时填 `rewrite_base_url`（末尾不带 `/`，指向 `output/` 对外暴露的根，如 `https://sub.example.com` 或 `https://raw.githubusercontent.com/<owner>/<repo>/main/output`）。

细节：

- 时机在改名（alias + 类型后缀）**之后**，写进 JSON 的就是最终值；`relative` 档的 `../` 层数按导出文件实际所在目录计算（`output/tvbox/*.json` → `../spider/...`），换模板目录也不会写错；只改本轮**真下载到本地**、`additional` 里有 `jar_path` / `js_path` / `py_path` / `probe_ext[].path` / `jar_ext[].path` 的站点；
- 本地文件不存在或校验不通过就不改（保持原 URL，避免导出死链），日志里计入"校验拒绝 / 回退上游URL"；
- `jar` 形如 `url;md5;xxx` 时保留 md5 段，命中同名文件还会校验 md5；`api` 只改 js / py 脚本源的脚本地址，CMS / T4 的接口地址不动；`ext` 多个链接逐个替换，未下载到的片段原样保留；
- 每个任务会打日志：`任务[xxx] 本地引用：jar N / api N / ext N 个，校验拒绝 N 个，回退上游URL N 个`，并汇总到 `output/report/local_refs.md`；
- 资源文件名按内容寻址：`<sha256 前 8 位>_<原文件名（中文转拼音、英文原样）>.<ext>`，名字与站点无关；字节相同的 jar/js/py/ext 只下载一份，多个站点共用同一文件；连续 `asset_gc_rounds` 轮没有导出引用才回收。

### 解析器与直播深测

```ini
parse_timeout = 8              ; 解析器探测连接/读取超时
parse_thread_pool = 10         ; 解析器总并发
parse_type0_workers = 2        ; type=0 浏览器嗅探独立并发，必须 <= browser_sniff_workers
parse_keep_unverified = true   ; HTTP 可达但未完成功能验证时保留
parse_strict = true            ; 当前 config.ini 是 true（只保留 alive / verified_single，其余统一在探针出口降级成 dead）；代码默认 false，怕误删就改回 false
parse_samples_autorefresh = true ; 样本过期/校验失效时开跑前自动刷新（限时 240s，失败沿用旧样本）
live_timeout = 6               ; 直播源入口读超时
live_thread_pool = 6           ; 直播源并发
live_deep = true               ; 深测活：解析播放列表并验证至少一条频道媒体
live_deep_samples = 3          ; 每组抽测频道数，取首/中/尾
live_deep_timeout = 6          ; 单条播放列表/媒体读超时
live_deep_max_bytes = 524288   ; 播放列表最大读取字节
```

`live_deep=false` 时只验证 `lives[].url` 的 HTTP 连通，这是旧行为；开启后只有至少一条频道媒体真实可读才记 `ok`。入口可达但抽测失败的源会记 `unverified` 并保留，不会直接删除，也不会计入“可用”。

解析器除了探针口径，导出还有第二道门槛：只发 `alive` / `verified_single`，`?v=`/`?vurl=` 这类客户端拼不出 `url=` 的接口不发，`ext.flag` 与全局 `flags` 数组统一归一成标准 token（详见 `docs/解析器池治理-第五十四批.md`）。所以 `parse_keep_unverified=true` 但与 `parse_strict=true` 同开时，`unverified` 仍会被降级；把 `parse_strict` 关掉只会扩宽**内部解析器池**（供官方播放页解析复用），订阅侧仍只发 `alive`/`verified_single`。确实要让未验证项进订阅，需要改 `tvbox_exporter.prepare_export_parses` 的状态白名单（见该文档"回退"）。

`config/config.limit.ini` 默认 `live_deep=false`，低配机需要时可打开，但建议把 `live_deep_samples` 降到 `2`，并确认总耗时可以接受。

### 刷新官方解析器样本

`config/parse_samples.json` 是解析器平台化验活的固定播放页样本。腾讯/爱奇艺/优酷/芒果/B站换页后，旧样本会失效，解析器只能停在 `unverified`。在项目根目录执行：

```bash
# 只校验，不写文件
python -m script.tools.refresh_parse_samples

# 校验通过后原子写回 config/parse_samples.json
python -m script.tools.refresh_parse_samples --write
```

工具需要 Playwright Chrome（amd64）或 Chromium（arm64）可用；浏览器不可用时退出码为 2 且不写文件。只采用“页面能嗅探到媒体，且媒体真实可读”的候选，不会把页面 HTTP 200 当成有效样本。GitHub Actions 另提供 `.github/workflows/refresh-parse-samples.yml`，默认每周一 02:00（Asia/Shanghai）刷新并提交样本，也可在 Actions 页面手动触发。

**自动刷新（默认开启）**：`parse_samples_autorefresh = true` 时，两条路径会自动刷样本，不需要记忆这条命令：

- 工作流开跑前：样本年龄 > 7 天、或某平台 `_validated` 判定失效、或样本文件缺失 → 只刷这些平台，总预算 240s，刷完重新加载继续跑；浏览器不可用或刷新失败则沿用旧样本（日志里是 `[SampleHealth]` 开头）。
- 常驻调度（`--mode scheduler`）：每周一 01:30 全平台刷新一次，预算 600s，与 02:00 的 CI 刷新、03:00 的常规跑批都错开。
- 多条路径都按平台分时间片：5 个平台不会出现"前两个吃满预算、剩下的轮空"，平台按自己上次校验时间最旧优先排序。

部分刷新只验了 1 条候选就失败时不会把整个平台样本剔除（需要 ≥2 条候选全失败才记 `dead=true`），避免带预算的自动刷新误伤可用样本。另外两类失败不计入"样本失效"：浏览器池忙/超时/熔断记 `infra`（判死门槛抬到 3 条），上一轮 7 天内该平台刚验过有效、这轮全失败则记 `suspect`（多半是站点临时限流）。常用参数：

```bash
# 只刷指定平台，带预算（秒）
python -m script.tools.refresh_parse_samples --write --platforms qiyi,youku --budget-seconds 120
# 在工作流进程内调用时加 --keep-browser，避免关掉主流程复用的浏览器单例
```

**候选池**：`config/parse_samples_pool.json` 存每个平台最多 8 条备选播放页。刷新时先验现有样本，凑不满（页面下线）才从池里补位；每次刷新会把用过的候选合并回池，所以池会随跑批自然变厚。哔哩哔哩有公开热门接口，可自动补：

```bash
python -m script.tools.harvest_sample_candidates --write          # 默认只补 bilibili
python -m script.tools.harvest_sample_candidates --platforms bilibili --limit 8 --write
```

其他平台（腾讯/爱奇艺/优酷/芒果）的播放页链接都是 JS 渲染、无稳定公开接口，靠 probe 缓存积累或手工加进池里。刷新过程会落 `output/sample_health_last.json`（最新一次）和 `output/sample_health_history.jsonl`（最近 200 次），便于判断"探测结果是不是被样本拖累"。

> 上面的值取自当前 `config/config.ini`；调参后以实际文件为准。

> `config.ini` 里如果填了 GitHub token，不要把真实 token 提交到公开仓库；建议使用低权限 token，并保持仓库私有。

> 排查逐站过滤/浏览器超时时设置环境变量 `TVBOX_LOG_LEVEL=DEBUG`；正常运行保持默认 `INFO`，导出过滤和超时明细不会再刷满日志。

## 4. 输出文件

默认输出到 `output/`：

```text
output/
├── tvbox/          # TVBox 订阅 JSON
│   ├── full.json   # 全量，probe_level=0，CatVodJsSpider=false（含全部 js 类型）
│   ├── tvbox.json  # 影视分类，probe_level=700，改名
│   ├── clean.json  # 严格可用，probe_level=700
│   ├── 4k.json     # 实测 4K 站点
│   ├── js.json     # js 专档，CatVodJsSpider=false（要只留 catvod ABI 就改成 true）
│   ├── py.json
│   ├── cms.json     # CMS 站，speed_min_kbps=150
│   ├── tiny.json    # demo.txt 关键词精简版
│   ├── iqiyi.json   # 只含在爱奇艺真出流的解析器（ParsePlatform=qiyi，无站点）
│   └── youku.json   # 只含在优酷真出流的解析器（ParsePlatform=youku，无站点）
├── moontv/
│   ├── moontv.json
│   └── moontv_encode.json   # base58 编码版
├── spider/
│   ├── py/                 # py 源源码、py/ext/ 附属文件、cache/
│   ├── js/                 # js 源、js/ext/ 附属文件、cache/
│   └── jar/                # jar 源、jar/ext/ 附属文件、cache/
│                           #   正式资源按内容寻址命名 <sha256前8位>_<原文件名拼音或英文>.<ext>，重复文件只存一份
├── report/
│   ├── local_refs.md       # 本轮本地引用改写统计（改写成功/校验拒绝/回退上游URL）
│   └── parses_audit.md     # 解析器审计：状态分布、平台维度、导出候选、未导出原因
├── cache/
│   ├── probe_cache.jsonl    # csp/cms 探测缓存（一行一个站点，增量追加）
│   ├── subsource_last_good.jsonl # 订阅源 last-good 原文兜底
│   ├── grep_cooldown.txt    # GitHub 搜索冷却记录
│   └── spider_py_work/      # py 爬虫运行时缓存
├── sample_health_last.json      # 最新一次官方样本健康检查
└── sample_health_history.jsonl  # 最近 200 次样本健康检查
```

`output/tvbox` 里的文件由 `config/export.json` 决定，不是固定名单；删掉某个任务就不会再生成对应文件。本地运行时旧任务留下的历史文件不会自动清理，需要时手动删掉 `output/tvbox` 下多余文件。

以下文件**不受 `export.json` 控制、每轮都会生成**：

- `output/moontv/moontv.json` + `moontv_encode.json`：只取 CMS（`type=1`）站点，key 重排为 `api_1...`，`detail` 取 API 的 scheme+host；`moontv_encode.json` 是同一份内容的 base58 编码。
- `output/report/local_refs.md`：`rewrite_local_path` 不为 `false` 且本轮有改写记录时生成，每个任务一行，统计成功数、校验拒绝数、回退上游 URL 数（`false` 档不会写这个文件）。
- `output/report/parses_audit.md`：每轮解析器探测后生成，记本轮所有解析器的 `parse_status` 分布、`parse_platform_status` 平台维度、哪些进订阅、哪些被剔除及原因。想查"为什么某平台没有可用解析器"先看这里。

`iqiyi.json` / `youku.json` 是**平台专用解析器清单**：只有 `parses`，`sites`/`lives` 为空（用 `config/template/template.parses.json` 空壳模板），内容为该平台 `parse_platform_status=ok` 的解析器。适合与主订阅配合排查解析器，不适合单独当完整配置用。删掉这两个任务就回到旧行为。

`--http` 时静态服务根目录就是 `output/`，所以订阅地址形如 `http://<host>:8000/tvbox/tvbox.json`、`http://<host>:8000/moontv/moontv.json`。

`output/spider` 下三个目录各自带 `ext/`（`py/ext`、`js/ext`、`jar/ext`）和 `cache/`；正式目录里的资源按内容寻址命名（`<sha256前8位>_<原文件名拼音或英文>.<ext>`，与站点无关），字节相同的资源只存一份、被多个站点共用；`cache/` 里的下载临时文件是 `<URL md5前8位>_<文件名>.<ext>`，可随时安全删除。

### 4.1 站点去重与 `key#2`

去重不看 `key`，看**内容身份**（`script/utils/dedup_identity.py`）：

| 集合 | 身份 |
|---|---|
| csp（type 3/4） | `type + 归一化 api + jar + ext`（jar/ext 不同不合并，`csp_XBPQ` 这类占位 api 的多条会全部保留） |
| cms（type 0/1） | `type + 完整归一化 api`（含 path/query，不是只用域名） |
| live / parse | `type + 归一化 url`；parse 额外区分是否带 `ext` |
| doh / rules / ads / flags | 名称+URL+IP 集合 / canonical 字段 / canonical 值 |

归一化统一大小写、默认端口、`https://https://`、query 顺序，并把 `token/sign/expires/ts` 等易变参数从身份里剔除（输出字段保留原值）；GitHub 镜像地址（`gh-proxy.com` / `ghfast.top` / `ghproxy.*`、`cdn.jsdelivr.net/gh/...`）先还原成同一个 raw 地址再比较。

冲突处理：

- 同一身份、不同 key → 合并成一条，保留探测分更高的那条，其余 key 记进内部 `dedup_aliases`（不输出）；
- 同一 key、不同源（不同订阅把"豆瓣"指到不同实现）→ **两条都保留**，导出时后一条自动改名 `key#2`、`key#3`，不再静默丢源；
- 三层生效：Filter 层（新站先到先得，缓存复用重复项丢弃）、探测后 `probed + reused` 合并层、导出层（切片前身份去重 + 模板合并后 key 唯一性兜底）。

每轮结束会打一行 `集合身份去重统计：sites: 原始N → 身份去重M（合并K），key冲突X，导出改名Y；parses: …`。所以订阅里出现 `豆瓣#2` 是**预期行为**，代表同 key 的另一份源被保留；如果客户端按 key 记忆播放历史，这些改名条目会被当成新站。

### 4.2 T4（type=4）和 CMS 的接口区别

`type=4` 不等于 CMS，`T4Probe` 会先按响应内容分四类再决定怎么调用：

| 形态 | 判定 | 调用方式 |
|---|---|---|
| remote | 响应以 `{` / `[` 开头 | **与 MacCMS 相同**：`?ac=list` 取分类 → `?wd=关键词` 搜索 → `?ac=detail&ids=<vod_id>` 取播放 |
| direct | `Content-Type: video/*`、`#EXTM3U`、`.m3u8/.mp4/.flv` 结尾 | api 本身就是播放地址，直接测速 |
| page | `<!doctype>` / `<html>` / `<body` | HTML 播放页，先嗅探 m3u8/mp4 |
| config | JSON 里是 `sites/urls/spider` | 是 TVBox 配置清单，不是采集接口，判 0 分 |

即使同为 remote，实现上也和 `CmsProbe` 有差异：T4 只解析 JSON（不解析 type=0 的 XML）、搜索只试 `wd`（不试 `search`）、detail 只试 `ids`（不试 `id`）、不做"`ac=list` 只回 class 时拉首分类列表"的兜底，可用判据是**分类可读 + 搜索有结果**（detail 直链非必需）。导出侧 `SiteType` 把 `cms` 与 `t4` 分开，见第 5 节。

## 5. export.json 怎么写

一个任务示例：

```json
{
  "FileName": "tvbox.json",
  "SiteType": ["jar", "py", "js", "cms", "t4"],
  "SiteClass": ["影视"],
  "DemoFile": "",
  "probe_level": 700,
  "CatVodJsSpider": true,
  "sites_csp_num": 9999,
  "sites_cms_num": 9999,
  "parses_num": 5,
  "lives_num": 0,
  "Rename": true
}
```

| 字段 | 说明 |
|---|---|
| `FileName` | 输出文件名，写在 `output/tvbox/`；空值任务会被跳过 |
| `SiteType` | `jar`（csp.jar 非空）/ `py`（api 以 `.py` 结尾）/ `js`（api 以 `.js` 结尾）/ `cms`（CmsSite）/ `t4`（csp.type=4）；空数组表示不过滤类型（此时仍会剔除 api 为空的 CMS） |
| `SiteClass` | 按 `siteclass.txt` 的分类筛选；空数组表示不筛 |
| `DemoFile` | 关键词文件名（相对 `config/`），按该文件内容模糊筛 `name` 并排序 |
| `probe_level` | 最低探测分；0 全收，700 严格可用，630 允许缺 search |
| `allow_partial` | 是否让 `probe_tier=partial` 的站越过 `probe_level`（partial = detail/play 实测通过、search 明确未测，如 `searchable=0`）；默认 `false` |
| `sites_csp_num` / `sites_cms_num` | 数量上限；`0` 表示清空，`null` 或省略表示不限 |
| `parses_num` / `lives_num` | 解析器/直播数量上限，同上 |
| `ParsePlatform` | 可选，平台 token（`qiyi`/`youku`/`qq`/`mgtv`/`bilibili`…）。设置后只导出 `parse_platform_status[该平台]=ok` 的解析器，且**不合并模板里的手工解析器**（模板条目通常是别的平台专用，会被平台过滤干掉）；配合 `template/template.parses.json` 可产出"只有解析器"的平台专用文件 |
| `TemplateFile` | 每个任务独立指定模板；相对 `config/` 或绝对路径；未设置、空值或空白值使用默认 `template.json`；指定文件不存在或 JSON 非法时该任务报错跳过，不影响其他任务 |
| `Rename` | 是否按 `alias.txt` 改名并追加类型后缀（后缀受 `[other] alias_add_type_suffix` 控制）；省略或 `null` 视为 `false` |
| `speed_min_kbps` | 只保留实测吞吐不低于该值的站；没测速的非直连源会放行 |
| `only_4k` | 只保留实测宽度 ≥3000 的站 |
| `only_4k_label` | 只保留线路名带 4K 标记、但实测未达 3000 的站；与 `only_4k` 同开取并集 |
| `CatVodJsSpider` | js 源类型开关（布尔，省略时按 `true` 处理）。`true` 只导出 **catvod ABI spider** 类型的 js 源（`class extends Spider` / `globalThis.spider` / 函数对象 `export default { init, home, ... }`）；`false` 不过滤，导出全部类型 js 爬虫源（含 drpy、含 ESM） |

> 上面的字段是 `TvBoxExporter` 的完整口径（`script/model/export_task_model.py`）。`moontv/*` 不在 `export.json` 里配置，见第 4 节。

平台专用文件的最小写法（只有解析器，不带站点）：

```json
{
  "FileName": "iqiyi.json",
  "ParsePlatform": "qiyi",
  "TemplateFile": "template/template.parses.json",
  "sites_csp_num": 0,
  "sites_cms_num": 0,
  "parses_num": 5,
  "lives_num": 0
}
```


> `CatVodJsSpider` 只作用于 js 源，py/jar/cms/t4/live/parse 不受影响；判定不出的 js 源按"未知"放行并单独计数，不会因为判不出就删站。探针把结果写进站点 `additional`：`probe_js_flavor` / `probe_js_type`（`catvod_abi` / `drpy` / `unknown`）、`probe_js_variant`（`esm-lite` / `esm` / `classic` / `spider`）、`probe_js_syntax`（`esm` / `cjs`）、`probe_catvod_js_spider`（`true` / `false` / `null`）、`probe_client_compat`（与 `probe_js_flavor` 同值）、`probe_flavor_evidence`。
>
> 打标只分两类（第三十七批）：**catvod ABI spider** 与 **drpy**（drpy 经典版与 core-lite ESM 版都归 drpy）。`syntax` 仍记录供排障，但不决定导出。

> 当前 `video_only_cms=true` 时只有 CMS 类站点会产生实测速度；非 CMS 站点标记为 `skipped`，`speed_min_kbps` 过滤会按“未测速放行”处理。

## 6. Docker 部署

```bash
# x86 / ARM 通用（本机原生架构）
docker compose up -d --build

# ARM64 专用
docker compose -f docker-compose.arm64.yml up -d --build
```

服务器只拉镜像、不构建：

```bash
cp .env.example .env
vi .env    # 设置 TVBOX_IMAGE=ghcr.io/<owner>/tvbox-source:latest
docker compose -f docker-compose.deploy.yml pull
docker compose -f docker-compose.deploy.yml up -d
```

更完整的镜像构建、GHCR、多架构说明见 `DOCKER.md`。

`docker-compose.yml` 已把 `./config`、`./output` 挂到容器内，改配置或取导出结果直接操作本机目录即可；容器默认跑 `--mode schedule`，单次运行在 compose 的 `command` 里改成 `["--mode", "once"]`。

镜像内置 `live_deep` 深测活能力，默认跟随 `config.ini` 的 `live_deep=true`；`docker-compose.limit.yml` 加载 `config.limit.ini`，其中 `live_deep=false`，需要时再打开。深测会让 LiveProbe 从约 40~50 秒增加到约 130 秒（135 条源、并发 6 的实测量级），低配机建议保持关闭或把 `live_deep_samples` 设为 2。

容器内刷新官方解析器样本（需要镜像里的 Chrome/Chromium）：

```bash
docker compose run --rm --entrypoint python tvbox-source \
  -m script.tools.refresh_parse_samples --write
```

3 核/6GB 的 PVE 虚拟机用 `docker-compose.limit.yml`：它会加载 `config/config.limit.ini`（不覆盖本机 `config.ini`），amd64 安装 Chrome、arm64 安装 Chromium，但只开 1 个 worker，并把并发压低、超时放宽。准确率优先时不要用本机高并发配置去跑低配容器，否则 CPU 排队会让正常站点超时被误删。

## 7. GitHub Actions

仓库当前有三个 workflow：

- `.github/workflows/docker.yml`：构建 `linux/amd64` + `linux/arm64` 镜像并推 GHCR；push `main/master`、`v*` tag 和每月 1 日定时重建，配置 `DEPLOY_ENABLED` 变量和 `DEPLOY_*` secrets 后可 SSH 部署到服务器（只有 push 到 `main/master` 才部署，定时重建不会自动重启生产容器）。
- `.github/workflows/run.yml`：定时执行 `--mode once`，也支持在 Actions 页面手动触发。每轮先清空 `output/tvbox`、`output/moontv`，运行成功后把这两个目录和 `output/spider/py`、`output/spider/js`、`output/spider/jar`（不含各自的 `cache/`）提交回仓库，同时上传产物和运行日志 artifact，保留 14 天。Playwright Chrome 走 Actions 缓存，依赖文件不变时不再重复下载。
- `.github/workflows/refresh-parse-samples.yml`：每周一 02:00（Asia/Shanghai）或手动触发，执行 `python -m script.tools.refresh_parse_samples --write`，只有样本变化时才提交 `config/parse_samples.json`；日志作为 artifact 保留 14 天。

`run.yml` 默认每天 `03:00`、`15:00`（Asia/Shanghai）运行；要改频率就改 workflow 里的 cron。GitHub Actions 的 `GITHUB_TOKEN` 提交不会再次触发 workflow。

手动单次运行：Actions 页面选择 `Run TVBox source (schedule)` → `Run workflow`。当前 workflow 没有额外输入项，清空旧产物和提交结果的行为固定在 workflow 文件内。手动刷新样本：选择 `Refresh parser samples` → `Run workflow`。

## 8. 常见问题

| 现象 | 排查 |
|---|---|
| 没有生成任何文件 | 先看 `config/export.json` 是否存在且 `export` 数组非空；再看日志里的 Export 阶段 |
| js 源全部被跳过 | `spider_probe.enable_js=true`；`node -v` 能执行；Node 建议 22 |
| 所有站都没有速度 | 检查 `ffprobe -version`；`open_speed_test=true`；`FFPROBE_BIN` 是否指向正确路径；以及 `video_only_cms` 是否把非 CMS 站点排除了 |
| 非 CMS 站没有速度 | 正常；`video_only_cms=true` 时只测 CMS，其他类型会标为 `skipped`，导出时按“未测速放行”处理 |
| 4K 文件为空 | 需要 `enable_4k=true`、`4k_title_probe=true` 且 `4k_test_titles` 非空；站点 `probe_level >= 700` 或线路名带 4K 标签；`4k_exclude_cms=true` 时 CMS 会整站跳过；4K 判定看片名搜索出的线路实测宽度 ≥3000，片名搜索未确认 4K 时才用 `play_url` 做最后兜底 |
| 升级后 4K 站点暂时变少 | 旧版按线路池确认的 4K 缓存会在加载时清空并置 `last_4k_ts=0`，强制按新片名算法重测；这是准确性优先的预期行为，首轮跑完会按新算法重新确认，旧结果只保留 `legacy_4k_status/legacy_4k_source` 审计 |
| 同站测速/4K 刷新失败后仍保留旧值 | 正常；失败结果不会覆盖 last-good，`last_speed_ts/last_4k_ts` 不推进，`*_refresh_failed` 标记失败原因，6 小时后才再次刷新 |
| 站点越来越少 | 看 `cache_ttl_hours`；缺失站点会被缓存兜底，过期后重测；`cache_same_site_ttl_hours` 控制同站点热缓存；黑名单/站点分类也会影响 |
| 跑得太慢 | 先保持 `video_only_cms=true`，设 `video_sample_limit=200`、`enable_4k=false`、减小 `subscribe.txt`；再逐步加回 |
| 脚本源测活启动开销大 | `spider_probe.batch_size` 默认 6，一个子进程跑 6 个源，Windows 上省掉约四成 spawn+导入时间；改成 1 回到每站一进程。上轮超时/慢源会自动单站跑，不会拖长整批 |
| 改代码前想留退路 | `python -m script.tools.backup_snapshot --tag 说明` 会在 `backup/rollback-<时间戳>-<说明>/` 下快照 `script`、`config`、`.github`、`README/DOCKER`，并写 `_MANIFEST.json`（含每个文件 sha1）；`--list` 查看已有快照 |
| 解析器大量 `unverified` | 先看 `parse_error` 和 `parse_tried`：多为无浏览器、样本失效或官方平台限制；安装 Playwright 后 type=0 才能真嗅探；样本失效时执行 `python -m script.tools.refresh_parse_samples --write` |
| 订阅里的解析器比往轮少 | 正常。导出侧只放行 `parse_status=alive/verified_single` 的解析器（其余进 `output/report/parses_audit.md` 的"未导出项"），并且 `?v=` / `?vurl=` 这类客户端拼不出 `url=` 的接口会被剔除。日志里 `解析器导出门槛：输入 N 条，可用 K 条（…）` 就是这一步的账；想要更宽的池子把 `parse_strict` 改 `false` |
| 有 20 多条解析器仍解不了爱奇艺/优酷 | 先看 `parses_audit.md` 的"平台维度"：没有 `qiyi: ok>` / `youku: ok>` 就说明本轮没有在该平台真出流的解析器，客户端再怎么选也选不到。另外 `ext.flag` 与配置 `flags` 数组已统一归一成标准 token（`爱奇艺`/`iqiyi` → `qiyi`，`优 酷` → `youku`），客户端按 flag 匹配时不会再因异体名失配；官方页本身有 DRM/登录/地区限制，无会员/无 Cookie 时 success 率先天低 |
| 模板里的解析器怎么排到后面了 | 第五十四批起本任务产出的解析器排在队首、模板手工条目（如 QQTV 系列腾讯专用）排在队尾，避免客户端每条视频都先试错模板解析器 |
| 源报 `driver_not_js` | 订阅里的 js 驱动地址返回的不是 JS（m3u8/HTML/JSON），坏缓存会被自动删除；上游把驱动换掉时配 `spider_probe.drpy2_fallback` 指定一份可用 drpy2 |
| drpy2 源 `home` 返回 `{"class":[]}` 或报 `getMubans` | drpy2 3.9.52+ 的 ESM 驱动要 import 同目录的 `drpy-core-lite.min.js`。探针会先按驱动里的相对 import 把兄弟依赖下到同一缓存目录（站点 `probe_js_siblings`）；缺失时 runner 回退内置 `script/vendor/node_runner/lib/drpy-core-lite.min.js`（真实版，708KB，导出 cheerio/模板/CryptoJS/pako 等 13 个符号），再退到 `drpy-core-lite.compat.js`（只含 cheerio + 模板 的极简兼容层）。两路都失败才判站点问题 |
| 想知道某个 js 源是什么类型 | 看站点 `additional` 的 `probe_js_type`：`catvod_abi` = CatVod ABI spider（FongMi 5.x 也认这一类）；`drpy` = drpy2 模板源（经典版/ESM 版都算，只有自带 drpy 引擎的内核能跑）；`unknown` = 判不出（导出按放行处理）。导出侧用任务字段 `CatVodJsSpider` 控制（默认 `true` = 只导 catvod ABI） |
| 官方平台源停在 B、错误是 `parser_no_url`/`no_parser_for_platform` | 解析器池里没有该平台 flag 的解析器。现在会用"声明了 flag"的解析器兜底解析，但只写 `probe_parser_unconfirmed`（证明可解析、不判可用），要真正升级需这类解析器通过 ParseProbe 验活 |
| 直播源大量 `unverified` | 正常兜底：入口可达但抽测频道未证明媒体可读。先看 `live_reason` 是 `media_http_0`、`hls_http_404` 还是 `deep_not_playlist`；必要时增大 `live_timeout` / `live_deep_timeout` 或减少 `live_deep_samples` |
| 直播源深测太慢 | `live_deep=true` 会读取播放列表并抽测频道，135 条源约 130 秒（并发 6）；低配环境保持 `live_deep=false`，或把 `live_deep_samples` 设为 2 |
| 解析器被误删 | 检查 `parse_strict`。代码默认 `false`（保留 `alive/unverified/blocked`，只删 `dead`），但**当前 `config.ini` 是 `true`**（只留 `alive` / `verified_single`）。alive 数量异常少时先改回 `false` 看内部池是否回升；注意订阅侧始终只发 `alive` / `verified_single` |
| 官方平台页测速失败 | 检查 `parses` 中该平台是否配置了带 `ext.flag` 的解析器；`VideoProbe/FourKProbe` 会先按 `flag` 调解析器（如 `qiyi/qq/youku/mgtv/bilibili`），解析失败才退回页面嗅探 |
| 改名没生效 | `Rename=true`；`alias.txt` 的匹配词必须和原 `name` **完全一致** |
| 订阅里出现 `xxx#2`、`xxx#3` | 正常。同 key 但接口/文件不同的源都被保留了，导出时后到者加序号（见 4.1）；只想要一条就在上游订阅里剔掉重复源 |
| 站点数量比升级前少 | 正常。内容身份去重会把"同一接口不同 key""同一文件不同 URL"合并成一条；日志里 `集合身份去重统计` 的"合并 K"就是减少量 |
| 改了 `rewrite_local_path=url` 但导出还是源地址 | `rewrite_base_url` 必须非空（末尾不带 `/`，指向 `output/` 的对外根）；且只有本轮下载成功的站点才改写，日志里的"回退上游URL"数量就是没改写成功的条数 |
| 默认档里 js 站很少 | 正常。`CatVodJsSpider=true` 只留 catvod ABI spider，而现在流通的 js 源绝大多数是 drpy 模板源；要 js 大包用 `full.json` / `js.json`（两者是 `false` 档） |
| 某站分类/详情/搜索都 ok，只有 `play=fail` | 先看 `probe_notes.play` 的具体语义：`直链不可达：http 404` 是源侧文件已删；`url 为空且无嗅探标记` 是驱动自己解析失败却返回空；`页面 http 404` 是播放页没了；`parser_no_url` 是站是网页线路但解析器池里没有该平台可用解析器。这类站多半是上游后端失效，不是探针误判（典型案例见 `docs/影探站点探测失败分析-分析批.md`） |
| js 规则报 `Unexpected token '<'` / `JSON.parse` 失败 | 规则里的 `host` 返回了 HTML（403/404 页面或域名停用），drpy 把 HTML 当 JSON 解析。换规则 host、换镜像域名，或等上游更新规则；探针侧无法修 |
| 想确认某站是"源死"还是"没测出来" | 看 `probe_steps`：前四步（home/category/detail/search）全 ok 只有 play 挂，基本是源侧播放链断；如果连 category 都挂，多半是 API 域名/接口不可用 |
| `output/moontv/*`每轮都有，删了又生成 | 正常。这两个导出器不读 `export.json`，固定每轮产出；不想要就把 `main_workflow` 里的 `MoonTvExporter`注释掉（改代码），或导出后自行删除 |
| 开了 `rewrite_local_path` 后客户端提示找不到源 | `relative` 只适用于"客户端能访问同一份 `output/` 目录"的场景；产物上 GitHub / CDN / 公网 HTTP 时改用 `url` 并填好 `rewrite_base_url`（或退回 `false` 保留源地址），否则 `../spider/...` 在别人机器上不存在 |
| 9978 端口被占用 / 提示端口冲突 | 本地代理只影响 `proxyUrl` 类源的验证，程序会自动回退随机端口（`SD_PROXY_BASE`）；想固定端口先释放 9978，或忽略——探测仍会按实际端口走 |
| 想用另一份配置跑一次 | 设环境变量 `TVBOX_CONFIG_INI=/path/to/other.ini`，`config/` 下的其他文件路径不变（Docker limit 镜像即此用法） |
| 日志太多 / 想知道某站为什么被过滤 | 默认 `INFO` 只打汇总；排查时 `TVBOX_LOG_LEVEL=DEBUG` 再跑，逐站过滤与超时明细才会出现 |
| 推到远端仓库时体积暴涨 | 仓库没有 `.gitignore`，`backup/`（每份快照约 18 MB）和 `output/` 都会进提交；提交前自行排除，或用 `git add` 时只挑 `script/ config/ docs/` 等源码目录 |

## 9. 探测结果字段速查

站点的探测结果都写在 `output/cache/probe_cache.jsonl` 里每个 `site.additional` 下，排查时按下面几个字段看就够：

| 字段 | 含义 |
|---|---|
| `probe_kind` | 站点类型：`py` / `js` / `jar` / `cms` / `t4` / `live` / `parse` |
| `probe_level` | 统一计分（0~1000 量级）；`probe_level=700` 是严格可用线，`630` 允许缺 search |
| `probe_grade` / `probe_status` | `A/B/C/D` 与 `ok/b/c/...` 的粗档，和 level 同源 |
| `probe_steps` | 分步结果，键为 `home/category/detail/play/search`，值为 `ok` / `fail` / `nt`（未测） |
| `probe_notes` | 每步失败或成功的一句话原因，排查先看这里 |
| `probe_bits` | 位图 `{u,b,sig}`，`sig` 形如 `DPS:101 HC:11`，`DPS` 是详情/播放/搜索通过位，`HC` 是首页/分类通过位 |
| `probe_tier` | `verified` / `partial` / `failed`，是否达到可用档 |
| `probe_msg` | 汇总行，形如 `DPS:101 HC:11 level=530 grade=B tier=failed` |
| `probe_errors` | 结构化错误，如 `{"play_parser": "parser_no_url"}` |
| `t4_kind` | type=4 站点的响应形态：`remote` / `direct` / `page` / `config`，以及 `invalid` / `private` / `network_error` / `http_error` 这类直接判负的原因 |
| `dedup_aliases` | 内部字段：被合并掉的同身份其它 key（不写进导出 JSON，只用于排查"站点怎么少了"） |
| `dedup_key_conflict` | 内部字段：`true` 表示同 key 存在另一份不同源的站点，导出时会改成 `key#2` |
| `probe_js_type` / `probe_js_flavor` | js 源类型：`catvod_abi` / `drpy` / `unknown` |
| `probe_js_variant` | js 子形态：`esm-lite` / `esm` / `classic` / `spider` / `lib` |
| `probe_js_syntax` | `esm`（有 `import ... from`）/ `cjs`（传统脚本），只作排障 |
| `probe_catvod_js_spider` | `true`=catvod ABI、`false`=drpy、`null`=判不出（导出放行） |
| `probe_js_siblings` | 该 drpy 驱动补下的兄弟依赖文件名列表（如 `drpy-core-lite.min.js`） |
| `js_path` / `py_path` | 驱动/脚本的本地缓存路径；缓存里可能是 WSL 形态 `/mnt/e/...`，程序会还原成本机盘符再读 |
| `live_reason` | 直播源未验证原因：`media_http_0` / `hls_http_404` / `deep_not_playlist` 等 |
| `parse_status` | 解析器总状态：`alive` / `verified_single` / `unverified` / `blocked` / `dead` 等；只有 `alive`/`verified_single` 会被导出 |
| `parse_platform_status` | 解析器分平台状态：`{qiyi: ok, youku: needs_login, qq: no_media}`，取值 `ok/needs_login/key_invalid/blocked/timeout/no_media`；导出平台文件按它过滤 |
| `parse_keep_reason` | 统一保留策略把条目降级时写入的原因（如 `strict_drop:probe_timeout`） |
| `parse_tried` | 逐样本的解析尝试明细，排查"到底哪一步挂了"先看它 |
| `last_speed_ts` / `last_4k_ts` | 上次成功测速/4K 时间；失败不推进，用于 last-good 复用 |

快速看单个站点（Linux/macOS；Windows 把 `python - <<'PY'` 换成 `python -c "..."` 或存成 `check_site.py` 再跑）：

```bash
python - <<'PY'
import json
for line in open("output/cache/probe_cache.jsonl", encoding="utf-8"):
    s = json.loads(line).get("site") or {}
    if "关键字" in str(s.get("name")):
        a = s.get("additional") or {}
        print(s.get("name"), a.get("probe_msg"))
        print(" steps:", a.get("probe_steps"))
        print(" notes:", a.get("probe_notes"))
PY
```

## 10. 代码结构

想在源码里定位问题，按目录找：

```text
script/
├── main.py                 # 总入口：解析 --mode/--http 参数，拉起 9978 本地代理，分发 once/schedule
├── entry/                  # cli.py（once 包装，收尾回收浏览器）、scheduler.py（apscheduler 调度）
├── config/                 # config_loader.py（读 config.ini → AppSettings）、settings.py（全部配置字段）
├── workflow/               # main_workflow.py（run_once 四阶段编排）、scheduler_workflow.py（定时+样本刷新）
├── model/                  # site_model（CspSite/CmsSite 及 to_dict）、parse/live/extra/export_task 模型
├── service/
│   ├── crawler/            # 订阅抓取、GitHub 搜 CMS、订阅源 last-good 缓存
│   ├── filter/             # 黑名单、内容身份去重、站点分类、解析器黑名单
│   ├── probe/              # 各探针：cms/jar/script(js|py)/parse/live/t4/video/fourk + score 计分
│   │                       #   + probe_cache 增量缓存 + asset_store/asset_index 内容寻址下载与回收
│   │                       #   + js_flavor 打标
│   ├── export/             # tvbox / moontv两个导出器 + exporter_helper（过滤、改名、路径改写）
│   └── http/               # 静态订阅服务（--http，根目录 output/）
├── utils/                  # 日志、HTTP 客户端、浏览器嗅探、URL 安全、播放地址清洗、本地代理等
│                           #   + dedup_identity（身份签名 / URL 归一 / 镜像还原 / 去重合并 / key 唯一化）
├── vendor/
│   ├── base/spider.py      # CatVod ABI 的 Spider 基类（py 爬虫用）
│   └── spider_doctor/      # 脚本真测活内核：pipeline/checker/jar_static + js/py 运行时 + node_runner
└── tools/                  # backup_snapshot（改码前后快照）、refresh_parse_samples（样本刷新）
                            #   harvest_sample_candidates（候选池补位）、seed_parse_verdicts
```

三处最容易看错的地方：

- **探针不等于导出**：探针只往 `site.additional` 写结论（`probe_level`/`probe_steps`/`probe_js_type`/`jar_path` 等），要不要导出由 `export.json` 任务字段决定，排查时先分清"没测出来"和"测出来但被导出过滤掉"。
- **`script/vendor/spider_doctor` 是第三方内核的本地副本**，改动会影响 py/js 真测活语义；只调探测参数请改 `config.ini`。
- **`backup/` 是快照目录**，不参与运行、也不参与导出；仓库当前没有 `.gitignore`，要把源码推到远端时记得先把 `backup/`、`output/` 排除，否则每轮快照都会进提交历史。回退时用 `robocopy` 把快照目录覆盖回项目根即可。

## 11. 文档索引

`docs/` 下是逐批改动记录，想追某个行为为什么变成现在这样，按下面顺序翻：

| 文档 | 内容 |
|---|---|
| `解析器池治理-第五十四批.md` | **当前新增**：解析器出口只放 `alive/verified_single`、平台维度 `parse_platform_status`、`iqiyi.json`/`youku.json`、模板解析器排队尾、flag 归一与 URL 形态准入 |
| `集合去重身份化-第五十三批.md` | **上一批**：sites/parses/lives/doh/rules 等改按内容身份去重，同 key 异源改名 `key#2`，实测 full.json 0 重复 key |
| `本地路径改写-第三十八批.md` | `[other] rewrite_local_path` 初版（jar/api/ext 改本地路径；三档语义见第 3 节，后续批次已扩到 `relative`/`url`） |
| `CatVodJsSpider两类打标-第三十七批.md` | **当前口径**：js 只分 `catvod_abi` / `drpy`，`CatVodJsSpider` 开关语义 |
| `CatVodJsSpider分级-第三十六批.md` | 上一版按 ESM 语法过滤的口径（已过时，保留数据与路径还原修复） |
| `drpy2探测与爬虫分级-第三十五批.md` | drpy2 兄弟依赖三层兜底、A/B 数据 |
| `影探站点探测失败分析-分析批.md` | 一个典型"源侧后端失效导致全挂"的排查样例 |
| `官方平台探测修复落地-第三十四批.md` / `官方平台源探测失败分析-20261206.md` | 官方平台（腾讯/爱奇艺/优酷/芒果）解析器与失败语义 |
| `性能落地与实测-第三十三批.md` / `性能与效率优化分析-20261206.md` | 并发、批处理、缓存性能数据 |
| `ParseProbe*.md`、`官方样本自动刷新闭环-第三十批.md`、`样本刷新分时间片与假阴性修复-第三十一批.md`、`候选池与占位流过滤-第三十二批.md` | 解析器探测与样本刷新 |
| `FongMi运行时兼容性分析.md`、`FongMi运行时兼容性落地.md`、`FongMi运行时边界兼容落地-第N批*.md` | FongMi 运行时对齐（ESM、Cookie 域、openStream、9978 代理、header 持久化等） |


## 12. 特别感谢

本项目直接使用或参考模仿了以下项目的源码、架构思路，在此特别感谢！相关源码版权归原作者所有。

[wulalala66/tvbox-spider-doctor](https://github.com/wulalala66/tvbox-spider-doctor)：使用该项目核心代码并在其基础上进行一些修改

[Guovin/iptv-api](https://github.com/Guovin/iptv-api)：参考模仿其软件框架思路