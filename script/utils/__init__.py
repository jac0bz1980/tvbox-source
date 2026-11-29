"""
utils 兼容导出层
新业务代码建议直接 from script.utils.<module> import xxx；
此处保留常用工具的统一导出，便于一次引入。
"""
from .http_client import create_http_session, HEADERS
from .text_helper import clean_json_raw_text
from .path_helper import (
    is_chinese_domain,
    get_url_dir,
    fix_spider_path,
    process_relative_path,
    probe_domain_latency,
)
from .model_helper import (
    normalize_site_item,
    normalize_live_item,
    normalize_simple_dict,
    merge_template_array,
)
from .log_helper import safe_print, log_info, log_warn, log_error
from .av_detector import detect_av
from .host_helper import extract_real_host

__all__ = [
    "create_http_session",
    "HEADERS",
    "clean_json_raw_text",
    "is_chinese_domain",
    "get_url_dir",
    "fix_spider_path",
    "process_relative_path",
    "probe_domain_latency",
    "normalize_site_item",
    "normalize_live_item",
    "normalize_simple_dict",
    "merge_template_array",
    "safe_print",
    "log_info",
    "log_warn",
    "log_error",
    "detect_av",
    "extract_real_host"
]
