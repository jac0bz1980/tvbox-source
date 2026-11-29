"""py 源运行时 —— chaquopy 同构模拟。

加载流程对齐 chaquo/src/main/python/app.py:spider()：
  1. api 是 http(s):// → 下载到临时文件；否则视为内联代码/本地路径落盘
  2. SourceFileLoader(name, path).load_module().Spider() 实例化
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

import hashlib
import importlib.util
import json
import logging
import os
import sys
import tempfile
import threading
import time
import types
import urllib.request

from .py_base import Spider as BaseSpider  # noqa: F401  (供 sys.modules 导出)

log = logging.getLogger("spider-doctor.pyrt")


class PyLoadError(Exception):
    """源加载失败（下载/语法/实例化）。"""


class PyRuntimeError(Exception):
    """源码调用超时/运行已失效。"""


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
    req = urllib.request.Request(url, headers={"User-Agent": "okhttp/4.10.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 (测活工具按需访问)
        return resp.read()


def load_spider(api: str, site_key: str, ext: str, cache_dir: str | None = None, timeout: float = 30.0):
    """加载 py 源，返回 (spider实例, 模块信息dict)。对齐 app.py:spider()。"""
    cache_dir = cache_dir or os.path.join(tempfile.gettempdir(), "spider-doctor-py")
    os.makedirs(cache_dir, exist_ok=True)

    if api.startswith("http"):
        name = os.path.basename(api.split("?")[0]) or "remote.py"
        if not name.endswith(".py"):
            name += ".py"
        path = os.path.join(cache_dir, f"{hashlib.md5(api.encode()).hexdigest()}_{name}")
        if not os.path.exists(path):
            path += ".dl"
            with open(path, "wb") as f:
                f.write(_fetch(api, timeout))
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

    mod_name = "sd_" + hashlib.md5((origin + site_key).encode()).hexdigest()[:12]
    # VENDOR 补丁 P5：源同级依赖（import util / getDependence 下载的 .py）需要在 sys.path 上
    src_dir = os.path.dirname(os.path.abspath(path))
    if src_dir and src_dir not in sys.path:
        sys.path.insert(0, src_dir)
    spec = importlib.util.spec_from_file_location(mod_name, path)
    if spec is None or spec.loader is None:
        raise PyLoadError(f"无法构建模块: {path}")
    module = importlib.util.module_from_spec(spec)

    # 依赖下载：先读源码里声明的 getDependence（加载后再调实例的，这里是预下载兜底）
    sys.modules[mod_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception as e:
        raise PyLoadError(f"模块执行失败: {type(e).__name__}: {e}") from e

    klass = getattr(module, "Spider", None)
    if klass is None:
        raise PyLoadError("模块中没有 Spider 类")

    try:
        inst = klass()
    except Exception as e:
        raise PyLoadError(f"Spider() 实例化失败: {type(e).__name__}: {e}") from e

    inst.siteKey = site_key  # 对齐 chaquo/Spider.java obj.put("siteKey", siteKey)

    meta = {
        "name": getattr(inst, "getName", lambda: None)() or os.path.basename(path),
        "origin": origin,
        "path": path,
        "module": mod_name,
    }

    # 依赖下载（getDependence）
    deps = []
    try:
        deps = list(inst.getDependence() or [])
    except Exception:
        pass
    if deps and origin.startswith("http"):
        base_url = origin.rsplit("/", 1)[0]
        dep_dir = os.path.dirname(path)
        for dep in deps:
            dep_file = os.path.join(dep_dir, dep if dep.endswith(".py") else dep + ".py")
            if not os.path.exists(dep_file):
                try:
                    with open(dep_file, "wb") as f:
                        f.write(_fetch(f"{base_url}/{dep}", timeout))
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
        self._inited = False

    def init(self, extend: str) -> None:
        # 序列化差异 #1：extend 传 JSON 字符串（app.py:init → ru.init(extend) 原样字符串）
        # VENDOR 补丁 P4：签名兼容（init(extend) / init(extend=...)
        def _do_init(val: str):
            try:
                return self.spider.init(val if val is not None else "")
            except TypeError:
                return self.spider.init(extend=val if val is not None else "")

        _, _, err = self._call("init", _do_init, extend)
        if err:
            raise PyRuntimeError(f"init 失败: {err}")
        self._inited = True

    def _call(self, label: str, fn, *args):
        t0 = time.monotonic()
        if self._broken:
            return None, 0, "RuntimeTimeout: 运行已因上一调用超时被标记为 broken"

        box: dict = {}

        def _invoke():
            try:
                raw = fn(*args)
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
        if pg and pg != "1":
            return self._call("searchContent", self.spider.searchContent, key, quick, pg)
        return self._call("searchContent", self.spider.searchContent, key, quick)

    def player_content(self, flag: str, ep_id: str, vip_flags: list | None = None):
        # chaquo app.py 侧 str2json(vipFlags) → py 层收到原生 list
        return self._call("playerContent", self.spider.playerContent, flag, ep_id, vip_flags or [])

    def destroy(self) -> None:
        # 已因超时被判 broken 的源不再调 destroy：源码可能仍卡在网络请求里，destroy 也可能
        # 走同一连接；直接放弃实例，交给进程回收。
        if self._broken:
            return
        self._call("destroy", self.spider.destroy)
