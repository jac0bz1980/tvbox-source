"""
github_crawler：从 GitHub 抓取 CMS 站点（provide/vod 接口）。

三条通道，按可用性自动降级（不再"没 token 就直接返回空"）：

1. code search（需要 token）：`/search/code` 命中文件 → 用 raw.githubusercontent 拉文件
   （raw 不占 API 配额，避免每文件一次 API 调用把 30 req/min 打穿）
2. grep.app（免登录）：公开代码搜索 API → 拿 repo/path/branch → raw 拉文件
3. repo search + tarball（免登录）：`/search/repositories` 找 tvbox 类仓库
   → codeload 下载 tar.gz（不占 API 配额）在内存里扫文本文件

共同规则（与旧 cms_hunter 一致）：
- 正则只认 http(s)://.../provide/vod...，统一截断到 provide/vod 并补 `/`
- 同 API、同 host 去重；过滤 localhost/内网/示例域名
- 输出 CmsSite(type=1)，additional["_real_host"] 供后续过滤/评分使用
"""
from __future__ import annotations

import base64
import random
import re
import string
import tarfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Iterable, List, Optional, Tuple
from urllib.parse import urlparse

import requests

from script.model.site_model import CmsSite
from script.service.crawler.base_crawler import BaseCrawler
from script.utils.log_helper import log_info, log_warn

GITHUB_API = "https://api.github.com"
RAW_BASE = "https://raw.githubusercontent.com"
CODELOAD_BASE = "https://codeload.github.com"
GREPAPP_API = "https://grep.app/api/search"
# grep.app 前置了 UA 过滤：非浏览器 UA 一律 429（返回 HTML 拒绝页而不是 JSON），
# 所以这条通道单独用浏览器 UA + JSON Accept，不能复用 GitHub 的 UA
_BROWSER_UAS = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36 Edg/130.0.0.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
)
_BROWSER_HEADERS = {
    "User-Agent": _BROWSER_UAS[0],
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Referer": "https://grep.app/",
    "Origin": "https://grep.app",
}

_CODE_SEARCH_TIMEOUT = 15
# grep.app 风控冷却：被 HTML 429 拦一次后，30 分钟内不再尝试（避免每轮都撞墙、越撞越黑）
_GREP_COOLDOWN_FILE = Path(__file__).resolve().parents[3] / "output" / "cache" / "grep_cooldown.txt"


def _grep_on_cooldown() -> bool:
    try:
        return float(_GREP_COOLDOWN_FILE.read_text(encoding="utf-8").strip() or 0) > time.time()
    except Exception:  # noqa: BLE001
        return False


