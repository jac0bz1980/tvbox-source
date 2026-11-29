# Docker 部署（tvbox-source）

镜像里已经带好四样东西：**Python 3.12 + Node 22（js 源探测用）+ ffmpeg/ffprobe（测速用）+ Playwright Chromium（无头浏览器嗅探）**，开箱即用，不需要在宿主机装任何运行时。镜像因此会比纯 Python 版本大一些；不需要浏览器嗅探时可在 `config/config.ini` 设 `browser_sniff=false`，但镜像里仍会保留 Chromium。

## 一、最快的方式

```bash
cd tvbox-source
docker compose up -d --build
docker compose logs -f
```

默认跑 `--mode schedule`（读 `config/config.ini` 的 `[scheduled_task]`，默认 12 小时一轮，或 `cron_time_list=03:00,15:00`）。

### ARM64（linux/arm64）部署

Dockerfile 本身是架构无关的：Python 3.12 slim、Node 22 slim、ffmpeg、Playwright Chromium 都从官方多架构镜像/软件源安装，同一份 Dockerfile 可直接构建 `linux/amd64` 和 `linux/arm64`。ARM64 机器（群晖 64 位、树莓派 64 位、Oracle ARM 等）有三种用法：

```bash
# 1) ARM64 宿主机原生构建（推荐）
docker build -t tvbox-source:arm64 .
docker compose -f docker-compose.arm64.yml up -d

# 2) 或者直接用 ARM 专用 compose 构建并启动
docker compose -f docker-compose.arm64.yml up -d --build
```

```bash
# 3) x86 机器交叉构建 ARM64（需要 buildx + QEMU，速度较慢）
docker buildx create --name tvbox-builder --use --bootstrap
docker buildx build --platform linux/arm64 \
  -t tvbox-source:arm64 --load .
docker compose -f docker-compose.arm64.yml up -d
```

如果要把 amd64 / arm64 合并成同一个镜像标签，用 buildx 推送：

```bash
docker buildx build \
  --platform linux/amd64,linux/arm64 \
  -t <你的仓库>/tvbox-source:latest \
  --push .
```

之后普通 `docker-compose.yml` 和 `docker pull` 会按宿主机架构自动选择对应镜像，不需要再区分 compose 文件。

验证镜像架构：

```bash
docker image inspect tvbox-source:arm64 --format '{{.Os}}/{{.Architecture}}'
docker compose -f docker-compose.arm64.yml exec tvbox-source sh -c 'uname -m; node -p process.arch; ffprobe -version | head -1'
```

ARM64 下应看到 `linux/arm64`、`aarch64`、`arm64`。当前适配的是 **ARM64/AArch64**；32 位 `linux/arm/v7` 未验证，主要受官方 Python/Node 基础镜像覆盖范围限制，老款 32 位盒子建议先确认基础镜像是否有 arm/v7 manifest。

### GitHub Actions 自动构建 + 部署

工作流文件：`.github/workflows/docker.yml`。

触发条件：

- push 到 `main` / `master`：构建并推送 `latest`、分支名、`sha-xxxx` 标签。
- push `v*` tag：额外推送语义化版本标签（如 `1.2.3`、`1.2`）和 `latest`。
- Pull Request：只构建校验，不推送。
- 也可以在 Actions 页面手动 `Run workflow`。

镜像会同时构建 `linux/amd64` + `linux/arm64`，推送到 GHCR：

```text
ghcr.io/<owner>/<repo>:latest
ghcr.io/<owner>/<repo>:sha-xxxxxxx
```

第一次推送后，到仓库的 **Packages** 页面确认包可见性。公开包服务器可直接拉；私有包需要在服务器上登录 GHCR：

```bash
echo "<PAT>" | docker login ghcr.io -u <github用户名> --password-stdin
```

PAT 至少要有 `read:packages` 权限。

服务器部署（不 build，直接拉多架构镜像）：

```bash
cp .env.example .env
vi .env          # 把 TVBOX_IMAGE 改成 ghcr.io/<owner>/<repo>:latest
docker compose -f docker-compose.deploy.yml pull
docker compose -f docker-compose.deploy.yml up -d
docker compose -f docker-compose.deploy.yml logs -f
```

`docker-compose.deploy.yml` 没有 `build` 段，amd64 和 ARM64 服务器用同一份文件；Docker 会按宿主机架构自动选择 manifest 中对应镜像。

**可选：构建成功后自动 SSH 部署**

