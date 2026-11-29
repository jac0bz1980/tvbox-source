"""
http会话工具：session构建、重试策略、全局默认请求头
迁移原utils.py create_http_session、HEADERS
"""
from requests import Session
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from urllib3.exceptions import InsecureRequestWarning
import urllib3
import warnings

# 日志降噪：探针里大量 verify=False 的请求会逐条刷 InsecureRequestWarning，
# 一轮下来能占到日志一半以上，且对排查没有价值。
urllib3.disable_warnings(InsecureRequestWarning)
warnings.filterwarnings("ignore", category=InsecureRequestWarning)

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Accept": "text/html,application/json,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Accept-Encoding": "gzip, deflate",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Dest": "document",
    "Connection": "keep-alive"
}


def create_http_session(retries: int = 2, pool_size: int = 10) -> Session:
    """创建带重试策略的requests Session对象

    retries=0 用于「可达性探测」：死链不该重试 3 次（会把单条耗时放大到 30s+）。
    pool_size 用于放大连接池，避免高并发探测时排队等连接。
    """
    session = Session()
    retry_strategy = Retry(
        total=max(0, retries),
        backoff_factor=0.5 if retries > 0 else 0,
        status_forcelist=[429, 500, 502, 503, 504] if retries > 0 else [],
    )
    adapter = HTTPAdapter(
        max_retries=retry_strategy,
        pool_connections=max(10, pool_size),
        pool_maxsize=max(10, pool_size),
    )
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    session.headers.update(HEADERS.copy())
    return session
