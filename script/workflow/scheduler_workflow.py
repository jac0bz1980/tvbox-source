"""
scheduler_workflow.py
调度业务层，使用 apscheduler，只调用 workflow.run_once，不实现业务逻辑
显式注册 SIGINT 处理器，统一回收 ffprobe 子进程
"""
import time
from apscheduler.schedulers.background import BackgroundScheduler
from script.workflow.main_workflow import run_once, WorkflowRunResult
from script.config.settings import AppSettings
from script.utils.log_helper import log_info, log_error
from script.service.probe.ffprobe_helper import install_sigint_handler


def run_scheduler(app_settings: AppSettings):
    tz = app_settings.tz
    update_mode = app_settings.update_mode
    run_on_startup = app_settings.run_on_startup
    update_interval_hour = app_settings.update_interval_hour
    cron_time_list = app_settings.cron_time_list

    install_sigint_handler()
    scheduler = BackgroundScheduler(timezone=tz)

    if run_on_startup:
        log_info("调度器 run_on_startup=True，启动立即执行一次工作流")
        try:
            res: WorkflowRunResult = run_once(app_settings)
            log_info(f"首轮完成 raw_cms:{res.raw_cms_count}, raw_csp:{res.raw_csp_count}, out:{res.output_dir}")
        except Exception as e:
            log_error(f"首轮执行异常 {str(e)}", exc_info=True)

    if update_mode == "interval":
        if update_interval_hour > 0:
            log_info(f"调度模式 interval，间隔 {update_interval_hour} 小时")
            scheduler.add_job(run_once, "interval", hours=update_interval_hour, args=[app_settings])
    elif update_mode == "time":
        log_info(f"调度模式 time(cron) 定时列表 {cron_time_list}")
        for tm in cron_time_list:
            hh, mm = tm.strip().split(":")
            scheduler.add_job(run_once, "cron", hour=int(hh), minute=int(mm), args=[app_settings])
    else:
        log_info(f"未知调度模式 {update_mode}，不注册定时任务")

    scheduler.start()
    log_info("✅定时调度器已启动，Ctrl-C退出")
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        log_info("\n收到中断信号，关闭调度器")
        scheduler.shutdown()
        log_info("调度器正常退出")
