"""py 源运行时 —— chaquopy 同构模拟。

加载流程对齐 chaquo/src/main/python/app.py:spider()：
  1. api 是 http(s):// → 下载到按源哈希隔离的目录；否则视为内联代码/本地路径落盘
  2. 用 importlib 在唯一 `sd_*` 包命名空间下执行模块，再实例化 `Spider()`
  3. 注入 obj.siteKey（对齐 chaquo/Spider.java obj.put("siteKey", key)）
  4. init(extend_json_string)   ← 序列化差异 #1

调用序列化（对齐 chaquo/Spider.java）：
  - categoryContent(tid, pg, filter, extend_json_string)   # extend 是 JSON 字符串
  - detailContent(ids_json_string)                          # JSON 数组字符串
  - playerContent(flag, id, vipFlags_json_string)           # JSON 字符串

说明：源代码 `from base.spider import Spider` 默认命中 py_base 桩；
PyRuntime 初始化时会尝试把 `script/vendor/base/spider.py` 注册为 `base.spider`，
拿到带 fetch/post/html/getCache 的真实 helper，失败才退回桩。
"""

from __future__ import annotations

import ast
import builtins
import hashlib
import importlib.abc
import importlib.util
import json
import logging
import os
import re
import sys
import tempfile
import threading
import time
import types
import urllib.request
import uuid
from urllib.parse import quote

from .py_base import Spider as BaseSpider  # noqa: F401  (供 sys.modules 导出)
from .py_base import PyDialog, PyJs, PyLocal, PyNet
from .js_runtime import JsRuntime

log = logging.getLogger("spider-doctor.pyrt")


class PyLoadError(Exception):
    """源加载失败（下载/语法/实例化）。"""


class PyRuntimeError(Exception):
    """源码调用超时/运行已失效。"""


# chaquo app.py::encode_json() 的输出契约：这些方法只允许 dict/list（liveContent 额外允许字符串），
# isVideoFormat/manualVideoCheck 只允许 bool。桌面端不再把标量/字符串静默当 JSON 接受，
# 否则 checker.parse_result() 会拿到非法文档后返回 {}，把源问题伪装成“空列表”。
_OBJECT_RESULT_LABELS = frozenset({
    "homeContent", "homeVideoContent", "categoryContent", "detailContent",
    "searchContent", "playerContent", "action",
})
_BOOL_RESULT_LABELS = frozenset({"isVideoFormat", "manualVideoCheck"})


def _check_result_contract(label: str, raw: object) -> None:
    if label in _OBJECT_RESULT_LABELS:
        if not isinstance(raw, (dict, list)):
            raise TypeError(f"RuntimeContractError: {label} 必须返回 dict/list，实际 {type(raw).__name__}")
    elif label == "liveContent":
        if not isinstance(raw, (str, dict, list)):
            raise TypeError(f"RuntimeContractError: liveContent 必须返回 str/dict/list，实际 {type(raw).__name__}")
    elif label in _BOOL_RESULT_LABELS:
        if not isinstance(raw, bool):
            raise TypeError(f"RuntimeContractError: {label} 必须返回 bool，实际 {type(raw).__name__}")


def _ensure_base_modules() -> None:
    """先把 base.spider / base 注册成桩；PyRuntime 初始化时再尝试替换为真实 base。"""
    py_base_mod = importlib.import_module(".py_base", __package__)
    base_pkg = types.ModuleType("base")
    base_pkg.__path__ = []  # 标记为包
    base_pkg.spider = py_base_mod
    sys.modules.setdefault("base", base_pkg)
    sys.modules["base.spider"] = py_base_mod


_ensure_base_modules()

_STUB_BASE = sys.modules["base.spider"]


