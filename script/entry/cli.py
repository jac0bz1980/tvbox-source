"""
entry/cli.py：once单次执行命令行入口
职责：加载 AppSettings，调用 workflow.run_once
"""
import sys
from script.config.config_loader import load_app_settings
from script.workflow import run_once
from script.utils.browser_sniffer import close_browser_sniffer


def cli_once_entry():
    app_settings = load_app_settings()
    try:
        run_once(app_settings)
    finally:
        # once 跑完必须回收 Playwright / 嗅探线程，否则 Windows 控制台会停在
        # “执行完成”之后不返回，看起来像无法继续输入命令。
        close_browser_sniffer()


if __name__ == "__main__":
    try:
        cli_once_entry()
    except KeyboardInterrupt:
        print("\n收到中断信号，程序退出", file=sys.stderr)
        sys.exit(0)