def _set_grep_cooldown(minutes: int) -> None:
    try:
        _GREP_COOLDOWN_FILE.parent.mkdir(parents=True, exist_ok=True)
        _GREP_COOLDOWN_FILE.write_text(str(time.time() + minutes * 60), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
_FILE_TIMEOUT = 12
_FILE_SIZE_LIMIT = 2 * 1024 * 1024        # 单个文本文件最多读 2MB
_SCAN_SUFFIX = (".json", ".txt", ".md", ".xml", ".js", ".py", ".yaml", ".yml", ".ini", ".conf")
_SKIP_HOST = ("localhost", "127.", "0.0.0.0", "192.168.", "10.", "172.16.",
              "example.com", "xxx.com", "yourdomain", "test.com", "abc.com")
_API_RE = re.compile(r"""https?://[^\s"'<>()\\，。；;]+?/provide/vod[^\s"'<>()\\，。；;]*""", re.I)
_MAX_RESULT = 300
# 已知高产的聚合仓库：repo search 按"最近更新"排会混进大量空壳仓库，
# 先用这些种子仓库兜底，再叠加搜索结果
_SEED_REPOS = (
    ("thevip001/tvbox-agg", "main", 0),
    ("pettryi/tvbox-subscribe", "main", 0),
    ("pettryi/tvbox-subscribe-adult", "main", 0),
)


def gen_temp_numeric_id() -> str:
    """生成12位不重复随机数字字符串，github抓取阶段临时id"""
    return ''.join(random.choices(string.digits, k=12))


def normalize_cms_api(raw_api: str) -> str:
    """把 api 统一截断到 provide/vod，末尾补 `/`。

    https://xxx/provide/vod?ac=list → https://xxx/provide/vod/
    """
    idx = raw_api.find("provide/vod")
    if idx == -1:
        return raw_api
    return raw_api[: idx + len("provide/vod")] + "/"


def _host_ok(api: str) -> str:
    try:
        host = (urlparse(api).netloc or "").split("@")[-1].split(":")[0].lower()
    except Exception:  # noqa: BLE001
        return ""
    if not host or any(bad in host for bad in _SKIP_HOST):
        return ""
    return host


def extract_apis(text: str) -> List[str]:
    """从任意文本里提取并标准化 provide/vod 接口。"""
    if not text:
        return []
    text = text.replace("\\/", "/")
    out: List[str] = []
    for m in _API_RE.findall(text):
        api = normalize_cms_api(m.strip().strip("\"'"))
        if api.lower().startswith(("http://", "https://")) and _host_ok(api):
            out.append(api)
    return out


def _raw_val(v: Any) -> str:
    """grep.app 的字段有时是字符串，有时是 {"raw": ...}；统一取值。"""
    if isinstance(v, dict):
        return str(v.get("raw") or "")
    return str(v or "")


class GithubCrawler(BaseCrawler):
    def __init__(
        self,
        keyword_list: List[str],
        github_token: str = "",
        page_size: int = 50,
        max_page: int = 3,
        request_delay: float = 1.5,
        proxy_prefix: str = "",
        workers: int = 8,
        max_repo: int = 20,
    ):
        self.keyword_list = keyword_list or ["provide/vod"]
        self.github_token = (github_token or "").strip()
        self.page_size = max(1, min(100, int(page_size)))
        self.max_page = max(1, int(max_page))
        self.request_delay = max(0.5, float(request_delay))
        self.proxy_prefix = (proxy_prefix or "").strip()
        self.workers = max(2, int(workers))
        self.max_repo = max(1, int(max_repo))

        self.session = requests.Session()
        self.session.headers.update({
            "Accept": "application/vnd.github+json",
            "User-Agent": "tvbox-source/1.0 (+https://github.com)",
        })
        if self.github_token:
            self.session.headers["Authorization"] = f"Bearer {self.github_token}"

        self._seen_api: set[str] = set()
        self._seen_host: set[str] = set()
        self._results: List[CmsSite] = []
        self._lock_reason = ""
        self._stats = {"code": 0, "grep": 0, "repo": 0, "files": 0, "api": 0}

    # ------------------------------------------------------------ 通用请求
    def _get(self, url: str, **kwargs) -> Optional[requests.Response]:
        try:
            resp = self.session.get(url, timeout=kwargs.pop("timeout", _CODE_SEARCH_TIMEOUT), **kwargs)
        except Exception as e:  # noqa: BLE001
            log_warn(f"github 请求失败 {url[:80]}: {type(e).__name__}: {str(e)[:60]}")
            return None
        if resp.status_code in (401, 403):
            remaining = resp.headers.get("X-RateLimit-Remaining")
            self._lock_reason = (
                "token 无效/无 code search 权限" if resp.status_code == 401
                else f"API 受限/限流（remaining={remaining}）"
            )
            log_warn(f"github API {resp.status_code}：{self._lock_reason}")
        return resp

    def _raw_url(self, repo: str, ref: str, path: str) -> str:
        url = f"{RAW_BASE}/{repo}/{ref or 'HEAD'}/{path}"
        return f"{self.proxy_prefix.rstrip('/')}/{url}" if self.proxy_prefix else url

    def _read_text(self, url: str, limit: int = _FILE_SIZE_LIMIT) -> str:
        try:
            resp = requests.get(url, timeout=_FILE_TIMEOUT, stream=True, verify=False,
                                headers={"User-Agent": self.session.headers["User-Agent"]})
            if resp.status_code != 200:
                resp.close()
                return ""
            body = resp.raw.read(limit, decode_content=True) or b""
            resp.close()
            return body.decode("utf-8", "ignore")
        except Exception:  # noqa: BLE001
            return ""

    # ------------------------------------------------------------ 结果收集
    def _add_api(self, api: str, html_url: str) -> bool:
        if len(self._results) >= _MAX_RESULT:
            return False
        host = _host_ok(api)
        if not host or api in self._seen_api or host in self._seen_host:
            return False
        self._seen_api.add(api)
        self._seen_host.add(host)
        temp_id = gen_temp_numeric_id()
        site = CmsSite(
            key=f"gh_temp_{temp_id}",
            api=api,
            type=1,
            searchable=1,
            quickSearch=1,
            filterable=0,
            changeable=0,
        )
        site.name = f"gh_temp_{temp_id}"
        site.repo_url = html_url
        site.additional["_real_host"] = host
        self._results.append(site)
        self._stats["api"] += 1
        return True

    def _collect_from_text(self, text: str, html_url: str) -> int:
        n = 0
        for api in extract_apis(text):
            if self._add_api(api, html_url):
                n += 1
        return n

    # ------------------------------------------------------------ 通道 1：code search
    def _code_search(self) -> int:
        if not self.github_token:
            self._lock_reason = "未配置 github_token"
            log_info("github: 未配置 token，跳过 code search（改用免登录通道）")
            return 0
        got = 0
        hit_files: List[Tuple[str, str, str]] = []   # repo, path, ref
        for q in self.keyword_list:
            for page in range(1, self.max_page + 1):
                resp = self._get(f"{GITHUB_API}/search/code", params={
                    "q": q, "per_page": self.page_size, "page": page,
                })
                if resp is None:
                    break
                if resp.status_code != 200:
                    log_warn(f"github code search HTTP {resp.status_code} q={q} page={page}")
                    break
                items = (resp.json() or {}).get("items") or []
                if not items:
                    log_info(f"github code search 无更多结果：{q} page={page}")
                    break
                for it in items:
                    repo = (it.get("repository") or {}).get("full_name") or ""
                    path = it.get("path") or ""
                    ref = (it.get("repository") or {}).get("default_branch") or "HEAD"
                    if repo and path:
                        hit_files.append((repo, path, ref))
                if len(hit_files) >= 800:
                    break
        log_info(f"github code search 命中文件 {len(hit_files)} 个，开始并发拉取 raw")
        got += self._fetch_files(hit_files, "code")
        self._stats["code"] = got
        return got

    def _fetch_files(self, files: Iterable[Tuple[str, str, str]], tag: str) -> int:
        got = 0
        todo = [(r, p, ref) for r, p, ref in files if p.lower().endswith(_SCAN_SUFFIX)]
        if not todo:
            return 0

        def _work(item: Tuple[str, str, str]) -> int:
            repo, path, ref = item
            url = self._raw_url(repo, ref, path)
            text = self._read_text(url)
            if not text:
                return 0
            return self._collect_from_text(text, f"https://github.com/{repo}/blob/{ref}/{path}")

        with ThreadPoolExecutor(max_workers=self.workers) as ex:
            for fut in as_completed([ex.submit(_work, f) for f in todo]):
                try:
                    got += fut.result()
                except Exception:  # noqa: BLE001
                    pass
                self._stats["files"] += 1
        log_info(f"github[{tag}] 扫描文件 {len(todo)} 个，新增候选 API {got} 个")
        return got

    # ------------------------------------------------------------ 通道 2：grep.app
    def _grep_pick(self, session: requests.Session, q: str, page: int) -> Optional[requests.Response]:
        """带 UA 轮换和退避的 grep.app 请求；彻底失败返回 None。"""
        for i in range(2):
            headers = dict(_BROWSER_HEADERS)
            headers["User-Agent"] = _BROWSER_UAS[i % len(_BROWSER_UAS)]
            try:
                resp = session.get(GREPAPP_API, params={"q": q, "page": page},
                                   headers=headers, timeout=_CODE_SEARCH_TIMEOUT)
            except Exception as e:  # noqa: BLE001
                log_info(f"grep.app 请求异常（{type(e).__name__}），跳过该通道")
                return None
            if resp.status_code == 200:
                return resp
            if resp.status_code == 429:
                ct = resp.headers.get("Content-Type", "")
                if "html" in ct:
                    log_info("grep.app 返回 HTML 429（UA/IP 风控），不再重试")
                    return None
                log_info(f"grep.app 429（第 {i + 1} 次，JSON 限流），退避 10s")
                time.sleep(10.0)
                continue
            log_info(f"grep.app HTTP {resp.status_code}，跳过该通道")
            return None
        return None

    def _grep_app(self) -> int:
        got = 0
        hit_files: List[Tuple[str, str, str]] = []
        if _grep_on_cooldown():
            log_info("grep.app 处于风控冷却期（上次被 HTML 429 拦截），本轮跳过该通道")
            return 0
        # 先访问首页拿 cookie，模拟真实浏览器会话，降低被边缘风控拦的概率
        session = requests.Session()
        try:
            session.get("https://grep.app/", headers={"User-Agent": _BROWSER_UAS[0],
                        "Accept": "text/html,application/xhtml+xml"}, timeout=_CODE_SEARCH_TIMEOUT)
        except Exception:  # noqa: BLE001
            pass
        for q in ("provide/vod",):
            for page in range(1, min(self.max_page, 2) + 1):
                resp = self._grep_pick(session, q, page)
                if resp is None:
                    # 限流/风控是整站级的，再换 query 也一样被拒，直接收手并冷却
                    _set_grep_cooldown(30)
                    log_info(f"grep.app 风控拦截，进入 30 分钟冷却（已命中文件 {len(hit_files)} 个）")
                    got += self._fetch_files(hit_files[:400], "grep")
                    self._stats["grep"] = got
                    return got
                try:
                    hits = ((resp.json() or {}).get("hits") or {}).get("hits") or []
                except Exception:  # noqa: BLE001
                    log_info("grep.app 返回非 JSON，跳过该通道")
                    break
                if not hits:
                    break
                for h in hits:
                    repo = _raw_val(h.get("repo"))
                    path = _raw_val(h.get("path"))
                    ref = _raw_val(h.get("branch")) or "HEAD"
                    if repo and path:
                        hit_files.append((repo, path, ref))
                time.sleep(1.0)
        log_info(f"grep.app 命中文件 {len(hit_files)} 个")
        got += self._fetch_files(hit_files[:400], "grep")
        self._stats["grep"] = got
        return got

    # ------------------------------------------------------------ 通道 3：repo search + tarball
    def _repo_queries(self) -> List[str]:
        qs = []
        for kw in self.keyword_list:
            base = re.sub(r"(language:|path:|filename:|extension:)\S+", " ", kw).strip()
            if "/" in base or not base:
                base = "tvbox"
            qs.append(base[:40])
        qs.extend(["tvbox", "tvbox 接口", "tvbox source", "影视接口 json", "tvbox api", "tvbox cms"])
        return list(dict.fromkeys(qs))[:8]

    def _repo_search(self) -> int:
        repos: List[Tuple[str, str, int]] = list(_SEED_REPOS) + []
        for q in self._repo_queries():
            resp = self._get(f"{GITHUB_API}/search/repositories", params={
                "q": f"{q} in:name,description,readme", "per_page": 20, "page": 1, "sort": "stars",
            })
            if resp is None or resp.status_code != 200:
                continue
            for it in (resp.json() or {}).get("items") or []:
                full = it.get("full_name") or ""
                branch = it.get("default_branch") or "main"
                size = int(it.get("size") or 0)
                desc = (it.get("description") or "").lower()
                # 仓库搜索会命中"README 里提过 tvbox"的泛仓库（如 awesome 列表），
                # 只有名字或描述确实与 tvbox 相关才收
                if "tvbox" not in full.lower() and "tvbox" not in desc:
                    continue
                if full and not it.get("archived") and 0 < size <= 150_000:
                    repos.append((full, branch, size))
            if len(repos) >= self.max_repo:
                break
            time.sleep(self.request_delay)
        repos = list(dict.fromkeys(repos))[: self.max_repo]
        if not repos:
            log_warn("github repo search 无可用仓库（可能被限流）")
            return 0
        got = 0

        def _work(repo: Tuple[str, str, int]) -> int:
            return self._scan_tarball(*repo)

        with ThreadPoolExecutor(max_workers=min(4, self.workers)) as ex:
            for fut in as_completed([ex.submit(_work, r) for r in repos]):
                try:
                    got += fut.result()
                except Exception:  # noqa: BLE001
                    pass
        log_info(f"github[repo] 扫描仓库 {len(repos)} 个，新增候选 API {got} 个")
        self._stats["repo"] = got
        return got

    def _scan_repo_tree(self, repo: str, branch: str) -> Optional[int]:
        """用 git trees API 列文件路径，只拉候选文本（比扫整包快且不受大文件拖累）。

        返回 None 表示 trees 接口不可用（限流/404），由调用方回退 tarball。
        """
        resp = self._get(f"{GITHUB_API}/repos/{repo}/git/trees/{branch}",
                         params={"recursive": "1"}, timeout=20)
        if resp is None or resp.status_code != 200:
            return None
        tree = (resp.json() or {}).get("tree") or []
        files: List[Tuple[str, str, str]] = []
        for it in tree:
            if it.get("type") != "blob":
                continue
            path = it.get("path") or ""
            size = int(it.get("size") or 0)
            if size > _FILE_SIZE_LIMIT or not path.lower().endswith(_SCAN_SUFFIX):
                continue
            files.append((repo, path, branch))
        if not files:
            return 0
        # 优先名字像配置/接口清单的文件，避免按字母序只扫到无关文本
        def _score(f: Tuple[str, str, str]) -> int:
            p = f[1].lower()
            return sum(1 for k in ("api", "cms", "tvbox", "source", "config", "list", "json") if k in p)
        files.sort(key=_score, reverse=True)
        return self._fetch_files(files[:40], f"tree:{repo}")

    def _scan_tarball(self, repo: str, branch: str, size_kb: int) -> int:
        """扫描仓库：优先 trees API 拉候选文件，失败再回退 tar.gz 流式扫描。"""
        tree_got = self._scan_repo_tree(repo, branch)
        if tree_got is not None:
            log_info(f"github[{repo}] trees 扫描完成，新增 {tree_got} 个 API")
            return tree_got

        url = f"{CODELOAD_BASE}/{repo}/tar.gz/refs/heads/{branch}"
        log_info(f"github[{repo}] 开始扫描（仓库约 {size_kb // 1024}MB）")
        got = 0
        scanned = 0
        members = 0
        resp = None
        watchdog = None
        try:
            resp = requests.get(url, timeout=(6, 20), stream=True, verify=False,
                                headers={"User-Agent": self.session.headers["User-Agent"]})
            if resp.status_code != 200:
                log_info(f"github[{repo}] tarball HTTP {resp.status_code}")
                return 0
            resp.raw.decode_content = False   # tar.gz 需要原始字节

            # 硬性墙钟：大仓库里可能夹着几百 MB 的视频文件，tar 流式跳过也要读完字节，
            # 到点直接 close 连接打断读取，保留已扫到的结果
            import threading
            watchdog = threading.Timer(25.0, lambda: resp.close())
            watchdog.daemon = True
            watchdog.start()

            tf = tarfile.open(fileobj=resp.raw, mode="r|gz")
            for member in tf:
                members += 1
                if members > 5000 or scanned >= 300:
                    break
                if not member.isfile():
                    continue
                if member.size > _FILE_SIZE_LIMIT:
                    continue
                name = member.name.lower()
                if not name.endswith(_SCAN_SUFFIX):
                    continue
                fh = tf.extractfile(member)
                if fh is None:
                    continue
                text = fh.read().decode("utf-8", "ignore")
                scanned += 1
                got += self._collect_from_text(
                    text, f"https://github.com/{repo}/blob/{branch}/{member.name}")
        except Exception as e:  # noqa: BLE001
            log_info(f"github[{repo}] 扫描提前结束（{type(e).__name__}），已扫 {scanned} 文件")
        finally:
            if watchdog is not None:
                watchdog.cancel()
            try:
                if resp is not None:
                    resp.close()
            except Exception:  # noqa: BLE001
                pass
        if got:
            log_info(f"github[{repo}] 扫 {scanned} 文件，新增 {got} 个 API")
        else:
            log_info(f"github[{repo}] 扫 {scanned} 文件，无命中")
        return got

    # ------------------------------------------------------------ 入口
    def crawl(self) -> List[CmsSite]:
        log_info(f"github CMS 爬虫启动：关键词={self.keyword_list} "
                 f"token={'有' if self.github_token else '无'} 页数={self.max_page} 每页={self.page_size}")
        t0 = time.perf_counter()

        # 有 token：code search 最准，先走；失败再看免登录通道
        code_ok = False
        if self.github_token:
            code_ok = self._code_search() > 0
        if not code_ok:
            self._grep_app()
            self._repo_search()
        if not self._results:
            log_warn(f"github 三通道均未取出候选 API（{self._lock_reason or '无命中'}）")

        log_info(f"github CMS 爬虫完成：候选 {len(self._results)} 个（code={self._stats['code']} "
                 f"grep={self._stats['grep']} repo={self._stats['repo']} 文件={self._stats['files']}）"
                 f" 耗时={time.perf_counter() - t0:.1f}s")
        return self._results