def _resolve_base_root(base_root: str | None) -> str | None:
    """返回“包含 base/ 的目录”。

    新布局 base 在 `script/vendor/base`，默认传入 `script/vendor`；
    同时兼容旧配置/旧环境变量传入项目根（此时自动找 `script/vendor`）。
    """
    if not base_root:
        return None
    root = os.path.abspath(base_root)
    if os.path.isfile(os.path.join(root, "base", "spider.py")):
        return root
    legacy = os.path.join(root, "script", "vendor")
    if os.path.isfile(os.path.join(legacy, "base", "spider.py")):
        return legacy
    return root


def use_project_base(project_root: str | None) -> None:
    """把 `script/vendor/base/spider.py` 注册为 base.spider。

    这是 VENDOR 补丁 P1：原实现把空桩无条件写入 sys.modules["base.spider"]，
    会让 `from base.spider import Spider` 拿到没有 fetch() 的桩，源一调用就 AttributeError。
    找不到真实 base 或加载失败时安全退回桩。

    project_root 传“包含 base/ 的目录”（新布局为 script/vendor）；
    旧调用传项目根也能自动解析到 script/vendor。
    """
    root = _resolve_base_root(project_root)
    if not root:
        return
    cand = os.path.join(root, "base", "spider.py")
    if not os.path.isfile(cand):
        log.warning("未找到真实 base/spider.py（%s），继续使用 py_base 桩", cand)
        return

    base_pkg = sys.modules.get("base")
    if base_pkg is None:
        base_pkg = types.ModuleType("base")
        sys.modules["base"] = base_pkg
    base_pkg.__path__ = [os.path.join(root, "base")]
    if root not in sys.path:
        sys.path.insert(0, root)

    spec = importlib.util.spec_from_file_location("base.spider", cand)
    if spec is None or spec.loader is None:
        log.warning("无法构建 base.spider 模块 spec，继续使用桩")
        return
    real = importlib.util.module_from_spec(spec)
    sys.modules["base.spider"] = real
    try:
        spec.loader.exec_module(real)
    except Exception as e:  # noqa: BLE001  缺 requests/lxml 等依赖时退回桩
        log.warning("加载真实 base.spider 失败，退回桩: %s: %s", type(e).__name__, e)
        sys.modules["base.spider"] = _STUB_BASE
        base_pkg.spider = _STUB_BASE
    else:
        base_pkg.spider = real
        log.info("已启用真实 base.spider（helper 版）: %s", cand)


