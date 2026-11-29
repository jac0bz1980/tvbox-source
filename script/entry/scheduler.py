"""
entry/scheduler.py：定时调度入口
职责：加载 AppSettings，业务下沉到 workflow/scheduler_workflow
"""
import sys
from script.config.config_loader import load_app_settings
from script.workflow import run_scheduler
from script.utils.browser_sniffer import close_browser_sniffer


def cli_schedule_entry():
    app_settings = load_app_settings()
    try:
        run_scheduler(app_settings)
    finally:
        close_browser_sniffer()


if __name__ == "__main__":
    try:
        cli_schedule_entry()
    except KeyboardInterrupt:
        print("\n调度程序收到中断，退出", file=sys.stderr)
        sys.exit(0)
