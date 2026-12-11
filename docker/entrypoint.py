"""docker/entrypoint.py —— 容器启动引导

职责：
1. 挂载的 /app/config 为空（或只挂了空目录）时，把镜像内置的 /app/config.default 初始配置补齐进去；
2. 预建运行期目录（output/spider/{py,js,jar} 等），避免首次运行报缺目录；
3. 打印运行时自检信息（node / ffprobe / 配置项数量 / 探测开关），便于排障；
4. 原样把参数交给 script/main.py（CWD 固定为 /app）。
"""
import os
import shutil
import subprocess
import sys

APP = os.environ.get("APP_ROOT", "/app")
CONFIG_DIR = os.path.join(APP, "config")
CONFIG_DEFAULT = os.path.join(APP, "config.default")
OUTPUT_DIRS = [
    "output",
    "output/cache",
    # py 爬虫运行时 cwd：脚本写出的 cache_*.json 全落这里，每轮探测后清空内容
    "output/cache/spider_py_work",
    "output/spider/py/cache",
    "output/spider/js/cache",
    "output/spider/js/ext",
    "output/spider/jar/cache",
    "output/spider/jar/ext",
    # 内容寻址索引（assets.json）：同字节资源只存一份，跨轮复用
    "output/spider/index",
    "output/tvbox",
    "output/moontv",
]


def log(msg: str) -> None:
    print(f"[entrypoint] {msg}", flush=True)


def ensure_dirs() -> None:
    for d in OUTPUT_DIRS:
        os.makedirs(os.path.join(APP, d), exist_ok=True)


def seed_config() -> None:
    """只补缺失文件，不覆盖用户改过的配置。"""
    os.makedirs(CONFIG_DIR, exist_ok=True)
    if not os.path.isdir(CONFIG_DEFAULT):
        log("镜像内缺少 config.default，跳过配置初始化")
        return
    added = []
    try:
        for name in sorted(os.listdir(CONFIG_DEFAULT)):
            src = os.path.join(CONFIG_DEFAULT, name)
            dst = os.path.join(CONFIG_DIR, name)
            if os.path.isfile(src) and not os.path.exists(dst):
                shutil.copy2(src, dst)
                added.append(name)
    except OSError as e:
        log(f"⚠config 目录不可写，无法补齐初始配置：{e}")
        return
    if added:
        log(f"config 为空/缺文件，已从镜像初始配置补齐 {len(added)} 个：{', '.join(added)}")
    else:
        log("config 目录已存在配置，保持原样")


def probe_settings() -> None:
    """打印探测开关（测速/4K 会显著影响一轮耗时，排障先看这里）。"""
    import configparser
    path = os.path.join(CONFIG_DIR, "config.ini")
    if not os.path.exists(path):
        return
    cp = configparser.ConfigParser(interpolation=None)
    try:
        cp.read(path, encoding="utf-8")
    except Exception as e:  # noqa: BLE001
        log(f"⚠读取 config.ini 失败：{e}")
        return
    get = lambda k, d="?": cp.get("probe", k, fallback=d) if cp.has_section("probe") else d
    log("probe: open_speed_test={} video_sniff={} video_thread_pool={} "
        "video_sample_limit={} enable_4k={} 4k_thread_pool={}".format(
            get("open_speed_test"), get("video_sniff"), get("video_thread_pool"),
            get("video_sample_limit"), get("enable_4k"), get("4k_thread_pool")))
    log("probe: parse_thread_pool={} parse_type0_workers={} live_thread_pool={} "
        "live_deep={} live_deep_samples={}".format(
            get("parse_thread_pool"), get("parse_type0_workers"),
            get("live_thread_pool"), get("live_deep"), get("live_deep_samples")))

    other = lambda k, d="": cp.get("other", k, fallback=d) if cp.has_section("other") else d
    log("other: rewrite_local_path={} rewrite_base_url={}".format(
        other("rewrite_local_path", "false"), other("rewrite_base_url", "(空)")))
    log("other: asset_gc_rounds={}".format(other("asset_gc_rounds", "2")))

    template = os.path.join(CONFIG_DIR, "template.json")
    if not os.path.exists(template):
        log("⚠config/template.json 缺失：导出会退回落盘默认模板（TemplateFile 指定的相对路径按 config 目录解析）")

    samples = os.path.join(CONFIG_DIR, "parse_samples.json")
    if not os.path.exists(samples):
        log("⚠config/parse_samples.json 缺失：解析器官方平台只能停在 unverified；"
            "可先跑 python -m script.tools.refresh_parse_samples --write 生成")


def self_check() -> None:
    names = []
    if os.path.isdir(CONFIG_DIR):
        names = sorted(os.listdir(CONFIG_DIR))
    log(f"config({len(names)}): {', '.join(names) if names else '空'}")

    if not os.path.exists(os.path.join(CONFIG_DIR, "config.ini")):
        log("❌ 缺少 config/config.ini，无法启动。请把项目的 config 目录挂到 /app/config，或删掉该挂载使用镜像内置配置。")
        sys.exit(2)

    node = shutil.which("node")
    if node:
        try:
            v = subprocess.run([node, "-v"], capture_output=True, text=True, timeout=10).stdout.strip()
        except Exception:
            v = "?"
        log(f"node: {v} ({node})")
    else:
        log("⚠未找到 node，js 源探测将被跳过")

    ffprobe = shutil.which("ffprobe")
    if ffprobe:
        try:
            v = subprocess.run(
                [ffprobe, "-version"], capture_output=True, text=True, timeout=10
            ).stdout.splitlines()[0]
        except Exception:
            v = "?"
        log(f"ffprobe: {v}")
    else:
        log("⚠未找到 ffprobe，测速阶段将被跳过")


def main() -> None:
    os.chdir(APP)
    ensure_dirs()
    seed_config()
    self_check()
    probe_settings()
    argv = [sys.executable, os.path.join(APP, "script", "main.py")] + sys.argv[1:]
    log(f"启动：{' '.join(argv[1:])}")
    sys.stdout.flush()
    if os.environ.get("SD_ENTRYPOINT_NO_EXEC") == "1":  # 仅用于本地验证引导逻辑
        return
    os.execv(sys.executable, argv)


if __name__ == "__main__":
    main()