def _fetch(url: str, timeout: float = 30.0) -> bytes:
    # urllib 不接受带原始中文的 URL；订阅里常见 `.../py/茶杯狐.py`，先按 URL
    # 规则转义路径，保留已有 %XX 占位符，避免二次编码。
    safe_url = quote(url, safe=":/?#[]@!$&'()*+,;=%")
    req = urllib.request.Request(safe_url, headers={"User-Agent": "okhttp/4.10.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 (测活工具按需访问)
        return resp.read()


class _LocalLoader(importlib.abc.Loader):
    """给源目录模块补一个唯一命名空间感知的 __import__。"""

    def __init__(self, loader, src_dir: str, prefix: str):
        self.loader = loader
        self.src_dir = src_dir
        self.prefix = prefix

    def create_module(self, spec):
        return self.loader.create_module(spec)

    def exec_module(self, module):
        module.__dict__["__builtins__"] = {
            **vars(builtins),
            "__import__": _make_import_wrapper(self.src_dir, self.prefix),
        }
        self.loader.exec_module(module)


class _SourceLocalFinder(importlib.abc.MetaPathFinder):
    """把源目录里的模块/包加载到唯一命名空间，避免多个站点撞 sys.modules。

    源模块本身被标记成包（__path__=src_dir），所以相对导入和通过 `_local_import`
    改写后的顶层导入都会映射到 `<mod_name>.*`；销毁时由 loaded 列表统一清理。
    """

    def __init__(self, src_dir: str, prefix: str):
        self.src_dir = src_dir
        self.prefix = prefix
        self.loaded: list[str] = []

    def _relative(self, fullname: str) -> str:
        if fullname == self.prefix:
            return ""
        if fullname.startswith(self.prefix + "."):
            return fullname[len(self.prefix) + 1:]
        return ""

    def find_spec(self, fullname, path=None, target=None):
        # 只处理本源的唯一命名空间；顶层 import 由 _make_import_wrapper 改写。
        rel = self._relative(fullname)
        if not rel:
            return None
        base = os.path.join(self.src_dir, *rel.split("."))
        py = base + ".py"
        pkg = os.path.join(base, "__init__.py")
        unique = f"{self.prefix}.{rel}"
        if os.path.isfile(pkg):
            spec = importlib.util.spec_from_file_location(
                unique, pkg, submodule_search_locations=[base]
            )
            if spec:
                spec.loader = _LocalLoader(spec.loader, self.src_dir, self.prefix)
                self.loaded.append(unique)
            return spec
        if os.path.isfile(py):
            spec = importlib.util.spec_from_file_location(unique, py)
            if spec:
                spec.loader = _LocalLoader(spec.loader, self.src_dir, self.prefix)
                self.loaded.append(unique)
            return spec
        return None

    def cleanup(self):
        for name in list(self.loaded):
            sys.modules.pop(name, None)
        self.loaded.clear()


def _make_import_wrapper(src_dir: str, prefix: str, ensure=None):
    """把源目录内的顶层 import 改写到唯一命名空间，避免跨站点 util/base 串用。"""
    raw_import = builtins.__import__

    def local_import(name, globals=None, locals=None, fromlist=(), level=0):
        if level == 0 and name and not name.startswith("_"):
            top = name.split(".", 1)[0]
            exists = os.path.isfile(os.path.join(src_dir, top + ".py")) or os.path.isfile(
                os.path.join(src_dir, top, "__init__.py")
            )
            if exists:
                target = f"{prefix}.{name}"
                # `import util` 的 fromlist 为空，但目标名带包前缀；直接 __import__
                # 会返回顶层包 sd_x 而不是 sd_x.util，这里用 ("*",) 取回叶子模块。
                if not fromlist and "." not in name:
                    return raw_import(target, globals, locals, ("*",), 0)
                return raw_import(target, globals, locals, fromlist, level)
            # 对齐 FongMi runtime._import：标准 import 失败后按需下载同名 .py，再重试。
            try:
                return raw_import(name, globals, locals, fromlist, level)
            except ModuleNotFoundError:
                if ensure is not None and ensure(name):
                    target = f"{prefix}.{name}"
                    if not fromlist and "." not in name:
                        return raw_import(target, globals, locals, ("*",), 0)
                    return raw_import(target, globals, locals, fromlist, level)
                raise
        return raw_import(name, globals, locals, fromlist, level)

    return local_import


def _declared_deps(code: str) -> list[str]:
    """从 getDependence() 读取声明；优先 AST，语法不合法时退回正则。"""
    try:
        import ast
        tree = ast.parse(code)
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "getDependence":
                for stmt in ast.walk(node):
                    if isinstance(stmt, ast.Return) and stmt.value is not None:
                        try:
                            value = ast.literal_eval(stmt.value)
                            if isinstance(value, (list, tuple)):
                                return [str(v) for v in value]
                        except Exception:  # noqa: BLE001
                            pass
    except Exception:  # noqa: BLE001
        pass
    m = re.search(r"def\s+getDependence\s*\([^)]*\)\s*:\s*(.*?)(?=\n\s*def\s|\Z)", code, re.S)
    if not m:
        return []
    return re.findall(r"['\"]([^'\"]+\.py)['\"]", m.group(1))


def _dep_rel(dep: str) -> str:
    dep = str(dep).strip()
    if dep.startswith("./"):
        dep = dep[2:]
    if dep.endswith(".py"):
        return dep.replace("\\", "/")
    return dep.replace(".", "/") + ".py"


def _predownload_deps(code: str, origin: str, src_dir: str, timeout: float, depth: int = 2) -> None:
    """在模块 exec 之前预取 getDependence 声明的远程依赖（含一层嵌套声明）。"""
    if depth <= 0 or not origin.startswith("http"):
        return
    base_url = origin.split("?", 1)[0].rsplit("/", 1)[0]
    for dep in _declared_deps(code):
        rel = _dep_rel(dep)
        dest = os.path.join(src_dir, rel)
        if os.path.exists(dest):
            try:
                with open(dest, "r", encoding="utf-8") as f:
                    _predownload_deps(f.read(), origin, src_dir, timeout, depth - 1)
            except Exception:  # noqa: BLE001
                pass
            continue
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        for candidate in (f"{base_url}/{rel}", f"{base_url}/{dep}"):
            try:
                with open(dest, "wb") as f:
                    f.write(_fetch(candidate, timeout))
                log.info("依赖已预取: %s", candidate)
                try:
                    with open(dest, "r", encoding="utf-8") as f:
                        _predownload_deps(f.read(), origin, src_dir, timeout, depth - 1)
                except Exception:  # noqa: BLE001
                    pass
                break
            except Exception as e:  # noqa: BLE001
                log.warning("依赖预取失败 %s: %s", candidate, e)


def _ensure_dependency(name: str, origin: str, src_dir: str, timeout: float) -> bool:
    """按 FongMi runtime._import 的兜底逻辑，按需下载缺失的同名模块。"""
    if not origin.startswith("http") or not name:
        return False
    top = str(name).split(".", 1)[0]
    if os.path.isfile(os.path.join(src_dir, top + ".py")) or os.path.isfile(
        os.path.join(src_dir, top, "__init__.py")
    ):
        return True
    base_url = origin.split("?", 1)[0].rsplit("/", 1)[0]
    rel = top.replace(".", "/")
    candidates = (
        (rel + ".py", f"{base_url}/{rel}.py"),
        (rel + "/__init__.py", f"{base_url}/{rel}/__init__.py"),
    )
    for rel_path, url in candidates:
        dest = os.path.join(src_dir, rel_path)
        try:
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            tmp = dest + f".{os.getpid()}.dl"
            with open(tmp, "wb") as f:
                f.write(_fetch(url, timeout))
            os.replace(tmp, dest)
            log.info("依赖已按需下载: %s", url)
            return True
        except Exception as e:  # noqa: BLE001
            log.warning("依赖按需下载失败 %s: %s", url, e)
    return False


def _source_ttl_seconds() -> float:
    """远程 py 源缓存 TTL；0 表示每次加载都刷新。可用环境变量覆盖。"""
    try:
        return max(0.0, float(os.environ.get("SPIDER_DOCTOR_PY_SOURCE_TTL", "900")))
    except (TypeError, ValueError):
        return 900.0


def load_spider(api: str, site_key: str, ext: str, cache_dir: str | None = None, timeout: float = 30.0):
    """加载 py 源，返回 (spider实例, 模块信息dict)。对齐 app.py:spider()。"""
    cache_dir = cache_dir or os.path.join(tempfile.gettempdir(), "spider-doctor-py")
    os.makedirs(cache_dir, exist_ok=True)

    if api.startswith("http"):
        name = os.path.basename(api.split("?")[0]) or "remote.py"
        if not name.endswith(".py"):
            name += ".py"
        # 每个远程源单独一个目录，避免不同站点的 util.py 互相覆盖/串用。
        src_dir = os.path.join(cache_dir, hashlib.md5(api.encode()).hexdigest()[:12])
        os.makedirs(src_dir, exist_ok=True)
        path = os.path.join(src_dir, name)
        ttl = _source_ttl_seconds()
        stale = True
        if os.path.exists(path):
            stale = ttl <= 0 or (time.time() - os.path.getmtime(path)) > ttl
        if stale:
            try:
                tmp = path + f".{os.getpid()}.dl"
                with open(tmp, "wb") as f:
                    f.write(_fetch(api, timeout))
                os.replace(tmp, path)
            except Exception as e:  # noqa: BLE001
                if not os.path.exists(path):
                    raise
                log.warning("远程源刷新失败，继续使用旧缓存 %s: %s", api, e)
        origin = api
    else:
        # 内联代码或本地路径
        if os.path.exists(api):
            path, origin = api, api
        else:
            fd, path = tempfile.mkstemp(suffix=".py", dir=cache_dir)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(api)
            origin = "<inline>"

    mod_name = "sd_" + hashlib.md5((origin + site_key).encode()).hexdigest()[:12] + "_" + uuid.uuid4().hex[:8]
    # 源目录不加入 sys.path：所有本地模块都通过 _SourceLocalFinder 映射到
    # `<mod_name>.*`，避免不同站点的同名 util/base/json 互相覆盖。
    src_dir = os.path.dirname(os.path.abspath(path))
    try:
        with open(path, "r", encoding="utf-8") as f:
            _predownload_deps(f.read(), origin, src_dir, timeout)
    except Exception as e:  # noqa: BLE001
        log.warning("预取依赖失败: %s", e)
    finder = _SourceLocalFinder(src_dir, mod_name)
    sys.meta_path.insert(0, finder)
    # 把源模块标记为包：源码里的 `import util` / `from foo import bar` 会映射到
    # `<mod_name>.util` / `<mod_name>.foo`，包内相对导入也走同一命名空间。
    spec = importlib.util.spec_from_file_location(
        mod_name, path, submodule_search_locations=[src_dir]
    )
    if spec is None or spec.loader is None:
        raise PyLoadError(f"无法构建模块: {path}")
    module = importlib.util.module_from_spec(spec)
    # 顶层 import 改写到唯一命名空间；相对导入/包内导入仍走标准机制。
    module.__dict__["__builtins__"] = {
        **vars(builtins),
        "__import__": _make_import_wrapper(
            src_dir,
            mod_name,
            ensure=lambda name: _ensure_dependency(name, origin, src_dir, timeout),
        ),
    }

    # 依赖下载：先读源码里声明的 getDependence（加载后再调实例的，这里是预下载兜底）
    sys.modules[mod_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception as e:
        finder.cleanup()
        try:
            sys.meta_path.remove(finder)
        except ValueError:
            pass
        raise PyLoadError(f"模块执行失败: {type(e).__name__}: {e}") from e

    klass = getattr(module, "Spider", None)
    if klass is None:
        finder.cleanup()
        try:
            sys.meta_path.remove(finder)
        except ValueError:
            pass
        raise PyLoadError("模块中没有 Spider 类")

    try:
        inst = klass()
    except Exception as e:
        finder.cleanup()
        try:
            sys.meta_path.remove(finder)
        except ValueError:
            pass
        raise PyLoadError(f"Spider() 实例化失败: {type(e).__name__}: {e}") from e

    inst.siteKey = site_key  # 对齐 chaquo/Spider.java obj.put("siteKey", siteKey)
    # 对齐 chaquo/Spider.java 的 setExtra：net/local/js/dialog 在 init 前注入。
    # 源在 init 里做登录/cookie 时就能直接 self.net.req(...)
    inst.net = PyNet(site_key)
    inst.local = PyLocal(site_key)
    inst.js = PyJs()
    inst.dialog = PyDialog()

    # FongMi 不会在 init 前调用 getName；部分源把 cfg/name 放在 init 里初始化，
    # 这里提前调用会误报 AttributeError 并让整个源加载失败。名字只用于日志，
    # 取不到就退回实例 name、siteKey 或文件名。
    try:
        loaded_name = inst.getName()
    except Exception:  # noqa: BLE001
        loaded_name = getattr(inst, "name", None)
    loaded_name = str(loaded_name).strip() if loaded_name else (site_key or os.path.basename(path))

    meta = {
        "name": loaded_name,
        "origin": origin,
        "path": path,
        "module": mod_name,
        "finder": finder,
        "src_dir": src_dir,
    }

    # 依赖下载（getDependence）
    deps = []
    try:
        deps = list(inst.getDependence() or [])
    except Exception:
        pass
    if deps and origin.startswith("http"):
        base_url = origin.split("?", 1)[0].rsplit("/", 1)[0]
        dep_dir = os.path.dirname(path)
        for dep in deps:
            dep_file = os.path.join(dep_dir, _dep_rel(dep))
            if not os.path.exists(dep_file):
                try:
                    with open(dep_file, "wb") as f:
                        f.write(_fetch(f"{base_url}/{_dep_rel(dep)}", timeout))
                    log.info("依赖已下载: %s", dep)
                except Exception as e:  # noqa: BLE001
                    log.warning("依赖下载失败 %s: %s", dep, e)

    return inst, meta


class PyRuntime:
    """py 源运行时：四级链路调用，参数序列化与 chaquo/Spider.java 一致。"""

    def __init__(self, api: str, site_key: str, ext: str, timeout: float = 30.0,
                 base_root: str | None = None):
        # 未显式传 base_root 时，默认用与本运行时同级的 script/vendor（内含 base/）。
        if base_root is None:
            base_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
        # VENDOR 补丁 P1：先把 script/vendor/base/spider.py 挂到 base.spider，再加载源
        use_project_base(base_root)
        self.timeout = timeout
        # 源码里的 playerContent()/searchContent() 经常自己发 requests，且不带 timeout。
        # 这些调用一旦卡在不可达域名上，外层 ThreadPoolExecutor 的 as_completed 会永久等，
        # 表现为“进度停在最后一个数字、进程几小时不结束”。这里给每次源码调用加线程级
        # 硬超时；超时后把运行标记为 broken，后续候选直接快速失败，避免继续堆积。
        self.call_timeout = max(1.0, float(timeout))
        self._broken = False
        load_box: dict = {}

        def _do_load():
            try:
                load_box["value"] = load_spider(api, site_key, ext, timeout=timeout)
            except BaseException as e:  # noqa: BLE001
                load_box["error"] = e

        # 下载/执行源模块也在守护线程里做硬超时：个别源的顶层代码会发网络请求，
        # 不能让它把 worker 线程无限占住。
        loader = threading.Thread(target=_do_load, name="py-runtime-load", daemon=True)
        loader.start()
        loader.join(self.call_timeout)
        if loader.is_alive():
            raise PyLoadError(f"源加载超时>{self.call_timeout:.1f}s")
        if "error" in load_box:
            raise load_box["error"]
        self.spider, self.meta = load_box["value"]
        # FongMi JsAdapter.eval 是真实 QuickJS；桌面端用同一个 runner.mjs 的 eval RPC。
        # 懒启动：源不调用 self.js.eval 时不会多起 Node 进程。
        self._js_eval_runtime = JsRuntime("", site_key, "", timeout=self.call_timeout)
        self.spider.js = PyJs(self._js_eval_runtime)
        self.spider.runtime = self
        self._inited = False
        # load_reference 加载到源目录之外的模块，销毁时也要一起清理，避免长期
        # 多站测活时 sys.modules 里留下同名模块。
        self._extra_modules: list[str] = []

    def init(self, extend: str) -> None:
        # 序列化差异 #1：extend 传 JSON 字符串（app.py:init → ru.init(extend) 原样字符串）
        # VENDOR 补丁 P4：签名兼容（init(extend) / init(extend=...)
        def _do_init(val: str):
            try:
                self.spider.init(val if val is not None else "")
            except TypeError:
                self.spider.init(extend=val if val is not None else "")
            # FongMi 的 init 只做初始化，返回值不参与契约；部分源 return self 或 True，
            # 强行 JSON 序列化会把 Spider 对象变成 TypeError。这里统一丢弃返回值。
            return None

        _, _, err = self._call("init", _do_init, extend)
        if err:
            raise PyRuntimeError(f"init 失败: {err}")
        self._inited = True
        # init 后 cfg/name 才就绪的源，现在再取一次展示名；取不到不影响运行。
        try:
            name = self.spider.getName()
            if name:
                self.meta["name"] = str(name).strip()
        except Exception:  # noqa: BLE001
            pass

    def _call(self, label: str, fn, *args):
        t0 = time.monotonic()
        if self._broken:
            return None, 0, "RuntimeTimeout: 运行已因上一调用超时被标记为 broken"

        box: dict = {}

        def _invoke():
            try:
                raw = fn(*args)
                _check_result_contract(label, raw)
                # chaquo 桥 callAttr().toString() 会把 dict/list 序列化；部分源直接 return dict → 统一转 JSON 文本
                if raw is not None and not isinstance(raw, str):
                    raw = json.dumps(raw, ensure_ascii=False)
                box["raw"] = raw
            except BaseException as e:  # noqa: BLE001
                box["err"] = f"{type(e).__name__}: {e}"

        # 必须用守护线程：源码调用超时后底层线程无法强杀，非守护线程会让解释器退出时
        # 再次 join 卡死；守护线程至少不会阻塞进程收尾。
        worker = threading.Thread(
            target=_invoke, name=f"py-runtime-{label}", daemon=True)
        worker.start()
        worker.join(self.call_timeout)
        if worker.is_alive():
            self._broken = True
            dt = int((time.monotonic() - t0) * 1000)
            msg = f"RuntimeTimeout: {label} 超过 {self.call_timeout:.1f}s"
            log.warning("%s（source=%s）", msg, self.meta.get("origin", "?"))
            return None, dt, msg

        dt = int((time.monotonic() - t0) * 1000)
        if "err" in box:
            return None, dt, str(box["err"])
        return box.get("raw"), dt, None

    def home_content(self, flt: bool = True):
        return self._call("homeContent", self.spider.homeContent, flt)

    def home_video_content(self):
        return self._call("homeVideoContent", self.spider.homeVideoContent)

    def category_content(self, tid: str, pg: str, extend: dict):
        # chaquo app.py 侧 str2json(extend) 后才调源码 → py 层收到原生 dict
        return self._call("categoryContent", self.spider.categoryContent, tid, pg, True, extend)

    def detail_content(self, ids: list[str]):
        # chaquo app.py 侧 str2json(array) → py 层收到原生 list
        return self._call("detailContent", self.spider.detailContent, ids)

    def search_content(self, key: str, quick: bool, pg: str | None = None):
        # chaquo 的 searchContent 始终带 pg 参数（默认 "1"）
        return self._call("searchContent", self.spider.searchContent, key, quick, pg or "1")

    def player_content(self, flag: str, ep_id: str, vip_flags: list | None = None):
        # chaquo app.py 侧 str2json(vipFlags) → py 层收到原生 list
        return self._call("playerContent", self.spider.playerContent, flag, ep_id, vip_flags or [])

    def live_content(self, url: str):
        return self._call("liveContent", self.spider.liveContent, url)

    def action(self, action: str):
        return self._call("action", self.spider.action, action)

    def proxy(self, params: dict):
        return self._call("proxy", self.spider.proxy, params)

    def is_video_format(self, url: str):
        return self._call("isVideoFormat", self.spider.isVideoFormat, url)

    def manual_video_check(self):
        return self._call("manualVideoCheck", self.spider.manualVideoCheck)

    def danmaku(self, ep_id: str, emit=None):
        return self._call("danmaku", self.spider.danmaku, ep_id, emit or (lambda _x: None))

    def _remove_meta(self) -> None:
        finder = (self.meta or {}).get("finder")
        if finder is not None:
            try:
                finder.cleanup()
            except Exception:  # noqa: BLE001
                pass
            try:
                sys.meta_path.remove(finder)
            except ValueError:
                pass
        mod_name = (self.meta or {}).get("module")
        if mod_name:
            for name in list(sys.modules):
                if name == mod_name or name.startswith(mod_name + "."):
                    sys.modules.pop(name, None)
        for name in getattr(self, "_extra_modules", []):
            sys.modules.pop(name, None)
        if hasattr(self, "_extra_modules"):
            self._extra_modules.clear()

    def load_module(self, name: str):
        """对齐 FongMi loadModule：在源模块的唯一命名空间里加载模块/包。"""
        mod_name = (self.meta or {}).get("module")
        if not mod_name:
            raise PyLoadError("runtime 尚未加载源模块")
        rel = str(name).replace("\\", "/").strip("/")
        if rel.endswith(".py"):
            rel = rel[:-3]
        rel = rel.replace("/", ".")
        if not rel:
            raise PyLoadError("loadModule 名称不能为空")
        # 对齐 Runtime._import：命名空间内找不到时，按需从源目录下载同名模块。
        src_dir = (self.meta or {}).get("src_dir")
        origin = (self.meta or {}).get("origin", "")
        top = rel.split(".", 1)[0]
        if src_dir and not os.path.isfile(os.path.join(src_dir, top + ".py")) and not os.path.isfile(
            os.path.join(src_dir, top, "__init__.py")
        ):
            _ensure_dependency(top, origin, src_dir, 30.0)
        return importlib.import_module(f"{mod_name}.{rel}")

    def load_reference(self, reference: str):
        """对齐 FongMi load_reference：URL / 相对路径 / 模块名三路加载。"""
        mod_name = (self.meta or {}).get("module")
        if not mod_name:
            raise PyLoadError("runtime 尚未加载源模块")
        ref = str(reference).strip()
        if not ref:
            raise PyLoadError("loadModule 引用不能为空")
        src_dir = (self.meta or {}).get("src_dir")
        if ref.startswith(("http://", "https://")):
            if not src_dir:
                raise PyLoadError("runtime 缺少源目录")
            base = os.path.basename(ref.split("?", 1)[0]) or "reference.py"
            if not base.endswith(".py"):
                base += ".py"
            dest = os.path.join(src_dir, base)
            tmp = dest + f".{os.getpid()}.dl"
            with open(tmp, "wb") as f:
                f.write(_fetch(ref, 30.0))
            os.replace(tmp, dest)
            return self.load_module(base)
        if ref.startswith(".") or ref.endswith(".py") or "/" in ref or "\\" in ref:
            if not src_dir:
                raise PyLoadError("runtime 缺少源目录")
            path = ref if os.path.isabs(ref) else os.path.abspath(os.path.join(src_dir, ref))
            if not os.path.isfile(path):
                raise PyLoadError(f"loadModule 文件不存在: {ref}")
            try:
                rel = os.path.relpath(path, src_dir).replace("\\", "/")
                if not rel.startswith("../"):
                    return self.load_module(rel)
            except ValueError:
                pass
            unique = f"{mod_name}._ref_" + hashlib.md5(path.encode()).hexdigest()[:10]
            spec = importlib.util.spec_from_file_location(unique, path)
            if spec is None or spec.loader is None:
                raise PyLoadError(f"loadModule 无法加载: {ref}")
            module = importlib.util.module_from_spec(spec)
            sys.modules[unique] = module
            self._extra_modules.append(unique)
            spec.loader.exec_module(module)
            return module
        return self.load_module(ref)

    def __del__(self):
        try:
            self._remove_meta()
        except Exception:  # noqa: BLE001
            pass

    def destroy(self) -> None:
        # 已因超时被判 broken 的源不再调 destroy：源码可能仍卡在网络请求里，destroy 也可能
        # 走同一连接；直接放弃实例，交给进程回收。
        destroy = getattr(self.spider, "destroy", None)
        if not self._broken and callable(destroy):
            self._call("destroy", destroy)
        try:
            self._js_eval_runtime.close()
        except Exception:  # noqa: BLE001
            pass
        self._remove_meta()
