"""
url路径处理、相对路径转换、urlparse辅助
迁移 get_url_dir、fix_spider_path、process_relative_path、is_chinese_domain、probe_domain_latency
"""
from urllib.parse import urlparse, urljoin, unquote
import re
import time
from requests import Session


def is_chinese_domain(url: str) -> bool:
    """判断是否中文域名 / punycode(xn--)域名"""
    try:
        parsed = urlparse(url)
        host = unquote(parsed.netloc).lower()
        has_cn_char = bool(re.search(r"[\u4e00-\u9fa5]", host))
        host_parts = host.split(".")
        has_punycode = any(part.startswith("xn--") for part in host_parts)
        return has_cn_char or has_punycode
    except Exception:
        return False


def get_url_dir(source_url: str) -> str:
    """获取url目录，用于拼接相对路径"""
    parsed = urlparse(source_url)
    path = parsed.path
    dir_path = path.rsplit("/", 1)[0] if "/" in path else "/"
    return f"{parsed.scheme}://{parsed.netloc}{dir_path}/"


def fix_spider_path(spider_str: str, base_url_dir: str) -> str:
    """处理spider/jar相对路径，支持;md5;后缀"""
    spider_str = spider_str.strip()
    if ";md5;" in spider_str:
        jar_part, md5_part = spider_str.split(";md5;", 1)
        jar_part = jar_part.strip()
        if jar_part.startswith("./"):
            jar_abs = urljoin(base_url_dir, jar_part)
            return f"{jar_abs};md5;{md5_part.strip()}"
    if spider_str.startswith("./"):
        return urljoin(base_url_dir, spider_str)
    return spider_str


def process_relative_path(obj, base_url_dir: str):
    """递归处理dict/list里面的spider,jar,api,ext,url等./相对路径"""
    if isinstance(obj, dict):
        for k, v in list(obj.items()):
            if isinstance(v, str):
                if k in ("spider", "jar"):
                    obj[k] = fix_spider_path(v, base_url_dir)
                elif k in ("api", "ext", "url", "token", "json") and v.startswith("./"):
                    obj[k] = urljoin(base_url_dir, v)
            process_relative_path(v, base_url_dir)
    elif isinstance(obj, list):
        for item in obj:
            process_relative_path(item, base_url_dir)


def probe_domain_latency(session: Session, domain_url: str, timeout: int) -> float:
    """探测域名HEAD请求延迟，失败返回999.0"""
    if not domain_url:
        return 999.0
    try:
        p = urlparse(domain_url)
        test_url = f"{p.scheme}://{p.netloc}/"
        t0 = time.perf_counter()
        session.head(test_url, timeout=timeout, allow_redirects=True)
        cost = time.perf_counter() - t0
        return round(cost, 3)
    except Exception:
        return 999.0