在仓库 **Settings → Secrets and variables → Actions** 配置：

| 类型 | 名称 | 说明 |
|---|---|---|
| Variable | `DEPLOY_ENABLED` | 设为 `true` 才启用部署 job |
| Variable | `DEPLOY_PATH` | 服务器上的项目目录，默认 `/opt/tvbox-source` |
| Secret | `DEPLOY_HOST` | 服务器地址 |
| Secret | `DEPLOY_USER` | SSH 用户名 |
| Secret | `DEPLOY_SSH_KEY` | SSH 私钥 |
| Secret | `DEPLOY_PORT` | 可选，默认 22 |
| Secret | `GHCR_TOKEN` | 可选；私有包建议用带 `read:packages` 的 PAT，不填则用 `GITHUB_TOKEN` |

服务器目录里需要提前放好 `docker-compose.deploy.yml` 和 `.env.example` 复制出的 `.env`；`DEPLOY_PATH` 指向该目录。部署 job 只在 `main` / `master` 构建成功后执行，PR 和 tag 不会触发，并且使用 GitHub `production` environment，方便加人工审批。

不要提交真实的 `.env`；`.dockerignore` 已排除 `.env`、`.env.*` 和 `.github/`，不会打进镜像。

### GitHub Actions 定时运行（不使用 Docker）

如果不想常驻服务器，也可以让 GitHub Actions 直接跑本项目：`.github/workflows/run.yml`。

- 定时：默认每天 `03:00`、`15:00`（Asia/Shanghai），对应 UTC `19:00`、`07:00`。
- 频率由 workflow 的 cron 决定，`--mode once` 不读取 `config.ini` 的 `[scheduled_task]`；想每天只跑一次就改 cron，例如 `0 19 * * *`。
- 手动：Actions 页面选择 `Run TVBox source (manual once)` → `Run workflow`，可勾选是否清空旧产物、是否提交结果；不提交时产物仍会作为 artifact 上传。定时 workflow 本身也保留了 `workflow_dispatch`，可做无参数手动运行。
- 运行方式：runner 安装 Python 3.12、Node 22、ffmpeg，执行 `python -m script.main --mode once`。
- 产物：每轮先清空 `output/tvbox`、`output/moontv`，运行成功后把这两个目录和 `output/spider/py`、`output/spider/js`、`output/spider/jar`（不含各自的 `cache/`）提交回仓库；同时上传 artifact 和运行日志，artifact 默认保留 14 天。
- 提交：使用 `github-actions[bot]` 身份，commit message 为 `chore: refresh tvbox/moontv/spider outputs [skip ci]`；如果没有变化则不提交。运行失败时不提交，仓库保留上一版。
- 权限：workflow 需要 `contents: write`；如果目标分支开了保护规则，需要允许 GitHub Actions 推送，否则提交会失败。
- 缓存：`output/cache` 和 `output/spider/*/cache` 通过 `actions/cache` 跨轮恢复，避免每轮都全量重爬；缓存不提交回仓库。
- 配置：直接使用仓库里的 `config/`，改配置就是改仓库文件后提交。

注意：

- 单 job 上限 350 分钟；全量探测接近这个量级时，建议先减少站点或关闭部分探测。
- GitHub 的定时任务在仓库长期无活动后可能被暂停；手动 Run 一次可重新确认状态。
- artifact 只保留 14 天，需要长期保存请下载，或后续接 Release / 对象存储。
- 这是“在 GitHub runner 上跑一次”，不是常驻服务；没有 `--http` 端口，也不会自动更新服务器容器。

## 二、不用 compose

```bash
# 构建
docker build -t tvbox-source:latest .

# 定时模式（后台常驻）
docker run -d --name tvbox-source \
  -e TZ=Asia/Shanghai \
  -v "$PWD/config:/app/config" \
  -v "$PWD/output:/app/output" \
  --restart unless-stopped \
  tvbox-source:latest --mode schedule

# 单次跑一轮（前台，直接看日志）
docker run --rm -it \
  -v "$PWD/config:/app/config" \
  -v "$PWD/output:/app/output" \
  tvbox-source:latest --mode once

# 定时 + 对外提供 output 静态文件（TVBox 可直接拉 json）
docker run -d --name tvbox-source -p 8000:8000 \
  -v "$PWD/config:/app/config" -v "$PWD/output:/app/output" \
  tvbox-source:latest --mode schedule --http --http-port 8000
```

## 三、卷与配置

