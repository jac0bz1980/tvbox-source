import sys
sys.path.insert(0, ".")
import argparse
import os
import threading
import time
from pathlib import Path
from script.entry import cli_once_entry, cli_schedule_entry
from script.service.http import run_static_http
from script.config.config_loader import load_app_settings
from script.service.probe.ffprobe_helper import install_sigint_handler
from script.utils.browser_sniffer import close_browser_sniffer
from script.utils import local_proxy


def _flush_and_hard_exit(code: int = 0) -> None:
    """once 模式收尾：刷新日志后强制退出，避免残留非守护线程阻塞终端返回。"""
    try:
        sys.stdout.flush()
        sys.stderr.flush()
    except Exception:
        pass
    os._exit(code)


if __name__ == "__main__":
    # 桌面探针的 9978 /proxy：源在 playerContent 里返回 proxyUrl 时需要真实服务。
    local_proxy.ensure_started()
    # 显式注册 SIGINT 处理器，统一回收 ffprobe 子进程（避免库模块导入副作用）
    install_sigint_handler()

    parser = argparse.ArgumentParser(description="tvbox-source 总入口")
    parser.add_argument("--mode", choices=["once", "schedule"], required=True, help="once单次 / schedule定时调度(读取config.ini scheduled_task)")
    parser.add_argument("--http", action="store_true", help="开启静态HTTP文件服务，根目录固定为output目录")
    parser.add_argument("--http-host", default="0.0.0.0", help="http监听地址，默认0.0.0.0")
    parser.add_argument("--http-port", type=int, default=8000, help="http监听端口，默认8000")
    args = parser.parse_args()

    app_settings = load_app_settings()
    output_root = Path(app_settings.output_dir)
    output_root.mkdir(exist_ok=True)
    # HTTP 根目录固定为 output：/tvbox/*.json 与 /spider/... 都在同一棵树里，
    # relative 档的 ../spider/... 与 url 档 rewrite_base_url + /spider/... 都能命中。

    if args.http:
        http_thread = threading.Thread(
            target=run_static_http,
            args=(args.http_host, args.http_port, output_root),
            daemon=True,
        )
        http_thread.start()

    force_exit_after_return = (args.mode == "once" and not args.http) or args.mode == "schedule"
    exit_code = 0

    try:
        if args.mode == "once":
            cli_once_entry()
            if args.http:
                while True:
                    time.sleep(600)
        elif args.mode == "schedule":
            cli_schedule_entry()
    except KeyboardInterrupt:
        print("\n收到Ctrl-C中断信号，程序正在退出", file=sys.stderr)
        sys.exit(0)
    except BaseException:
        exit_code = 1
        raise
    finally:
        # 兜底回收：即使入口层异常退出，也不把 Playwright/嗅探线程留给解释器 join。
        close_browser_sniffer()
        if force_exit_after_return:
            # 正常 once 跑完后直接返回 shell；不能再让解释器去 join 可能仍在收尾的
            # 嗅探线程（Playwright 超时任务），否则终端会停在“执行完成”之后。
            _flush_and_hard_exit(exit_code)
