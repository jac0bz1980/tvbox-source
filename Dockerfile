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
# 不需要浏览器嗅探时可传 --build-arg INSTALL_PLAYWRIGHT=0 跳过 Chromium 下载和
# 系统依赖，镜像更小、构建更快；需要 browser_sniff=true 时必须为 1。
# limit（性能受限）准确率配置（config.limit.ini）保留 browser_sniff=true，因此 compose 传 1。
ARG INSTALL_PLAYWRIGHT=1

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

# 依赖先装，利用层缓存
COPY script/requirements.txt /app/script/requirements.txt
RUN pip install --no-cache-dir -r /app/script/requirements.txt \
    && if [ "$INSTALL_PLAYWRIGHT" = "1" ]; then python -m playwright install --with-deps chromium; fi \
    && rm -rf /var/lib/apt/lists/*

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
             /app/output/tvbox /app/output/moontv \
    && python -m compileall -q /app/script /app/docker \
    && find /app/script /app/docker -name __pycache__ -type d -prune -exec rm -rf {} +

# 内置一份初始配置快照：容器启动时若挂载的 /app/config 为空，自动补齐
RUN cp -a /app/config /app/config.default

# docker stop 走 SIGINT：主程序装了 SIGINT 处理器，能先回收 ffprobe 子进程再退出
STOPSIGNAL SIGINT

# once 单次 / schedule 定时；加 --http 可同时对外提供 output 静态文件
# 入口是 docker/entrypoint.py：先补齐 config 初始文件 + 目录 + 自检，再 exec 到 script/main.py
#（script/main.py 内部 sys.path.insert(0,".") 要求 CWD 为项目根 /app）
ENTRYPOINT ["python", "/app/docker/entrypoint.py"]
CMD ["--mode", "schedule"]

EXPOSE 8000