| 挂载 | 作用 | 说明 |
|---|---|---|
| `./config:/app/config` | 订阅源、黑白名单、导出阈值 | 改完不用重建镜像，重启容器即生效 |
| `./output:/app/output` | `tvbox/*.json`、`spider/{py,js,jar}` 落盘 | 建议持久化，否则重建容器会丢产物 |

镜像里已预建 `output/spider/{py,js,jar}/cache`、`js/ext`、`jar/ext`，以及 `output/cache/spider_py_work`（py 爬虫运行时 cwd，脚本写出的 `cache_*.json` 都落在这里），所以空目录起步也不会报错。

### config 挂成空目录也能跑（自动补齐初始配置）

镜像里冻了一份 `config.default`（就是构建时的 `config/` 快照）。容器启动时 `docker/entrypoint.py` 会做三件事：

1. 检查 `/app/config`，**只补缺失文件、不覆盖你改过的**：空目录→8 个文件全部补齐；缺 `export.json`→只补它；已有→原样不动。
2. 预建 `output/spider/{py,js,jar}/{cache,ext}`、`output/cache/spider_py_work` 等运行期目录。
3. 打印自检：`config(8): ...`、`node: v22.x`、`ffprobe: version 5.x`、`probe: open_speed_test=... enable_4k=...`，然后原样把参数 exec 给 `script/main.py`。

所以 `./config` 是空文件夹时，`docker compose up -d` 起来后用 `ls config/` 就能看到被写入的 8 个初始文件；想换配置直接改宿主机文件即可。若 `/app/config` 不可写，日志会打 `⚠config 目录不可写` 并继续（之后 `config.ini` 缺失会明确报错退出，不静默跑空）。

如果挂了 `./config` 但容器里**一个文件都没有**，且日志里也没有 `已从镜像初始配置补齐` 那行，说明挂载没生效，排查顺序：

```bash
docker compose config | sed -n '/volumes/,+5p'   # 看 source 是否是你预期的绝对路径
docker compose exec tvbox-source mount | grep config
docker compose exec tvbox-source ls -la /app/config
```

常见原因：`docker compose` 在别的目录执行（相对路径按**compose 文件所在目录**解析）；Windows 上项目在 `E:` 等非默认盘且 Docker Desktop 未共享该盘；`docker run` 里用了 PowerShell 的 `$PWD` 而当前目录不是项目根。定位后可改用绝对路径挂载：`-v E:/Download/Project/tvbox-source/config:/app/config`。

## 四、容器内自检

```bash
docker compose exec tvbox-source sh -c 'node -v; ffprobe -version | head -1; python -V'
docker compose exec tvbox-source ls output/tvbox
```

三行分别是 `v22.x` / `ffprobe version 5.x` / `Python 3.12.x`。日志里**不应该**出现下面这两条；出现了就是环境没接上：

- `⚠ffprobe 不在 PATH 中，本轮跳过测速` → 镜像异常，检查 `ffprobe -version`
- `未找到 node 可执行文件（js 运行时需要 Node.js >= 18）` → 同上，检查 `node -v`

## 五、源码侧的容器化要点（已处理，供排查参考）

1. **路径**：项目内路径都由 `os.path.dirname(__file__)` 推出绝对路径，容器内统一落在 `/app`；入口是 `script/main.py`，它 `sys.path.insert(0, ".")` 要求 **CWD 必须是项目根**，所以镜像 `WORKDIR=/app`、`ENTRYPOINT python script/main.py`。
2. **可写目录**：py 爬虫的运行时 cwd 固定为 `output/cache/spider_py_work`（每轮探测前建好、结束后清空内容），jar/js 落到 `output/spider/*`，所以 `/app` 不必可写，**持久化 `output/` 即可**。
3. **进程回收**：`STOPSIGNAL SIGINT`——程序装了 SIGINT 处理器，会先 terminate 所有 ffprobe 子进程再退出，`stop_grace_period: 30s` 给足时间。用 `SIGTERM` 停会跳过这层清理。
4. **时区**：`TZ=Asia/Shanghai` + 镜像内 `tzdata`，和 `config.ini` 的 `time_zone` 保持一致；APScheduler 的 cron 才能按北京时间触发。
5. **依赖**：`script/requirements.txt` 补了 `lxml`、`beautifulsoup4`、`pyquery`——`script/vendor/base/spider.py` 用 `lxml.etree`，部分 py 源直接 `from pyquery import PyQuery`，缺了会退化成空桩或直接 `ModuleNotFoundError`，表现为「py 源全 D」。顺带把原来那行 `;` 注释改成 `#`（pip 不认 `;` 开头的注释，会直接报 Invalid requirement）。
6. **代码体积**：`.dockerignore` 排掉了 `output/`、`__pycache__`、`*.md`、`*.log`，构建上下文只有代码本体。

