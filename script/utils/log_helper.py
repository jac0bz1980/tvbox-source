"""
日志工具：替代全局 safe_print，支持控制台，预留文件日志扩展

线程安全：整行一次性写出（多线程下载/探测时日志不会像 "[INFO][INFO] [ScriptProbe]..."
这样互相穿插）。safe_print 与 log_* 全部走同一把锁、只 write 一次。

级别：通过环境变量 TVBOX_LOG_LEVEL 或 set_log_level() 控制；默认 INFO。
逐站点的过滤/超时详情走 DEBUG，避免正常运行时 WARN 被几千条业务明细刷满。
"""
import os
import sys
import threading
from typing import Any

_write_lock = threading.Lock()

_LEVELS = {"DEBUG": 10, "INFO": 20, "WARN": 30, "WARNING": 30, "ERROR": 40}
_LEVEL = _LEVELS.get(os.environ.get("TVBOX_LOG_LEVEL", "INFO").strip().upper(), 20)


def set_log_level(level: str) -> None:
    """运行期设置日志级别：DEBUG / INFO / WARN / ERROR。"""
    global _LEVEL
    _LEVEL = _LEVELS.get(str(level or "INFO").strip().upper(), 20)


def get_log_level() -> str:
    for name, value in _LEVELS.items():
        if value == _LEVEL:
            return name
    return "INFO"


def _enabled(level: int) -> bool:
    return level >= _LEVEL


def safe_print(*args: Any, **kwargs: Any) -> None:
    """线程安全打印：把参数拼成一整行后一次性写 stdout。

    兼容 kwargs 里的 file；sep/end 仅支持默认值（本项目日志都是一行一句）。
    """
    text = " ".join(str(a) for a in args)
    file = kwargs.get("file") or sys.stdout
    try:
        with _write_lock:
            file.write(text + "\n")
    except UnicodeEncodeError:
        cleaned = text.encode("utf-8", errors="replace").decode("utf-8")
        with _write_lock:
            file.write(cleaned + "\n")


def log_debug(*args: Any):
    if _enabled(10):
        safe_print("[DEBUG]", *args)


def log_info(*args: Any):
    if _enabled(20):
        safe_print("[INFO]", *args)


def log_warn(*args: Any):
    if _enabled(30):
        safe_print("[WARN]", *args)


def log_error(*args: Any):
    safe_print("[ERROR]", *args)


# 兼容别名：旧代码里可能用 verbose 表达“只在排查时输出”
log_verbose = log_debug
