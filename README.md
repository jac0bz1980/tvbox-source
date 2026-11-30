# tvbox-source 用户使用说明

本项目为个人自用使用AI编写的tvbox源定制工具。

`tvbox-source` 是一个 TVBox 订阅源生成工具：从订阅地址或 GitHub 抓取站点，清洗去重后做连通性、真测活、视频测速和 4K 探测，最后按 `config/export.json` 生成 TVBox / MoonTV 可用的 JSON。

## 1. 运行环境

| 组件 | 要求 | 作用 |
|---|---|---|
| Python | 3.11+，推荐 3.12 | 主程序 |
| Node.js | 18+，推荐 22 | py/js 脚本源真测活 |
| ffmpeg / ffprobe | 测速 / 4K 必需 | 视频测速、4K 探测；`ffprobe` 随 ffmpeg 一起安装 |
| Playwright + Chromium | 可选，推荐安装 | 解析器/播放页无头浏览器嗅探；未安装时自动降级为正则嗅探 |
| Docker | 可选 | 不想装 Python/Node/ffmpeg/Chromium 时使用 |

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

# 可选：安装无头浏览器，用于解析器和播放页嗅探
python -m playwright install chromium
# Linux 服务器（无桌面环境）建议：python -m playwright install --with-deps chromium

# 跑一轮
python -m script.main --mode once

# 常驻定时（读 config/config.ini 的 [scheduled_task]）
python -m script.main --mode schedule

# 定时 + HTTP 静态文件服务（默认 8000 端口）
python -m script.main --mode schedule --http --http-port 8000
```

`--mode once --http` 跑完一轮后不会退出，会继续提供 HTTP 服务；只跑一次就不要加 `--http`。

如果 `ffprobe` 不可用，程序仍能完成抓取和部分探测，但视频测速与 4K 探测会被跳过，相关站点会标成 `ffprobe_missing`。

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
| `parse_samples.json` | 解析器官方平台测试样本；按 `ext.flag` 匹配腾讯/爱奇艺/优酷/芒果/B站 |
| `alias.txt` | 站点改名规则：`新名称,匹配词1,匹配词2,...`，名称需完全匹配 |
| `demo.txt` | `DemoFile` 任务的关键词过滤，按关键词出现顺序排序 |

### 最常改的几项

```ini
[sources]
open_tvbox_subscribe = true   ; 是否读 subscribe.txt
open_github_source = false    ; 是否从 GitHub 搜 CMS 接口

[probe]
open_speed_test = true        ; 视频测速总开关
video_only_cms = true         ; 只测 CMS 类站点；false 时 cms/py/js/t4 有素材的站点都测
video_sample_limit = 0        ; >0 时本轮最多测多少个站，调小可快速出结果
video_max_attempts = 3        ; 单站最多尝试几条播放线路
enable_4k = true              ; 4K 线路探测
4k_exclude_cms = true         ; CMS 整站不参与 4K 探测
4k_sample_limit = 0           ; 本轮最多探测多少个站（0=不限），优先线路名带 4K 标签的站
4k_title_probe = true         ; 现有素材无 4K 时，按片名 search→detail 补采
parallel_probes = true        ; parse/live 是否并行；ScriptProbe 固定在 ParseProbe 之后跑
enable_probe_cache = true     ; 复用上一轮探测结果
parse_keep_unverified = true  ; 保留未能完成功能验证但 HTTP 可达的解析器
parse_strict = true           ; true 时只保留功能验证成功的解析器
browser_sniff = true          ; 播放页正则嗅探失败时用 Chromium 兜底

[spider_probe]
enable_py = true              ; py 源真测活
enable_js = true              ; js 源真测活，需要 Node
enable_jar = true             ; jar 静态结构校验

[scheduled_task]
update_mode = interval        ; interval 或 time
update_interval_hour = 24     ; interval 模式间隔小时
cron_time_list = 03:00,15:00  ; time 模式的时间点
```

> 上面的值取自当前 `config/config.ini`；调参后以实际文件为准。

> `config.ini` 里如果填了 GitHub token，不要把真实 token 提交到公开仓库；建议使用低权限 token，并保持仓库私有。

> 排查逐站过滤/浏览器超时时设置环境变量 `TVBOX_LOG_LEVEL=DEBUG`；正常运行保持默认 `INFO`，导出过滤和超时明细不会再刷满日志。

## 4. 输出文件

默认输出到 `output/`：

```text
output/
├── tvbox/          # TVBox 订阅 JSON
│   ├── full.json   # 全量，probe_level=0
│   ├── tvbox.json  # 影视分类，probe_level=700，改名
│   ├── clean.json  # 严格可用，probe_level=700
│   ├── 4k.json     # 实测 4K 站点
│   ├── js.json / py.json
│   ├── cms.json     # CMS 站，speed_min_kbps=150
│   └── tiny.json    # demo.txt 关键词精简版
├── moontv/
│   ├── moontv.json
│   └── moontv_encode.json   # base58 编码版
├── spider/
│   ├── py/                 # py 源源码、下载缓存和 cache/
│   ├── js/                 # js 源与 cache/
│   └── jar/                # jar 源与 cache/
└── cache/
    ├── probe_cache.json     # csp/cms 探测缓存
    ├── grep_cooldown.txt    # GitHub 搜索冷却记录
    └── spider_py_work/      # py 爬虫运行时缓存