## 六、三层探测与导出模板（镜像内已适配）

镜像自带 `ffmpeg`（含 `ffprobe`），所以第三层视频测速开箱可用；相关开关都在 `config/config.ini` 的 `[probe]` 段，改完重启容器生效：

| 配置 | 默认 | 说明 |
|---|---|---|
| `open_speed_test` | true | 第三层 ffprobe 测速总开关；关掉可把一轮时间压到最短 |
| `video_sniff` | true | 播放页先嗅探 m3u8/mp4 再测速（直链则直接用） |
| `video_thread_pool` | 8 | 同时跑的 ffprobe 进程数；容器 CPU 少就调小 |
| `video_sample_limit` | 0 | 0=全部测速；设 N 只测优先级最高的 N 个站，其余标 skipped |
| `video_max_attempts` | 2 | 单站最多试几条播放线路；首条 403/超时自动换下一条 |
| `enable_4k` / `4k_thread_pool` / `4k_timeout` | true / 6 / 12 | 仅对 `probe_level>=700` 站点做 4K 线路探测 |

- **T4 站点**（`type=4`）在容器里走同一套流程：先判 `remote`（CMS JSON 接口，按 `ac=list`/`wd`/`ac=detail` 深测）、`direct`（媒体直链）、`page`（播放页先嗅探），只有拿到真实直链才交给 ffprobe。
- **测速/4K 标记**：结果写在站点 `additional`（`speed_status`、`speed_kbps`、`video_ok`、`is_4k` 等）；探测阶段不删站，导出阶段可用 `speed_min_kbps` / `only_4k` / `only_4k_label` 做过滤；`only_4k` 只保留实测确认 4K 的站点，`only_4k_label` 只保留线路名带 4K 标记但实测未达 3000 的站点，两者同时开启时取并集。只有第一层网络探测会剔除死站。
- **导出模板**：`ExportTaskItem` 新增 `TemplateFile`，相对路径按 `/app/config` 解析，未指定则用 `config/template.json`。想换模板：往挂载的 `config/` 里放 `my_template.json`，任务里写 `"TemplateFile": "my_template.json"` 即可，无需重建镜像。
- 容器内没有 `git`、`docker` 等工具是正常的，探测链不需要它们；若日志出现 `⚠ffprobe 不可用，第三层视频测速跳过`，先 `docker compose exec tvbox-source ffprobe -version` 确认镜像层。

## 七、常见问题

| 现象 | 原因 / 处理 |
|---|---|
| 构建很慢 / 拉包超时 | 加镜像加速：`/etc/docker/daemon.json` 里配 registry-mirrors，或 `docker build --build-arg` 换源；pip 也可在 Dockerfile 里加 `-i https://pypi.tuna.tsinghua.edu.cn/simple` |
| `exec format error` / 容器起不来 | 镜像架构和宿主机不一致；`docker image inspect <镜像> --format '{{.Os}}/{{.Architecture}}'` 确认。ARM64 宿主机用 `docker-compose.arm64.yml`，或构建 `linux/arm64` 镜像；x86 交叉运行需 QEMU |
| 只跑 py 源，想砍掉 node | 删掉 Dockerfile 里 `FROM node:22-bookworm-slim AS nodebin` 与 `COPY --from=nodebin` 两行，或保留但 `config.ini` 里 `enable_js=false`（`ffprobe` 仍建议留，测速要用） |
| `output` 里文件属主是 root | 默认以 root 跑；要改属主可在 `docker run` 加 `-u $(id -u):$(id -g)`，同时确保 `config`/`output` 对应用户可写 |
| 定时任务不触发 | 看 `docker compose logs` 是否有 `调度器 run_on_startup=...`；确认 `update_mode` 是 `interval`/`time`，且时区一致 |
| 容器重启后产物消失 | 忘了挂 `./output`；见「卷与配置」 |
| 网络受限导致大量站点 D | 容器默认走宿主网络，若宿主需代理：`-e HTTP_PROXY=... -e HTTPS_PROXY=...`（requests 会自动读这两个变量） |
