from urllib.parse import urlparse
from typing import Optional

def extract_real_host(api_url: Optional[str]) -> str:
    if not api_url or not isinstance(api_url, str):
        return ""
    try:
        u = urlparse(api_url.strip())
        return u.netloc or ""
    except Exception:
        return ""