```

`output/tvbox` 里的文件由 `config/export.json` 决定，不是固定名单；删掉某个任务就不会再生成对应文件。本地运行时旧任务留下的历史文件不会自动清理，需要时手动删掉 `output/tvbox` 下多余文件。

## 5. export.json 怎么写

一个任务示例：

```json
{
  "FileName": "tvbox.json",
  "SiteType": ["jar", "py", "js", "cms", "t4"],
  "SiteClass": ["影视"],
  "DemoFile": "",
  "probe_level": 700,
  "sites_csp_num": 9999,
  "sites_cms_num": 9999,
  "parses_num": 50,
  "lives_num": 0,
  "Rename": true
}
```

| 字段 | 说明 |
|---|---|
| `FileName` | 输出文件名，写在 `output/tvbox/` |
| `SiteType` | `jar/py/js/cms/t4`；空数组表示不过滤类型 |
| `SiteClass` | 按 `siteclass.txt` 的分类筛选；空数组表示不筛 |
| `DemoFile` | 关键词文件名（相对 `config/`），按该文件内容模糊筛 `name` 并排序 |
| `probe_level` | 最低探测分；0 全收，700 严格可用，630 允许缺 search |
| `sites_csp_num` / `sites_cms_num` | 数量上限；`0` 表示清空，`null` 或省略表示不限 |
| `parses_num` / `lives_num` | 解析器/直播数量上限，同上 |
| `TemplateFile` | 每个任务独立指定模板；相对 `config/` 或绝对路径；未设置、空值或空白值使用默认 `template.json`；指定文件不存在或 JSON 非法时该任务报错跳过，不影响其他任务 |
| `Rename` | 是否按 `alias.txt` 改名；只有 `alias.txt` 有有效规则时才会追加类型后缀 |
| `speed_min_kbps` | 只保留实测吞吐不低于该值的站；没测速的非直连源会放行 |
| `only_4k` | 只保留实测宽度 ≥3000 的站 |
| `only_4k_label` | 只保留线路名带 4K 标记、但实测未达 3000 的站；与 `only_4k` 同开取并集 |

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

## 7. GitHub Actions

仓库当前有两个 workflow：

- `.github/workflows/docker.yml`：构建 `linux/amd64` + `linux/arm64` 镜像并推 GHCR；配置 `DEPLOY_ENABLED` 变量和 `DEPLOY_*` secrets 后可 SSH 部署到服务器。
- `.github/workflows/run.yml`：定时执行 `--mode once`，也支持在 Actions 页面手动触发。每次先清空 `output/tvbox`、`output/moontv`，运行成功后把这两个目录和 `output/spider/py`、`output/spider/js`、`output/spider/jar`（不含各自的 `cache/`）提交回仓库，同时上传产物和运行日志 artifact，保留 14 天。

`run.yml` 默认每天 `03:00`、`15:00`（Asia/Shanghai）运行；要改频率就改 workflow 里的 cron。GitHub Actions 的 `GITHUB_TOKEN` 提交不会再次触发 workflow。

手动单次运行：Actions 页面选择 `Run TVBox source (schedule)` → `Run workflow`。当前 workflow 没有额外输入项，清空旧产物和提交结果的行为固定在 workflow 文件内。

## 8. 常见问题

| 现象 | 排查 |
|---|---|
| 没有生成任何文件 | 先看 `config/export.json` 是否存在且 `export` 数组非空；再看日志里的 Export 阶段 |
| js 源全部被跳过 | `spider_probe.enable_js=true`；`node -v` 能执行；Node 建议 22 |
| 所有站都没有速度 | 检查 `ffprobe -version`；`open_speed_test=true`；`FFPROBE_BIN` 是否指向正确路径；以及 `video_only_cms` 是否把非 CMS 站点排除了 |
| 非 CMS 站没有速度 | 正常；`video_only_cms=true` 时只测 CMS，其他类型会标为 `skipped`，导出时按“未测速放行”处理 |
| 4K 文件为空 | 需要 `enable_4k=true`，站点 `probe_level >= 700`；`4k_exclude_cms=true` 时 CMS 会整站跳过；4K 判定看实测宽度 ≥3000 |
| 站点越来越少 | 看 `cache_ttl_hours`；缓存会复用上一轮结果，过期后会重测；黑名单/站点分类也会影响 |
| 跑得太慢 | 先保持 `video_only_cms=true`，设 `video_sample_limit=200`、`enable_4k=false`、减小 `subscribe.txt`；再逐步加回 |
| 解析器大量 `unverified` | 先看 `parse_error` 和 `parse_tried`：多为无浏览器、样本失效或官方平台限制；安装 Playwright 后 type=0 才能真嗅探 |
| 解析器被误删 | 检查 `parse_strict`。代码默认 `false`，会保留 `alive/unverified/blocked`，只删 `dead`；当前 `config.ini` 为 `true`，只保留 `alive`，误删多时先改回 `false` |
| 官方平台页测速失败 | 检查 `parses` 中该平台是否配置了带 `ext.flag` 的解析器；`VideoProbe/FourKProbe` 会先按 `flag` 调解析器（如 `qiyi/qq/youku/mgtv/bilibili`），解析失败才退回页面嗅探 |
| 改名没生效 | `Rename=true`；`alias.txt` 的匹配词必须和原 `name` **完全一致** |


## 9. 特别感谢

本项目直接使用或参考模仿了以下项目的源码、架构思路，在此特别感谢！相关源码版权归原作者所有。

[wulalala66/tvbox-spider-doctor](https://github.com/wulalala66/tvbox-spider-doctor)：集成了该项目核心代码

[Guovin/iptv-api](https://github.com/Guovin/iptv-api)：参考模仿其软件框架思路