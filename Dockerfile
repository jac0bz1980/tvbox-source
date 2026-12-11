# syntax=docker/dockerfile:1

# ---- Node 运行时（js 源探测需要 node，直接从官方镜像拷二进制）----
# 这里不要写死 --platform：buildx 构建 linux/arm64 时会自动拉 arm64 版 node，
# 构建 linux/amd64 时拉 amd64 版，保证拷进运行镜像的二进制与目标架构一致。
FROM node:22-bookworm-slim AS nodebin

# ---- 运行镜像 ----
FROM python:3.12-slim-bookworm

# BuildKit 自动注入；用于校验 Node 二进制与目标架构一致（amd64/arm64）
ARG TARGETARCH
ARG TARGETPLATFORM
# 不需要浏览器嗅探时可传 --build-arg INSTALL_PLAYWRIGHT=0 跳过浏览器下载和
# 系统依赖，镜像更小、构建更快；需要 browser_sniff=true 时必须为 1。
# amd64 安装系统 Google Chrome（带 H.264/AAC），arm64 没有官方 Chrome 包，
# 回退 Playwright Chromium；arm64 部署时把 TVBOX_BROWSER_CHANNEL 设为 chromium。
ARG INSTALL_PLAYWRIGHT=1
# pip 源与超时：国内直连 pypi.org 经常几十 KB/s，playwright 轮子 54MB，
# 会在默认超时内被掐断（表现就是本 RUN 退出码 1，日志只有一行 did not complete）。
# 默认走清华镜像，仍保留官方源做兜底；换源：--build-arg PIP_INDEX_URL=...
ARG PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple
ARG PIP_EXTRA_INDEX_URL=https://pypi.org/simple
ARG PIP_TIMEOUT=120

LABEL org.opencontainers.image.title="tvbox-source" \
      org.opencontainers.image.description="TVBox subscription source generator"

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app \
    TZ=Asia/Shanghai \
    LANG=C.UTF-8 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

# ffmpeg 包里自带 ffprobe（测速用），tzdata 用于容器内时区，
# libstdc++6 是 node 二进制在 slim 镜像里的运行时依赖；
# libatomic1 是 Playwright 自带 node 在 Debian arm64 上的硬依赖，
# 必须在执行 `playwright install` 之前装好，否则 driver node 会直接报
# "error while loading shared libraries: libatomic.so.1"
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg tzdata ca-certificates curl libstdc++6 libatomic1 \
    && rm -rf /var/lib/apt/lists/* \
    && ln -snf /usr/share/zoneinfo/$TZ /etc/localtime && echo $TZ > /etc/timezone

COPY --from=nodebin /usr/local/bin/node /usr/local/bin/node

RUN node --version \
    && echo "target=${TARGETPLATFORM:-unknown} node_arch=$(node -p process.arch)" \
    && ffprobe -version | head -1 \
    && case "${TARGETARCH}" in \
         arm64) test "$(node -p process.arch)" = "arm64" ;; \
         amd64) test "$(node -p process.arch)" = "x64" ;; \
       esac

WORKDIR /app

# 依赖先装，利用层缓存。
# --retries/--timeout 是对慢网的关键：默认 5 次 × 15s 会在下载 54MB playwright 时直接失败。
COPY script/requirements.txt /app/script/requirements.txt
RUN pip install --no-cache-dir \
        --retries 10 --timeout "${PIP_TIMEOUT}" \
        --index-url "${PIP_INDEX_URL}" \
        --extra-index-url "${PIP_EXTRA_INDEX_URL}" \
        -r /app/script/requirements.txt \
    && rm -rf /var/lib/apt/lists/*

# 浏览器单独一层：pip 的 playwright 包自带 driver，这里只装系统依赖 + 浏览器本体。
# amd64 优先用构建上下文里的本地 Chrome 安装包（仓库里的 google-chrome-stable_current_amd64.deb），
# 避开 dl.google.com / Chrome for Testing CDN 在国内不可达导致的失败；
# 文件不存在（CI / arm64）时回退官方 `playwright install --with-deps`。
# arm64 没有官方 Chrome 包，装 Playwright Chromium，部署时把 TVBOX_BROWSER_CHANNEL 设为 chromium。
RUN --mount=type=bind,source=.,target=/ctx,ro \
    if [ "$INSTALL_PLAYWRIGHT" = "1" ]; then \
      if [ "${TARGETARCH:-amd64}" = "amd64" ]; then \
        if [ -f /ctx/google-chrome-stable_current_amd64.deb ]; then \
          echo "==> 使用本地 Chrome 安装包（跳过 Google CDN）"; \
          apt-get update \
          && apt-get install -y --no-install-recommends /ctx/google-chrome-stable_current_amd64.deb \
          && rm -rf /var/lib/apt/lists/* \
          && (python -m playwright install-deps chrome || true); \
        else \
          echo "==> 未找到本地 Chrome 包，回退 playwright install chrome"; \
          python -m playwright install --with-deps chrome; \
        fi; \
      else \
        python -m playwright install --with-deps chromium; \
      fi; \
    fi

# 业务代码（.dockerignore 已排除 output / __pycache__ 等）
COPY . /app

# 运行期目录 + 语法自检
# output/cache/spider_py_work：py 爬虫运行时 cwd，脚本写出的 cache_*.json 全落这里
RUN mkdir -p /app/output/cache/spider_py_work \
             /app/output/spider/py/cache \
             /app/output/spider/js/cache \
             /app/output/spider/js/ext \
             /app/output/spider/jar/cache \
             /app/output/spider/jar/ext \
             /app/output/spider/index \
             /app/output/tvbox /app/output/moontv \
    && python -m compileall -q /app/script /app/docker \
    && find /app/script /app/docker -name __pycache__ -type d -prune -exec rm -rf {} +

# 内置一份初始配置快照：容器启动时若挂载的 /app/config 为空，自动补齐
RUN cp -a /app/config /app/config.default

# docker stop 走 SIGINT：主程序装了 SIGINT 处理器，能先回收 ffprobe 子进程再退出
STOPSIGNAL SIGINT

# once 单次 / schedule 定时；加 --http 可同时对外提供静态文件服务
# --http 的根目录固定为 /app/output（tvbox/*.json + spider/... 同一棵树），
# url 档把 rewrite_base_url 配成 http://<host>:8000 即可被客户端直接拉取。
# 入口是 docker/entrypoint.py：先补齐 config 初始文件 + 目录 + 自检，再 exec 到 script/main.py
#（script/main.py 内部 sys.path.insert(0,".") 要求 CWD 为项目根 /app）
ENTRYPOINT ["python", "/app/docker/entrypoint.py"]
CMD ["--mode", "schedule"]

EXPOSE 8000
