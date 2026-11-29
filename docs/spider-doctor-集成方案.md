# spider-doctor × tvbox-source 架构分析与集成方案

> 分析对象：`tvbox-spider-doctor-main/`（spider_doctor 包 + node_runner + tests）
> 目标项目：`tvbox-source`（`script/` 分层架构：crawler → filter → probe → export）
> 分析方式：全量源码阅读 + 在本机 Windows / Python 3.13 / Node 22 上实跑验证（结论见第六章）

---

## 一、结论先行

1. **spider-doctor 的价值不在"检测"，在"执行"**。它是目前这套代码里唯一一个**按 FongMi 真实调用契约把 py/js 源码真正跑起来**的运行时；tvbox-source 现有的 `PyProbe` / `CspProbe` 本质上仍在做"能不能下载到脚本 / 脚本语法对不对 / 接口连通不连通"。
2. **不能原样接入，必须先打 5 个补丁**。最致命的一条：spider-doctor 的 `base.spider` 桩只有空方法，没有 `fetch/post/html/getCache`，而你库里 273 个 py 源几乎全部依赖 `self.fetch()`——实测直接 `AttributeError: 'Spider' object has no attribute 'fetch'`。另外 `node_runner` 在 Windows 上内置 js 库路径解析失败（已实测），js 源会大面积误判。
3. **推荐做法：把 `spider_doctor` + `node_runner` 作为 vendor 引擎收进 `script/vendor/`，新增一个 `ScriptProbe` 探针（复用原 PyProbe 的下载/落盘逻辑，只把判定内核换成 `probe_site`）**，保留现有的 `CspProbe`（连通性）、`CmsProbe`（CMS 接口 + ffmpeg 测速）、`ParseProbe`、`LiveProbe`，形成"粗筛 → 真跑"的两级探测。
4. **顺带能捡两个现成能力**：`fongmi_decode`（2423 加密订阅解密，你现在完全没支持）、`static_check_jar`（dex 类表校验，比 CspProbe 的"jar 地址能通"严格得多）。
5. 另外查出你的 `CmsProbe` 有 3 处真实 bug（Type=4 分支会 100% 抛异常剔除，详见 6.1），建议一并在这次改造里修掉。

---

## 二、spider-doctor 的定位与设计原则

| 维度 | 说明 |
|---|---|
| 定位 | FongMi/TV 的"真测活"工具，不做 HTTP 特征猜测，把源放进与客户端一致的运行时执行 |
| 依据 | `docs/CONTRACT.md` 是从 FongMi/TV 源码（`SiteApi.java`、`Vod.java`、`chaquo/Spider.java`、`quickjs/Spider.java`、`method/Global.java`）静态分析出的调用契约 |
| 判定链 | `home → category → detail → play` + `search`，每级用真实参数与真实返回结构判定 |
| 输出 | `SiteReport`（含 `alive`、`grade` A/B/C/D、每级 `StepResult`），CLI 再渲染成 JSON/HTML |
| 支持形态 | `.py`（chaquopy 同构，★★★）、`.js`（Node + quickjs 同构，★★★）、`csp_Xxx`（jar，静态 ★☆☆） |
| 明确不支持 | `type=0/1/4` 的 CMS 站点（会被标 `kind=json` 后直接返回"不支持的源形态"） |

设计上它刻意**不掺业务**：没有并发调度、没有落盘管理、没有等级业务语义、没有超时兜底（py 调用完全不设超时）。这些恰恰是 tvbox-source 编排层该补的部分——也决定了它适合当"内核"而不是"工具"。

---

## 三、代码架构

### 3.1 模块地图

```
spider_doctor/
├── cli.py                     # argparse：run / check；_collect 收集 目录|文件|config.json
├── report.py                  # to_json / summarize / to_html（深色主题表格报告）
├── core/
│   ├── config_loader.py       # SiteDef/ConfigDoc；2423 解密；宽松 JSON；相对路径解析；目录推断
│   ├── checker.py             # ★ 判定内核（唯一"业务规则"所在）
│   ├── pipeline.py            # ★ 编排：probe_site / _probe_dynamic / _probe_js / probe_many
│   └── jar_static.py          # jar/dex 静态校验
└── runtimes/
    ├── py_runtime.py          # ★ py 加载 + 参数序列化 + 调用
    ├── py_base.py             # base.spider 桩（只有空方法）
    └── js_runtime.py          # Node 子进程批量 RPC 客户端
node_runner/
├── runner.mjs                 # ★ js 沙箱：vm context + globalThis 桥 + 出口判定
└── lib/                       # cat.js / cheerio / crypto-js / gbk / http.js / spider.js / drpy2.js / similarity.js
```

### 3.2 数据流

```
CLI targets ──▶ config_loader（SiteDef 列表）
                    │
                    ▼
              pipeline.probe_site(dit by kind)
     ┌──────────────┼───────────────┐
     ▼              ▼               ▼
 py_runtime     js_runtime       jar_static
 (in-process)   (Node 子进程)     (dex 字符串表)
     └──────────────┼───────────────┘
                    ▼
             checker.check_* 逐级判定
                    ▼
          SiteReport(steps/grade/alive) ──▶ report(json/html)
```

### 3.3 判定内核（`checker.py`）—— 真正有价值的 300 行

- **数据结构**：`StepResult(level, ok, ms, detail, error, sample, skipped)`、`SiteReport(key,name,kind,api,ext,steps,load_error,load_ms)`；`alive` = load 成功 + home + category + detail 全过；`grade`：A（含 play）/ B（主链路通）/ C（只有 home）/ D（死）。
- **解析工具**：`parse_result`（非法 JSON → `{}`，对齐 FongMi `Result.empty()` 静默空）、`get_list`、`get_class`。
- **播放串解析**（这一块 tvbox-source 目前完全没有）：多线路分隔必须是 `$$$`（不是老 TVBox 的 `###`），线路内 `#` 分集，每集 `name$url`，`$` 前为空自动编号。
- **folder 识别**：`vod_tag=="folder"` 或 `type_flag=="1"` 的项是"文件夹"，点击走下一级 category 而不是 detail——`pick_target` 会跳过它，避免把"分类壳"当详情测。
- **play 判定**：`url` 三形态（字符串 / `[n,v,...]` 平铺数组 / `{values:[{n,v}], position}`），并处理 `playUrl` 前缀拼接；`parse==1 || jx==1` → 只能标"待嗅探"，因为真实媒体地址要靠 WebView 抓包，离线不可验证。
- **search 判定**：空列表不算死（可能确实无结果），异常/非法 JSON 算死。

这套规则的价值在于**它把"什么叫可用"量化成了可复现的表格**，你的 `PyProbe` 只是零散地判断"list/class 非空"。

---

## 四、三个实现细节（能不能真跑，全看这里）

### 4.1 py 运行时：chaquopy 契约复刻（`py_runtime.py`）

加载：`api` 是 URL → 下载到 temp（md5 命名）→ `spec_from_file_location` → `exec` → `Spider()` 实例化 → `inst.siteKey = site_key`（对齐 `chaquo/Spider.java` 的 `obj.put("siteKey", key)`）。

序列化差异（最容易做错的地方，也是你现在 PyProbe 出错的地方）：

| 调用 | chaquopy 真实传参 | 你的 PyProbe |
|---|---|---|
| `init` | `ext` 原样字符串 | `init(extend=ext_str)` 关键字（多数源能过，但签名不同的会 TypeError） |
| `categoryContent` | `(tid, pg, True, extend_dict)` | `(tid, "1", False, {})` —— filter 传 False，且 extend 硬编码 `{}` |
| `detailContent` | `[vod_id]` | 一致 ✅ |
| `playerContent` | `(flag, ep_url, vipFlags_list)` | 传 `""` 字符串 |
| `searchContent` 首页 | **双参** `(key, quick)` | 三参 `(key, False, 1)` —— 签名 `searchContent(self, key, quick)` 的源直接 TypeError |

`_call` 还会把返回的非 str（dict/list）`json.dumps` 成文本，模拟 `callAttr().toString()`。

### 4.2 js 运行时：批量协议 + 桥

- `JsRuntime` 不是逐条 RPC：runner 一次性 `readFileSync(0)` 读完所有请求才处理，所以 Python 侧必须**攒批 → 一次写完 → 关 stdin → 收全部响应**。因为每批结束进程就退出，**跨批内存状态（init 里拉的密钥/模块级变量）会丢**，`_probe_js` 只能"每批以 init 开头"重放——一个 js 源要 init 4 次。
- `runner.mjs` 的沙箱桥：`req/_http/http`（返回 Promise）、`joinUrl`、`md5X`、`aesX`、`desX`、`rsaX`（空实现）、`s2t/t2s`（恒等）、`getProxy/js2Proxy`、`local.*`、`pdfh/pdfa/pd`（**正则粗实现，不是真的 cheerio 选择器**）、`$js.toString`（drpy 模板源依赖）。
- 出口判定：`__jsEvalReturn()` → `export default` → `exports.*` 方法 → `globalThis.*` 方法 → `var rule` + `drpy2.js` 引擎，共 5 条兜底。
- ESM→CJS 用正则改写（`esmToCjs`），本身就是"尽力而为"，复杂模块语法会翻车。

### 4.3 jar 静态验证（`jar_static.py`）

下载 jar → zip 里取 `*.dex` → 校验 dex 魔数 → 在 dex 字符串表里 grep `Lcom/github/catvod/spider/<类名>;`。找不到时会把实际存在的 spider 类列出来供诊断。**明确标注"未真实运行"**，不冒充测活。

---

## 五、与 tvbox-source 的能力对照

| 能力 | tvbox-source 现状 | spider-doctor | 结论 |
|---|---|---|---|
| py 源"能跑吗" | `PyProbe`：AST + exec + 5 接口挨个调，失败打标 | 同构运行时 + 严格序列化 + 五级判定 | **SPD 更强**，规则更准 |
| py 源"跑到哪一级" | `pyprobe_level` 0~33 打分 | A/B/C/D + 每级 StepResult | 两者可映射（见 7.5） |
| js 源 | **完全没测**（`CspProbe` 只 ping 脚本 URL） | Node 沙箱执行 | **SPD 是唯一来源**，但可信度中等 |
| jar 源 | ping jar URL 可达性 | dex 类表静态校验 | SPD 更严格，可叠加 |
| CMS 源（type 0/1/4） | `CmsProbe`：list+detail+播放样本+ffmpeg 测速+涉黄打标 | 不支持 | **保留你的** |
| 播放串 `$$$` 解析 | 无（`_parse_play_url_str` 只粗暴 `\${1,3}` 归并） | 完整实现 | **SPD 可复用** |
| 并发 | 线程池 / 进程池 | 无（`probe_many` 串行 generator） | 由你补 |
| 超时兜底 | 进程 `join(timeout)` + terminate | 无（py 调用无超时） | 由你补 |
| 业务语义（latency/speed_val/site_class/alias） | 完整 | 无 | **保留你的** |
| 2423 加密订阅 | 无 | `fongmi_decode` | **直接复用** |
| 报告 | 日志 | JSON + HTML（深色、分级卡片） | 可选复用 |

一句话：**SPD 是你的 `probe` 层缺的那块"执行内核"，不是替代品。**

---

## 六、实测发现的问题

测试环境：Windows / Python 3.13.18 / Node v22.23.2；样本取 `output/spider/py/` 下真实源。

### 6.1 tvbox-source 侧（先修，否则新探针接进来也白搭）

**① `CmsProbe` 的 Type=4 分支必炸**（`script/service/probe/cms_probe.py:73-93`）

```python
session = create_tvbox_http_session()      # ← 未导入 → NameError
resp = session.get(api_url, timeout=self.http_timeout, ...)   # ← self.http_timeout 不存在 → AttributeError
start = time.perf_counter()                # ← 未 import time → NameError
```

三个都是未定义引用，`except Exception` 把它们全吞了并 `return False`——**结果是所有 `type=4` 站点被静默剔除**。修法：改用 `create_http_session()` + `self.timeout` + `import time`。

**② `PyProbe` 的调用签名与 FongMi 契约不符**：`homeContent(False)`（客户端固定传 `True`）、`searchContent(key, False, 1)`（首页应双参）、`playerContent(..., "")`（应传列表）。等于用"错参数"测源，误杀率偏高。

**③ `main_workflow.py:203-204` 白白跑了一轮 CspProbe**：先 `probed_csp: List[CspSite] = probe_ret["csp"]`，下一行立刻 `probed_csp = probe_ret["py_spider"]` 覆盖。CspProbe 的连通性结果（含 ext/jar 剔除、latency 排序）被整体丢弃。而 `PyProbe` 对非 py 站点是原样透传，所以"看起来没丢"，实际是**跑了两遍**且第二遍不产出任何信息。

### 6.2 spider-doctor 侧（接入前必须打补丁）

**④ `base.spider` 桩没有 helper 方法 —— 头号杀手**

`runtimes/py_base.py` 的 `Spider` 只有空契约方法，**没有 `fetch/post/html/regStr/cleanText/removeHtmlTags/getCache/setCache`**；而 `py_runtime._ensure_base_modules()` 会**无条件**执行 `sys.modules["base.spider"] = 桩`，把真实 `script/vendor/base/spider.py` 覆盖掉。

实测（`新影视.py`）：

```
load: ok
init: ok
home ms=0 err=AttributeError: 'Spider' object has no attribute 'fetch'
```

统计：`output/spider/py` 下 **273 个文件**含 `from base.spider import Spider`，`self.fetch(` / `self.post(` 遍地都是（`4kvms.py` 十几处、`55影院.py`、`豆瓣.py`、`粤漫.py`…）。**不修这条，接入后 90% 的 py 源会从"通过"变成"全挂"。**

顺带一条环境问题：`央媒.py` 报 `ModuleNotFoundError: No module named 'requests'` —— 当前 python 解释器里 `requests/lxml/pycryptodome` 都没装，这是环境不是代码，按需装即可。

**⑤ `node_runner` 在 Windows 上找不到内置库**

```js
const LIB_DIR = path.join(path.dirname(new URL(import.meta.url).pathname), 'lib');
```

`URL.pathname` 在 Windows 上是 `/E:/...`，`path.join` 后得到 `\E:\...\node_runner\lib`。实测 `fs.existsSync(LIB_DIR) === false`。后果：`cat.js` / `cheerio` / `crypto-js` / `drpy2.js` / `spider.js` 全部 `loadLib` 失败 → 落到 stub → **drpy 模板源、`require('cat.js')` 类源全部误判为死**。修法一行：

```js
import { fileURLToPath } from 'node:url';
const LIB_DIR = path.join(path.dirname(fileURLToPath(import.meta.url)), 'lib');
```

**⑥ 其余待评估的设计错配（不致命，但会让分级失真）**

| 现象 | 影响 | 建议 |
|---|---|---|
| `check_home` 要求 `class` 非空 | 只有推荐位没有分类的源被判 C（进不了 category） | 可选放宽：class 空但 list 非空时直接把 home 首项当 detail 目标 |
| `play` 允许 `parse/jx=1` 记通过 | A 与 B 区别变小，"能不能播"偏宽松 | 加 strict 开关，生产剔除只看 B 以上 |
| py 调用无超时 | 单源卡住不返回，整批挂住 | 外层进程 `join(timeout)` + terminate（你已有） |
| `probe_many` 串行 | 300 个 py 源 × 每个 5~20s → 半小时起步 | 外层并发编排 |
| `pdfh/pdfa` 是正则粗实现 | drpy 模板源误判 | js 结果只打标不剔除（见 7.6） |

---

## 七、集成方案

### 方案对比

| 方案 | 做法 | 优点 | 代价 |
|---|---|---|---|
| **B（先做）** | 只抽 `core/checker.py` + `runtimes/py_runtime.py`，重写 `PyProbe` 内部 | 改动最小、当轮见效、py 判定立刻变准 | 没有 js 能力 |
| **A（推荐）** | vendor 整个 `spider_doctor` + `node_runner`，新增 `ScriptProbe` | py/js 双运行时、分级、可回滚 | 需打 5 个补丁、依赖 Node |
| C | `subprocess` 调 `spider-doctor` CLI，读 `report.json` | 进程隔离最彻底、对项目零侵入 | 每轮起独立进程、无法实时打标、依赖 `pip install -e .` |

建议 **B → A 两步走**：先用 B 把 py 判定换掉（当天可验证），再扩到 A 补 js。

### 7.1 目录落地

```
tvbox-source/
├── script/
│   ├── vendor/                      # 新增
│   │   ├── spider_doctor/           # 原样拷贝（打完 7.2 的补丁）
│   │   └── node_runner/             # 必须与 spider_doctor 同级！
│   └── service/probe/
│       └── script_probe.py          # 新增探针
```

> `js_runtime.RUNNER` 是用 `__file__` 往上数三层拼出来的（= 包目录的父目录 + `node_runner`），所以 **`node_runner` 必须放在 `spider_doctor` 的同级**，这套相对布局不能改。`script/vendor/` 需要 `__init__.py`。

### 7.2 必须打的 5 个补丁

**P1：让 py 运行时用 `script/vendor/base/spider.py`**（替换 `py_runtime._ensure_base_modules`）

```python
def _ensure_base_modules(project_root: str | None = None) -> None:
    """优先把 script/vendor/base/spider.py（含 fetch/post/html/cache 等真实 helper）注册为
    base.spider；找不到才退回本包的空桩。原实现无条件覆盖，会让 self.fetch() 全部 AttributeError。"""
    stub = importlib.import_module(".py_base", __package__)
    base_pkg = types.ModuleType("base")
    base_pkg.__path__ = []
    sys.modules.setdefault("base", base_pkg)

    real = None
    if project_root:
        cand = os.path.join(project_root, "base", "spider.py")
        if os.path.isfile(cand):
            spec = importlib.util.spec_from_file_location("base.spider", cand)
            real = importlib.util.module_from_spec(spec)
            sys.modules["base.spider"] = real
            try:
                spec.loader.exec_module(real)
            except Exception as e:            # requests/lxml 缺失等
                log.warning("加载项目 base.spider 失败，退回桩: %s", e)
                real = None
        if project_root not in sys.path:
            sys.path.insert(0, project_root)
    sys.modules["base.spider"] = real or stub
```

并把 `PyRuntime.__init__` 增加 `base_root` 参数，默认 `os.path.abspath(os.path.join(os.path.dirname(__file__), "../../"))`（即 `script/vendor`，包含 `base/`），透传给 `load_spider`。

**P2：Windows 库路径**：`runner.mjs` 改 `fileURLToPath`（见 6.2⑤）。

**P3：`RUNNER` 可覆盖**：

```python
RUNNER = os.environ.get("SD_NODE_RUNNER") or os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "node_runner", "runner.mjs")
```

**P4：`init` 容错**（两种签名都试）：

```python
def init(self, extend: str) -> None:
    try:
        self.spider.init(extend)
    except TypeError:
        self.spider.init(extend=extend)
```

**P5：把源所在目录加进 `sys.path`**（很多源同级 `import util` / `getDependence` 依赖同目录文件）：

```python
if os.path.dirname(api) and os.path.dirname(api) not in sys.path:
    sys.path.insert(0, os.path.dirname(api))
```

> 装依赖：`pycryptodome`（2423 解密必需）、`requests`、`lxml`；Node ≥ 18（本机 22 已具备）。

### 7.3 新探针 `ScriptProbe`（完整可落地代码）

设计要点：
1. **只负责判定，不做剔除**——沿用你现在"打标 + 导出层按 `pyprobe_level` 过滤"的既有语义，避免行为突变。
2. **复用 `py_probe.py` 的下载/落盘**（`_download_py_file`、cache → `output/spider/py` 的搬移），只是把 `_spider_run_worker` 的判定换成 `probe_site`。
3. **进程隔离 + 超时**：每个源一个子进程，`join(timeout)` 后 `terminate()`；外层用线程池控制并发数。
4. **保序输出**：按原始下标回填，保证下游 alias/demo/切片顺序稳定。

```python
"""
script/service/probe/script_probe.py
用 spider-doctor 的运行时与判定内核，替代 PyProbe 的"判定"部分；
下载 / 落盘 / 超时 / 并发 / 打标语义仍然留在项目侧。
"""
import json
import os
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict
from multiprocessing import Process, Queue
from typing import Any, Dict, List, Optional, Tuple

from script.model.site_model import CspSite
from script.service.probe.base_probe import BaseProbe
from script.service.probe.py_probe import (
    SPIDER_PY_FINAL_ROOT, SPIDER_PY_CACHE_ROOT,
    _clear_cache_dir, _download_py_file,
)
from script.utils.log_helper import log_info, log_warn
from script.vendor.spider_doctor.core.config_loader import SiteDef, _normalize_ext
from script.vendor.spider_doctor.core.pipeline import probe_site

# grade → pyprobe_level 基础分（与原 PyProbe 计分口径对齐，见 7.5）
GRADE_SCORE = {"A": 23, "B": 13, "C": 2, "D": 0}


def _grade_of(rep: dict) -> str:
    """SiteReport 的 grade 是 property，asdict 后不带；这里按同一规则重算。"""
    if rep.get("load_error"):
        return "D"
    ok = {s.get("level"): s.get("ok") for s in rep.get("steps", [])}
    if ok.get("home") and ok.get("category") and ok.get("detail"):
        return "A" if ok.get("play") else "B"
    return "C" if ok.get("home") else "D"


def _site_worker(site_dict: dict, timeout: float, search_word: str, do_search: bool, q: Queue) -> None:
    """子进程：单源真测活。任何异常都转成结果回传，不终止批处理。"""
    try:
        site = SiteDef(**site_dict)
        rep = probe_site(site, timeout=timeout, search_word=search_word, do_search=do_search)
        q.put(("ok", asdict(rep)))
    except Exception as e:                                   # noqa: BLE001
        q.put(("err", f"{type(e).__name__}: {e}\n{traceback.format_exc()}"))


class ScriptProbe(BaseProbe):
    """py / js 脚本源真测活探针（打标，不剔除）。"""

    def __init__(self, exec_timeout: int = 30, workers: int = 4,
                 do_search: bool = True, search_word: str = "我爱你"):
        self.exec_timeout = exec_timeout
        self.workers = max(1, workers)
        self.do_search = do_search
        self.search_word = search_word

    # ---------- 站点 → SiteDef ----------
    @staticmethod
    def _kind(site: Any) -> Optional[str]:
        api = (getattr(site, "api", "") or "").strip().lower()
        if api.endswith(".py"):
            return "py"
        if api.endswith(".js"):
            return "js"
        return None

    def _to_site_def(self, site: CspSite, api_override: str = "") -> dict:
        api = api_override or (getattr(site, "api", "") or "").strip()
        return {
            "key": site.key,
            "name": site.name or site.key,
            "type": 3,
            "api": api,
            # ext 可能是 dict → 统一成 JSON 字符串（FongMi init 就是收字符串）
            "ext": _normalize_ext(getattr(site, "ext", "")),
            "jar": getattr(site, "jar", "") or "",
        }

    # ---------- 单源执行（进程 + 超时） ----------
    def _run_one(self, site_dict: dict) -> Tuple[Optional[dict], str]:
        q: Queue = Queue(maxsize=1)
        p = Process(target=_site_worker,
                    args=(site_dict, self.exec_timeout, self.search_word, self.do_search, q))
        p.start()
        p.join(self.exec_timeout)
        if p.is_alive():
            p.terminate()
            p.join(5)
            return None, f"timeout>{self.exec_timeout}s"
        try:
            return q.get_nowait()
        except Exception as e:                               # noqa: BLE001
            return None, f"子进程无返回: {e}"

    # ---------- 打标 ----------
    def _mark(self, site: CspSite, rep: dict, extra_msg: str = "") -> None:
        grade = _grade_of(rep)
        steps = rep.get("steps", [])
        search_ok = any(s.get("level") == "search" and s.get("ok") for s in steps)
        level = GRADE_SCORE.get(grade, 0) + (10 if (search_ok and grade == "A") else 0)

        site.additional["sd_grade"] = grade
        site.additional["sd_steps"] = {
            s.get("level"): ("ok" if s.get("ok") else ("skip" if s.get("skipped") else "fail"))
            for s in steps
        }
        site.additional["sd_report"] = rep
        site.additional["pyprobe_level"] = level
        site.additional["py_probe_status"] = "ok" if grade in ("A", "B") else grade
        site.additional["py_probe_msg"] = (
            f"grade={grade} level={level} "
            + " ".join(f"{k}:{v}" for k, v in site.additional["sd_steps"].items())
            + (f" | {extra_msg}" if extra_msg else "")
        )
        total_ms = sum(int(s.get("ms") or 0) for s in steps)
        if total_ms:
            site.additional["latency"] = round(total_ms / 1000.0, 3)

    def run(self, item_list: List[Any]) -> List[Any]:
        _clear_cache_dir(SPIDER_PY_CACHE_ROOT)

        # 1) 分流：非脚本源原样透传，脚本源收集任务（保留原下标保序）
        out: List[Optional[Any]] = [None] * len(item_list)
        tasks: List[Tuple[int, CspSite, dict, str]] = []   # (下标, 站点, SiteDef, 本地路径)
        for idx, item in enumerate(item_list):
            if not isinstance(item, CspSite):
                out[idx] = item
                continue
            kind = self._kind(item)
            if kind is None:
                out[idx] = item
                item.additional.setdefault("py_probe_status", "skip")
                continue

            item.additional["py_probe_status"] = "error"
            item.additional["pyprobe_level"] = 0
            api = (item.api or "").strip()
            local_path = ""

            if kind == "py" and api.lower().startswith(("http://", "https://")):
                local_path, msg, tb = _download_py_file(api, item.key)
                if not local_path:
                    item.additional["py_probe_status"] = "file_download_fail"
                    item.additional["py_probe_msg"] = msg
                    item.additional["py_probe_traceback"] = tb
                    out[idx] = item
                    continue
            elif kind == "py" and not os.path.isfile(api):
                item.additional["py_probe_status"] = "skip"
                item.additional["py_probe_msg"] = f"本地py不存在: {api}"
                out[idx] = item
                continue

            tasks.append((idx, item, self._to_site_def(item, local_path), local_path))

        log_info(f"[ScriptProbe] 待真测活脚本源={len(tasks)}，并发={self.workers}，超时={self.exec_timeout}s")

        # 2) 并发跑（每个任务内部再起子进程，双重隔离：本进程不被源污染，源不被超时卡死）
        def job(t):
            idx, site, sd, local_path = t
            rep, msg = self._run_one(sd)
            return idx, site, rep, msg, local_path

        with ThreadPoolExecutor(max_workers=self.workers) as ex:
            futures = [ex.submit(job, t) for t in tasks]
            for fut in as_completed(futures):
                idx, site, rep, msg, local_path = fut.result()
                if rep is None:
                    site.additional["py_probe_status"] = "timeout" if "timeout" in msg else "error"
                    site.additional["py_probe_msg"] = msg
                    out[idx] = site
                    continue

                self._mark(site, rep, msg)
                grade = site.additional["sd_grade"]

                # 3) 落盘：A/B 且来自网络 → 移到 output/spider/py（沿用原 PyProbe 语义）
                if local_path and grade in ("A", "B") and os.path.isfile(local_path):
                    dst = os.path.join(SPIDER_PY_FINAL_ROOT, os.path.basename(local_path))
                    try:
                        os.makedirs(SPIDER_PY_FINAL_ROOT, exist_ok=True)
                        os.replace(local_path, dst)
                    except Exception as e:                   # noqa: BLE001
                        log_warn(f"[ScriptProbe] 落盘失败 {local_path} -> {dst}: {e}")

                log_info(f"[ScriptProbe] {site.key} {site.additional['py_probe_msg']}")
                out[idx] = site

        result = [x for x in out if x is not None]
        log_info(f"[ScriptProbe] 完成：输入={len(item_list)} 输出={len(result)} "
                 f"A={sum(1 for x in result if getattr(x, 'additional', {}).get('sd_grade') == 'A')} "
                 f"B={sum(1 for x in result if getattr(x, 'additional', {}).get('sd_grade') == 'B')} "
                 f"C={sum(1 for x in result if getattr(x, 'additional', {}).get('sd_grade') == 'C')} "
                 f"D={sum(1 for x in result if getattr(x, 'additional', {}).get('sd_grade') == 'D')}")
        return result
```

### 7.4 编排层与配置改动

`script/workflow/main_workflow.py`：

```python
pm.register("py_spider", ScriptProbe(
    exec_timeout=app_settings.SCRIPT_PROBE_TIMEOUT,   # 新增，默认 30
    workers=app_settings.cms_thread_pool,             # 复用并发配置
    do_search=app_settings.script_probe_search,
))
```

顺手修掉 6.1③：改成

```python
csp_ret = pm.run({"csp": filtered_csp})["csp"]          # 轻量连通性
probe_input = {"py_spider": csp_ret, "cms": filtered_cms, ...}
```

`config.ini` 新增段：

```ini
[spider_probe]
; py/js 源真测活单源超时（秒）
SCRIPT_PROBE_TIMEOUT = 30
; 是否做搜索级验证（关掉可省 1/4 时间）
search = true
; 是否启用 js 运行时（需 Node>=18；关掉则 js 源只打 skip 标，不剔除）
enable_js = true
```

`settings.py` / `config_loader.py` 对应加字段。

### 7.5 分数映射（保持 `export.json` 阈值 30 的既有语义）

| SPD grade | 含义 | 基础分 | +搜索 | 原 PyProbe 等价 |
|---|---|---|---|---|
| A | home+category+detail+play 全通 | 23 | **33** | 全通过（原满分 33） |
| B | 主链路通、play 挂 | 13 | 23 | detail 通过、play 失败 |
| C | 只有 home | 2 | 2 | 只到 category 前 |
| D / load_error | 死 | 0 | 0 | 0 |

于是：
- `export.json` 现有 `"pyprobe_level": 30` 实际含义 = **A 且搜索通过**（33 ≥ 30），语义与现在一致，不用改配置就能平滑迁移。
- 若想放宽到"只要 A"（推荐，搜索本来就不该作为硬门槛），把阈值改成 **23**。
- 若想更严（A + play 真实可播而非"待嗅探"），见 7.6 的 strict 开关。

### 7.6 js 与 jar 的取舍（重要）

- **js 一律"只打标不剔除"**：`pdfh/pdfa` 是正则粗实现、`aesX` 有近似、`rsaX` 为空、`s2t/t2s` 恒等，误判率明显高于 py。在 `filter_by_pyprobe_level` 里加上"js 源不参与阈值剔除"的分支，或给 `export.json` 任务加 `"JsGradeMin": "A"` 之类**只统计不剔除**的开关。
- **jar 用静态校验替代 ping**：在 `CspProbe` 里对 `csp_` 源多跑一次 `static_check_jar(jar_url, class_name)`，把"jar 能下载"升级成"jar 里真有这个类"，同时把 sha256/size 写进 `additional["jar_check"]` 便于排查。它仍是静态验证，不能当测活结论。
- **play 级 strict 模式**：`parse==1 || jx==1` 现在算通过。生产上建议 `additional["sd_play_sniff"]=True` 单独标记，A 级判定要求非嗅探，避免"能出 url 但播不了"混进 A。

### 7.7 顺带复用两块（不改 probe 也能立刻收益）

1. **2423 加密订阅**：`SubSourceCrawler` 目前不认 2423。把 `fongmi_decode` 接在订阅拉取之后（`fetch_text` → `fongmi_decode` → 现有 `clean_json_raw_text`），就能抓到此前一直失败的加密 FongMi 配置。依赖 `pycryptodome`。
2. **播放串解析**：`checker.split_lines / split_episodes` 可以直接给 `CmsProbe._parse_play_url_str` 用，替掉现在"把 `$`/`$$`/`$$$` 全归并成 `$` 再猜"的写法，`$$$` 多线路语义立刻正确。

---

## 八、分阶段实施步骤

**阶段 0（10 分钟，先止血）**
1. 修 `CmsProbe` type=4 三处未定义引用（否则 T4 永远全丢）。
2. `main_workflow` 去掉 `probed_csp` 的二次覆盖与重复探测。

**阶段 1（方案 B，半天）**
3. `pip install pycryptodome requests lxml`（当前解释器三者都没装，已实测）。
4. 拷 `spider_doctor/{core,__init__.py}` 到 `script/vendor/spider_doctor/`。
5. 打 P1/P3/P4/P5 补丁，把 `base_root` 指向项目根。
6. 新增 `ScriptProbe`（`enable_js=False`），注册替换 `PyProbe`，跑一次 `--mode once` 对比：看 `sd_grade` 分布与 `py.json` 条目数是否合理（预期 A+B 比例比旧版高，因为参数终于对了）。

**阶段 2（方案 A，1 天）**
7. 拷 `node_runner/` 到 `script/vendor/`（与 `spider_doctor` 同级），打 P2 补丁。
8. `enable_js=True`，js 源先只打标：跑一轮，人工抽查 5~10 个 `sd_grade=D` 的 js 源，统计是"真死"还是"桥不足"。
9. 视结果决定 js 是否参与剔除；补 `pdfh/pdfa` 或干脆换 cheerio 实现。

**阶段 3（可选）**
10. jar 静态校验接入 `CspProbe`；`CmsProbe` 换用 `split_episodes`。
11. 需要给人看的时候，用 `report.to_html` 出一份测活报告到 `output/report.html`（别进生产链路）。

---

## 九、风险与不建议做的事

| 风险 | 说明 | 缓解 |
|---|---|---|
| py 源在进程内 `exec` | 恶意/半恶意源可读写文件、起线程 | 子进程隔离 + `join(timeout)` + 不继承敏感环境变量 |
| `base.spider` 单例 | `Spider.__new__` 是单例，同进程换源可能复用实例 | 一源一进程，天然规避 |
| Node 依赖 | 无 Node 的机器 js 全 skip | `enable_js` 开关 + 启动自检 `shutil.which("node")` |
| 网络放大 | 每源 5 级 × 平均多次请求，300 源量级不小 | 并发上限 = `cms_thread_pool`，`--no-search` 可砍 1/4 |
| 分级失真 | C 级里混着"只有推荐位"的源 | 阶段 2 放宽 `check_home` 后重跑基线 |

不建议：
1. 不要用 spider-doctor 的 CLI / HTML 报告当生产输出去替换 `output/tvbox/*.json`——它没有 alias/demo/site_class/切片/模板合并这些业务。
2. 不要拿它测 CMS（`type=0/1/4` 会直接返回"不支持的源形态"），你的 `CmsProbe` 才是对的。
3. 不要在没有 P1 补丁的情况下接入——那会把大量能用的 py 源判死。
4. 不要用 jar 静态验证的"通过"当测活结论。
5. 别让 js 结果直接触发剔除，先只打标跑两轮看误判率。

---

## 十、落地记录（2026-11-22 已实施阶段 0 + 阶段 1）

### 改动清单

| 文件 | 动作 | 说明 |
|---|---|---|
| `script/vendor/spider_doctor/` | 新增 | 从 `tvbox-spider-doctor-main/` 拷贝引擎包 |
| `script/vendor/node_runner/` | 新增 | 与 `spider_doctor` 同级；内置 js 库一并拷入 |
| `script/vendor/__init__.py` / `README.md` | 新增 | 包标记 + 上游来源与 P1~P5 补丁说明 |
| `script/vendor/spider_doctor/runtimes/py_runtime.py` | 改 | P1 `use_project_base`、P4 `init` 容错、P5 `sys.path` |
| `script/vendor/spider_doctor/core/pipeline.py` | 改 | `default_base_root()` / `probe_site(base_root=)` / `probe_many` 透传 |
| `script/vendor/spider_doctor/runtimes/js_runtime.py` | 改 | P3 `SD_NODE_RUNNER` 覆盖 |
| `script/vendor/node_runner/runner.mjs` | 改 | P2 `fileURLToPath` |
| `script/service/probe/script_probe.py` | 新增 | ScriptProbe：子进程+超时、并发、打标、落盘、进程不可用退化 |
| `script/service/probe/__init__.py` | 改 | 导出 `ScriptProbe` |
| `script/workflow/main_workflow.py` | 改 | 用 `ScriptProbe` 替换 `PyProbe`；修掉 CspProbe 结果被覆盖 + 重复探测 |
| `script/service/probe/cms_probe.py` | 改 | 修 Type=4 三处未定义引用；T4 站点写回 `latency` |
| `script/config/config_loader.py` / `settings.py` / `config.ini` | 改 | 新增 `[spider_probe]`：超时 / 搜索级 / js 开关 |
| `script/requirements.txt` | 改 | 补 `json5`（原缺失，`subsource_crawler` 依赖）与 `pycryptodome` |

### 实测结果（本机 Windows / Python 3.13 / Node 22）

- 修复前：`新影视.py` → `AttributeError: 'Spider' object has no attribute 'fetch'`
- 修复后同一源：`grade=A level=33 home:ok category:ok detail:ok play:ok search:ok`
- 4 个真实 py 源（咕噜咕噜 / 央媒 / 新影视 / 1234影视）全部 A / 33 / latency 1.0~6.5s，验证了"真运行"链路成立
- js 分支（`export default` 出口的自造源）同样 A / 33，`node_runner` 路径修复后 `LIB_DIR` 存在性校验为 `true`

### 还没做（阶段 2 待办）

1. js 源参与剔除前的误判率评估（需真实 .js 源样本，本项目 `output/spider/` 目前不落 js 文件）
2. `check_home` 放宽（class 空但 list 非空时进 detail，避免推荐位型源被判 C）
3. `CspProbe` 接入 `static_check_jar`；`CmsProbe._parse_play_url_str` 换 `split_episodes`
4. 2423 加密订阅解密接入 `SubSourceCrawler`

### 第二轮改动（同日）

**配置**

- `config.ini` 的 `[spider_probe]` 增加 `enable_py = true`，与 `enable_js` 同语义：
  关闭时对应类型的源只打 `probe_status=skip`，不执行、不参与剔除。

**打标字段改名（站点 `additional` 内）**

| 旧 | 新 |
|---|---|
| `pyprobe_level` | `probe_level` |
| `py_probe_status` | `probe_status` |
| `py_probe_msg` | `probe_msg` |
| `py_probe_traceback` | `probe_traceback` |
| （新增，原 `sd_` 前缀统一） | `probe_grade` / `probe_steps` / `probe_ms` / `probe_report` |

> `export.json` 里的任务字段（导出阈值）也一并改名：`"pyprobe_level": 30` → `"probe_level": 30`，
> `ExportTaskItem.pyprobe_level` → `.probe_level`，`load_export_tasks()` 读 `probe_level`，
> `filter_by_pyprobe_level()` → `filter_by_probe_level()`（内部仍读 `additional["probe_level"]`）。
> 阈值语义不变：30 仍等于"A 且搜索通过"（33 ≥ 30）。

**清理的死代码**

| 文件 | 依据 |
|---|---|
| `script/service/probe/py_probe.py` | 已被 ScriptProbe 取代；其中 4 个文件助手已内联进 `script_probe.py`，`PyProbe`/`PyTestResult` 整体移除 |
| `base/spider_1.py`、`base/localProxy.py`、`base/local_cache_server.py` | 无任何导入引用（`spider_1` 只被 `localProxy` 反向依赖） |
| `script/service/http/http.py` | 与 `static_server.py` 重复，`__init__` 只导出后者 |
| `script/utils/tvbox_py_tester.py` | 无导入引用的独立调试脚本 |
| `script/vendor/spider_doctor/{cli,report}.py` | 只服务命令行与 HTML 报告，本项目不走 CLI |
| 全部 `__pycache__/` | 构建产物 |

> 用 AST 从入口（`script/main.py`、`script/entry/{cli,scheduler}.py`、`script/vendor/base/spider.py`）做可达性分析后确认，
> 上述文件均不可达。

**复验结果**

- `enable_py=True`：`demo_fake.py` → `grade=A level=23 status=ok`
- `enable_py=False`：同一源 → `status=skip msg=py 运行时未启用(spider_probe.enable_py=false)`，仍透传输出
- js 分支：`enable_js=True` → `grade=A level=23`
- 字段断言：输出中只有 `probe_*`，不含任何 `pyprobe_`/`py_probe_`

### 第三轮改动（同日）：jar 两级检测

`CspProbe` 从"只 ping 域名"升级为两级：

**一级（串行，连通性，老逻辑保留）**
- 外部脚本爬虫（api `.py/.js`）：只测脚本 URL，忽略 jar/ext
- 普通 CSP：`jar` HEAD + `ext` 多链接 HEAD，两者都通才保留
- 修正误杀：jar 只写了 `;md5;hash` 或本地路径时不再判死，标 `jar_check.skipped=True` 放行

**二级（并行，结构校验，`enable_jar` 控制）**
- 远程 jar 或本地 jar 文件 → `static_check_jar`：
  zip 找 `.dex` → dex 魔数 → dex 字符串表 grep `Lcom/github/catvod/spider/<api 去掉 csp_ 的类名>;`
- 结果写 `additional["jar_check"] = {ok, class, jar_url, size, sha256, detail, static:True}`
- 失败时列出 jar 内实际 spider 类，便于判断是"类名写错"还是"jar 不是 spider jar"
- **默认只打标不剔除**；`CspProbe(jar_check_strict=True)` 才按结果剔除
- `api` 不是 `csp_Xxx` 形式时标 `skipped`（无法确定类名），不下载

**配置**

- `config.ini [spider_probe]` 新增 `enable_jar = true`，与 `enable_py/enable_js` 同语义
- 关闭时 `jar_check` 标 `skipped`，一级连通性照旧生效

**验证**

| 场景 | 结果 |
|---|---|
| 伪造 jar（zip + dex 内含 FakeSpider） | `ok=True`，size/sha256 正确 |
| 同一 jar 但类名给成 Missing | `ok=False`，detail=`目标类不存在；jar 内含: ['FakeSpider']` |
| jar=`X;md5;abc`（无 URL） | 保留，`jar_check.skipped=True` |
| jar=`http://127.0.0.1:1/x.jar` | 一级不可达，剔除 |
| 本地 jar 文件 + api=`csp_FakeSpider` | 保留且完成二级校验 |
| 无 jar 的普通 t3 站点 | 沿用旧行为剔除（未改动） |

> 边界不变：桌面无 Android 运行时，jar 只能做结构级验证，`jar_check` 里 `static=True` 明确标注，不能再当"能跑"。

### 第四批改动：jar/js 落盘 + ext 全量探测 + 并发配置归一

**目录结构（探针产物）**

```
output/spider/
├── py/    (cache/ → 通过后搬到 py/)
├── js/    (cache/ → 通过后搬到 js/；ext/ 放 ext 里的 .json/.js)
└── jar/   (cache/ → 通过后搬到 jar/；ext/ 放 ext 里的 .json)
```

**新增模块**

| 文件 | 作用 |
|---|---|
| `script/service/probe/asset_store.py` | 下载 / 防重名落盘 / 搬移 / ext 附属文件下载（jar、js 共用） |
| `script/service/probe/jar_probe.py` | `JarProbe`：jar 站点识别 → 下载到 cache → `static_check_jar` → 通过搬到 `jar/` + 下载 ext json 到 `jar/ext`；写 `jar_check` / `jar_ext` / `jar_status` |

`probe_manager` 的编排变成三段链：`csp`（连通性）→ `jar`（结构校验）→ `script_probe`（py/js 真跑），后一段的输入就是前一段的输出。

**CspProbe 的变化**

- 移除 jar 静态检测（逻辑迁到 `JarProbe`），`enable_jar` 参数随之迁移
- **ext 探测对所有分支生效**（原来 .py/.js 分支直接忽略 ext）：逗号/分号拆分、跳过 `127.0.0.1`、任一可达即 ok
- 存活规则统一为「api/jar 可达 且 ext 可达」
- `item.latency = max(api|jar, ext)`，并分别写 `additional["api_latency"] / ["jar_latency"] / ["ext_latency"]`

> 行为变化提醒：以前 .py/.js 站点的 ext 坏了也能过，现在会剔除。若发现误杀（不少源的 ext 是可有可无的配置），说一声我把这条对脚本源放宽成"只记录不剔除"。

**ScriptProbe 的 js 分支**

- `api` 是 http → 下载到 `output/spider/js/cache`（本地路径直接用，不搬）
- 判定 A/B → 搬到 `output/spider/js`，写 `additional["js_path"]`
- 通过后把 ext 里以 `.json` / `.js` 结尾的网络地址下载到 `output/spider/js/ext`，写 `additional["probe_ext"]`

**配置归一**

- `[cms]` 里的 `cms_thread_pool` 删除，改为 `[spider_probe]` 下的 `thread_pool = 4`
- `settings.py`：`cms_thread_pool` → `thread_pool`；`CmsProbe` 构造参数与内部字段同步改名
- 使用者：订阅爬虫 `max_workers`、`CmsProbe`、`ScriptProbe`、`JarProbe` 全部取这一个值

**验证（本地起 HTTP 服务端到端跑）**

| 场景 | 结果 |
|---|---|
| http jar + ext json | `jar_status=ok`、`jar_check.ok=True`、`jar/good.jar` 落盘、`jar/ext/conf.json` 下载 |
| `enable_jar=false` | `jar_status=skip`，不下载 |
| http js + ext(json+js) | `grade=A`、`js/spider.js` 落盘、`js/ext/{c.json,s.js}` 下载 |
| py 站点 ext 不可达 | 剔除（`CSP 探测完成：存活=1 剔除=1`） |
| py 站点 ext 可达 | 保留，`ext_latency=2.037` |
| jar + ext 都可达 | 保留，`latency=0.007` |

**收尾清理（第五批）**

py 爬虫（CatVod 风格）运行时会往 cwd 写缓存 json，而 cwd 就是项目根目录，跑一轮攒一堆（实测：`cache_did.json`、`cache_ldid.json`、`cache_pandalive_agg_v2_user_N.json`）。现在 `ScriptProbe.run()` 返回前统一清理一次：

- 只扫**项目根目录**这一层，不进子目录（`output/`、`config/` 里的 json 一律不动）
- 命中条件：根目录下的 `*.json` 文件（目录跳过）
- 白名单：`package.json` / `export.json` / `config.json` / `settings.json`，防止误删项目自身文件
- 命中数量会打日志（`[ScriptProbe] 已清理根目录缓存 json N 个: ...`），失败只 warn 不影响探针结果
- 实现位置：`script/service/probe/script_probe.py` 的 `clean_root_spider_cache()`，仅在 `run()` 尾部调用

### 第六批改动：js 运行时（runner.mjs）修复 + js 落盘真实生效

起因：`output/spider/js` 里看不到 `drpy2.min.js`、`js/ext` 空着，但有 js 站点判过 —— 说明有一条链在静默失败。

#### A. runner.mjs（drpy 驱动跑不起来 / 跑不出数据的根因）

| # | 问题 | 修复 |
|---|---|---|
| 1 | 驱动用 `esmToCjs` 转换时只认行首 import，drpy2.min.js 是超长单行、十几个 import 挤在一起，全部漏转 → `Cannot use import statement outside a module` | 改成整段多轮边界匹配（最多 4 轮直到稳定），并补上 `import"x"`、`import{x}from"x"`、`export default{...}` 等无空格写法 |
| 2 | 裸扫 `import` 误伤字符串（cheerio.min.js 的 `expected import")` 被吞） | 加引号/转义感知的边界判定 |
| 3 | drpy 从 https 引 模板/cheerio/gbk 等库，require 是同步的、拿不到 | `collectImportSpecs()` + `preloadRemotes()` 递归预取（≤3 层），并落到 `node_runner/libcache/` 磁盘缓存（7 天有效、失败 10 分钟内不再重试、单请求 8s 超时） |
| 4 | sandbox 注入了宿主 realm 的 `String/Object/Array`，与 vm realm 原型分裂，drpy 在 `String.prototype` 装 polyfill 后报 `rstrip is not a function` | 移除全部内置对象注入，交给 vm 自带 realm |
| 5 | wrapper 参数名 `require` 被 drpy 源码自带的 `function require()` 提升覆盖 | 全链路改名 `__require` |
| 6 | `loadLib` 只认 `export{...}` 结尾，`模板.js` 的 `export default{...}` 没转 | 统一走 `esmToCjs`，wrapper 增加 `__require` 参数 |
| 7 | drpy 同步 `request()` 需要**同步**返回 `{content}`，原来 `req` 是 async → 拿到 Promise → content 空 → ext 规则评不出东西 | `req` 改成同步桥；`syncCurl` 原本依赖系统 curl（本机没有）→ 改为 `spawnSync(node, ['-e', SYNC_FETCH_SCRIPT, payload])` 起子进程做真同步 fetch |
| 8 | 远程库死了（如 gao 版驱动 import 的 `模板` 走 403 域名），stub 是 truthy 对象 → 表面"加载成功"、实际没有 `getMubans` | stub 打 `__SD_STUB__` 标记；远程默认导入在拿不到真模块时按变量名回退内置同库（`模板` → `lib/模板.js`） |
| 9 | **规则代码 eval 冲突**：drpy 用直白 `eval` 跑规则，规则里 `var d=[]` 和外层函数已声明的 `let d` 撞名 → `Identifier 'd' has already been declared`（quickjs 宽容、V8 严格），导致 `category` 级直接失败 | `hardenEvalCalls()` 把驱动里 `eval(x)` 改写为 `__sdEval(()=>eval(x))`：var 落到箭头函数自己的变量环境不再撞名，闭包又能读到外层 `cateObj/MY_URL/input` |
| 10 | 缺内置库 | 新增 `node_runner/lib/模板.js`（drpy 模板库，14 KB） |

#### B. js_runtime.py（超时保护）

原来 `_flush_and_read` 用 `for line in proc.stdout` 手写循环读响应 —— 没有任何超时，runner 一旦卡住父进程永久阻塞（表现为整轮探针挂死）。
现改为 `proc.communicate(payload, timeout=self.timeout + 5)`，超时 kill 并返回 `runner 超时` 错误，站点按超时/失败正常打标而不是卡死。

#### C. script_probe.py（js 落盘与判定解耦）

- js 站点：cache 下载成功就落进 `output/spider/js`（不再卡 A/B 级），`js_path` 记录最终路径
- cache 文件名带站点 key（多个 drpy 站点共用同一个 `drpy2.min.js`，共用 cache 路径会互相抢文件）
- 最终文件名用 **URL 原始文件名**（不再是带序号的 cache 名），避免 `drpy2.min_1..5.js` 这类重复堆积
- ext 附属文件：不做后缀过滤，任何 http 链接都下；`probe_ext` 记录明细，`probe_ext_status` = `none/ok/fail`

#### D. asset_store.py（去重与覆盖容错）

- 同名且大小一致 → 直接复用，不再生成 `_1/_2` 副本
- `os.replace` 遇 Windows 文件占用（WinError 5/13）→ 先复制覆盖，再不行就沿用已有文件，只 warn

#### 实测（5 个真实 js 站点，`enable_js=true`）

| 站点 | grade/level | 落盘 |
|---|---|---|
| 金牌影院 | A / 33 | `js/金牌影视.js` |
| apple | A / 33 | `js/apple.js` |
| drpy_js_996影视 | D（对方站 anti-bot 返回 HTML） | `js/drpy2.min.js` + `js/ext/996影视.js` |
| drpy_js_荐片 | C（home 正常，category 拿回 HTML） | `js/drpy2.min.js` + `js/ext/荐片.js` |
| drpy_js_爱迪[V2] | C | `js/drpy2.min.js` + `js/ext/爱迪[V2].js` |

drpy 驱动现在能真正跑起来：`init` 成功、`home` 返回真实分类（`{"class":[{"type_id":"0","type_name":"全部"},...]}`）。剩下的 C/D 是**站点自身**问题（高校验/反爬返回 HTML、或 class 为空），不是引擎误判。

### 保留未删（需你确认）

- `backup/影探4K聚合.py`（528 KB，单文件旧版聚合源，未删除：疑似你手动留的备份）
- `tvbox-spider-doctor-main/`（上游完整仓库副本，未删除：作为 P1~P5 补丁的对照基线，含 `docs/CONTRACT.md` 与 tests）

这两个要删我也可以直接删，说一声即可。


---

# 第七批改动：ffprobe 测速 + 统一计分（U*100+B*10）

> 落地 `视频测速与探测优化方案.md` 与 `探测计分统一方案.md` 两份方案，口径取 **700（detail+play+search 三者全通才算可用）**。

## A. 测速换 ffprobe（ffmpeg_helper → ffprobe_helper）

| 文件 | 改动 |
|---|---|
| `script/service/probe/ffprobe_helper.py` | 新建。`media_open()` 判可播性/ttfb/分辨率；`measure_window()` 读 `%+8` 窗口内的 packet.size 算真实吞吐 KB/s；`ffprobe_measure_speed()` = 两次调用；`judge_speed()` 判档 |
| `script/service/probe/ffmpeg_helper.py` | 删除 |
| `probe/__init__.py`、`main.py`、`scheduler_workflow.py` | 导出/导入改 `ffprobe_helper`（`terminate_all_ffmpeg` 保留兼容别名） |
| `cms_probe.py` | `_ffprobe_task_wrapper`；写 `speed_kbps/speed_bps/speed_ratio/speed_ttfb_ms/speed_stall/speed_unstable`；只测「前 thread_pool×2 个」候选，其余按 latency 兜底 |
| `settings.py` / `config_loader.py` | `FFMPEG_RUN_TIMEOUT` → `FFPROBE_RUN_TIMEOUT`（保留 property 别名）；新增 `speed_min_ratio/speed_min_kbps/ffprobe_window/ffprobe_min_samples/cms_search` |
| `config.ini` | `open_speed_test=true`；新增 `speed_min_kbps=300 / speed_min_ratio=0.8 / ffprobe_window=8 / ffprobe_min_samples=6 / cms_search=true`；`thread_pool` 4→8 |

关键修复：原实现 `select.select([proc.stderr])` 在 Windows 会抛 `OSError(WinError 10038)` → 一律判测速失败；现改为 `communicate(timeout)`，跨平台一致。`sample_count` 参数此前从未被使用（硬编码 `min_sample_count=4`），现作为「有效秒样本下限」真正生效。

本机无 ffprobe 时：明确 warn 一次、整段跳过测速、站点按 latency 排序保留（不再 18 个站点各失败一遍）。

## B. 统一计分（新增 `score.py`）

```
U = detail<<2 | play<<1 | search   → 0..7   （可用层，用户口径）
B = home<<1 | category             → 0..3   （浏览层）
probe_level = U*100 + B*10         → 0..730
```

- 删掉 `GRADE_SCORE = {A:23,B:13,C:2,D:0}` 与 `+10 if grade=="A"`（旧口径下 A 只有 23 分 < 阈值 30，自相矛盾）
- `checker.SiteReport.grade/alive` 改为同一口径推导，等级降级为展示字段
- `script_probe._mark` 写 `probe_kind/probe_steps/probe_bits/probe_usable/probe_degraded`
- **pipeline 不再 early-return**：home/category 挂了继续往下跑，vid 取不到就用 search 兜底；detail 挂了仍然测 search（两者独立）。这是让「首页分类都挂但能搜能播」的站点被识别成 700 的前提
- cms 补 `?wd=` 搜索级（`home=nt, category=list, detail, play=直链, search`）→ 典型 710；T4 直链查连通 → 700/0；jar 静态通过 → 700
- `filter_by_probe_level` 改为按 `probe_kind` 判断（原来只认 `.py` 后缀，js/cms/jar 全部绕过），且 **`probe_level` 缺失一律放行**（原来默认 0 会把「没测到」的站点当 0 分删掉）
- `export.json`：30 → 700（tvbox/clean/py）、630（js/tiny）

## C. 效率与准确度优化

- js cache 跨轮复用（TTL 7 天，不再每轮清空 → `drpy2.min.js` 从「每站各下一次」变成一次）
- jar：cache 名加 URL sha1 前缀（消除同名并发互踩）；`(sha256, 类名)` 结论缓存（同物理 jar 只解一次 dex）；下载重试一次、超时下限 10s
- csp：ext 不可达改为**降级不剔除**（原来直接删站，日志里只命中 1 个但误杀风险高）
- parse：改用统一 session（裸 `requests.Session()` 默认 Accept-Encoding 含 zstd → `Zstandard data is incomplete` 假失败）
- T4：HEAD 优先 + `Range: bytes=0-1`，不再整包 GET
- 全局：`urllib3.disable_warnings(InsecureRequestWarning)`，日志不再逐条刷警告

## D. 自检

`python -m compileall -q script` 通过；6 组本地单测（计分 9 例 / py 降级链路 / js 降级链路 3 例 / cms 含 search 与 T4 / jar skip 与 download_fail / 导出过滤与吞吐数学）全部通过，测试脚本已删除。

# 第八批改动：Docker 适配

## A. 新增文件

| 文件 | 作用 |
|---|---|
| `Dockerfile` | 多阶段构建：`node:22-bookworm-slim` 取 node 二进制 → `python:3.12-slim-bookworm` 装 ffmpeg（含 ffprobe）/tzdata；预建 `output/spider/{py,js,jar}` 目录；build 期 `compileall` 卡语法 |
| `docker-compose.yml` | 单服务编排：bind `./config`、`./output`，默认 `--mode schedule`，端口 8000 预留 HTTP |
| `.dockerignore` | 排掉 `output/`、`__pycache__`、`*.md`、`*.log`、`.git`、`node_modules` |
| `DOCKER.md` | 部署说明：快速上手 / 卷与配置 / 容器内自检 / 容器化要点 / 常见问题 |
| `docker/entrypoint.py` | 容器启动引导：`/app/config` 为空时从镜像内置 `config.default` **补齐缺失文件（不覆盖已有）**；预建 output 各子目录；打印 node/ffprobe/配置自检后 `execv` 交给 `script/main.py`（保持 PID1 语义，SIGINT 能直达主程序） |

## B. 为容器化反而必须修的两处

1. `script/requirements.txt` 首行原来是 `; ScriptProbe / spider-doctor 运行时依赖` —— pip **不认 `;` 注释**，会当成非法 requirement 直接构建失败；改为 `#`，并补 `lxml>=5.0`（`script/vendor/base/spider.py` 的 `from lxml import etree`，缺了 py 源退化成空桩，探测结果全 D）、`beautifulsoup4>=4.12`。
2. 启动路径：入口是 `script/main.py`（不是根目录 `main.py`），内部 `sys.path.insert(0,".")` 要求 CWD=项目根，故镜像 `WORKDIR=/app` + `ENTRYPOINT ["python","script/main.py"]`。

## C. 运行期关键设定

- `STOPSIGNAL SIGINT`：程序只注册了 SIGINT 处理器（收尾时 terminate 所有 ffprobe 子进程），`docker stop` 默认的 SIGTERM 会绕过这层清理；compose 同时给 `stop_grace_period: 30s`。
- `TZ=Asia/Shanghai` + 镜像内 `tzdata`：`[scheduled_task] time_zone` 的 cron 才能按北京时间触发。
- `/app` 必须可写：py 爬虫把 `cache_*.json` 写进 CWD（项目根），不能挂只读根。
- `libstdc++6`：node 官方二进制在 slim 镜像里的运行时依赖，不装会 `node -v` 直接报错。

## D. 未验证项（如实说明）

构建与运行验证在本机做不了（**本机没有 Docker**）。已间接验证：36 个模块全部可导入、`requirements.txt` 可完整依赖解析、`python script/main.py --help` 正常。首次 `docker compose up -d --build` 时请确认 build 日志里 `node --version` 与 `ffprobe -version` 两行通过。

# 第九批改动：下载限流（修 GitHub raw 503 误杀）

## A. 症状

运行日志里成片出现：

```
requests.exceptions.HTTPError: 503 Server Error: Backend.max_conn reached
  for url: https://raw.githubusercontent.com/.../脚本/分享者小苹果.py
[WARN] [PyDownload] ... status_code=503 | ❌下载异常 ...
```

同时夹杂个别真 404（上游仓库里确实没这个文件）。结果是大量**本来可用**的 py 站点被打成 `file_download_fail`，导出时按阈值被清掉。

## B. 根因（三条叠加）

1. **并发太高**：下载发生在 `ScriptProbe` 的 worker 线程里，线程数 = `thread_pool`（8），8 个线程同时对 `raw.githubusercontent.com` 拉文件，撞上 GitHub 的**每 IP 并发连接上限**（`Backend.max_conn reached` 就是它自己的限流文案）。
2. **无重试**：原来 `_download_py_file` 是裸 `requests.get(..., timeout=10)` + `raise_for_status()`，503 一次就判死，且把完整 traceback 全量刷到 WARN 日志。
3. **每轮全量重下**：`run()` 开头 `_clear_cache_dir(SPIDER_PY_CACHE_ROOT)` 把 py cache 清空，等于每轮把几百个脚本重新拉一遍；`_get_safe_cache_save_path` 还会造 `_1/_2` 新文件名，天然不可复用。请求量随轮次线性叠加。

## C. 改法

| 位置 | 改动 |
|---|---|
| 新增 `script/service/probe/download_helper.py` | 统一下载器：按 host 信号量限流（raw=2、codeload=2、github/gitee/gitcode=3、其余 4）；同 URL 串行锁；`429/500/502/503/504` 与网络异常退避重试（1s、3s + 抖动）；**404 记入 `output/spider/download_cache/not_found.json`，7 天内直接跳过**；可选镜像前缀只在失败重试时启用；`stats_line()` 输出本轮请求/重试/失败统计 |
| `asset_store.download_file` | 内部改走 `fetch_bytes`，于是 jar 下载、js 下载、ext 附属文件下载全部自动获得限流+重试+404 记忆 |
| `script_probe._download_py_file` | 改走 `fetch_bytes`；cache 文件名改成 `sha1(url)[:10]_原名.py`（同 URL 稳定，天然跨站跨轮复用）；**24h 内同 URL 直接复用不发请求**；写文件改二进制（保留原编码）；失败只打一行摘要，堆栈挂到 `additional["probe_traceback"]` |
| `script_probe.run` | py cache 从「每轮 `_clear_cache_dir`」改为「TTL 2 天 prune」；js cache 增加「7 天内直接复用」判断（不再先下载再比大小）；404 的站点 `probe_status` 记 `file_not_found`（与 `file_download_fail` 区分）；结束打一行下载统计 |
| `config.ini [spider_probe]` | 新增 `download_host_limit`（0=内置默认，raw 为 2）、`github_proxy`（镜像前缀，如 `https://gh-proxy.com/`，留空关闭） |
| `settings.py` / `config_loader.py` | 新增 `script_probe_github_proxy`、`download_host_limit` 字段并读取 |
| `main_workflow.py` | Probe 阶段开始前 `download_helper.configure(proxy_prefix=..., raw_host_limit=...)`，一处配置全局生效 |

## D. 自检（本机实测）

- 正常下载：`drpy2.min.js` → `200 / 48949 B`
- 404 记忆：首次返回 `404 文件不存在`；第二次返回 `跳过：上轮已确认 404（缓存 7 天）`，**0 次请求**
- 同 host 限流：8 线程打同一 host（限 2），总耗时从并发失败降到稳定 11.6s，无 503
- py cache 复用：第二次 `_download_py_file` 新增请求数 = **0**
- `compileall` 通过，36 个模块全量导入无失败

## E. 剩余风险 / 后续可做

- GitHub raw 的并发上限是**按 IP** 的，同一台机器上如果同时跑多个容器/多个实例，仍可能撞限；此时把 `download_host_limit=1` 或配 `github_proxy`。
- 若某个仓库被整批抓取，最彻底的做法是用 `codeload.github.com` 一次拉 tar.gz 再解包（把几百次单文件请求压成 1 次），目前没有实现。
- `CspProbe` 的可达性探测是 HEAD 域名根（`scheme://host/`），不按文件计，不受该 503 影响；但如果以后改成按文件 HEAD，需一并接入 `download_helper`。

# 第十批改动：[other] 开关 / 分类级涉黄 / 移除旧口径 speed_min

## A. 新增 `[other]` 段

```ini
[other]
alias_add_type_suffix = true      ; 改名时是否追加 [jar]/[py]/[js]/[t4]/[cms] 后缀
av_category_keywords = 伦理,伦理片,三级,三级片,福利,福利片,福利姬,写真,写真热舞,擦边,擦边短剧,情色,涩涩,激情,午夜,私房,大尺度,无码,有码,成人片,韩国伦理,日本伦理,西方伦理
```

- `settings.py` 新增 `alias_add_type_suffix` / `av_category_keywords`，`config_loader` 读取（中文逗号 `，` 也兼容）。
- `_helpers.apply_alias_and_tag(site_list, alias_cfg, add_suffix=True)`：`alias.txt` 读不到 → **一律不改名**（`add_suffix=False` 时直接原样返回）；有 alias 时按开关决定是否加后缀。
- `tvbox_exporter` 从 `setting.alias_add_type_suffix` 取开关，日志区分「跳过别名替换 / 后缀仍需追加 / 不追加」。

## B. 分类级涉黄（AvExporter 扩展）

1. `CmsProbe` 解析 list 接口时提取分类名：JSON 走 `class[].type_name`，XML 走 `class/ty` 文本，存 `additional["cms_categories"]`（去重保序）。
2. `av_detector.match_av_categories(names, keywords)`：分类名小写包含任一关键词即命中，返回命中的分类名（保留站点原始写法）。默认关键词 23 个（伦理/三级/福利/写真/擦边/情色/无码/里番…），`config.ini` 可覆盖。
3. 命中后 `is_av=True` + `additional["av_categories"]` + `av_reason="分类命中: ..."`：因此在 TvBox/MoonTv 导出里会被 `filter_out_av_cms` 剔掉，只出现在 `tvbox_av.json`。
4. `AvExporter` 改为 `_collect_av_cms()`：`is_av=True` **或** 分类命中都导出；并写 `additional["categories"]`（优先命中的涉黄分类，其次站点全部分类）。
5. `CmsSite.to_dict()` 唯一例外：存在 `additional["categories"]` 时额外输出 `"categories": [...]`，普通站点不受影响。

实测：

```
分类匹配: ['伦理片','韩国伦理','写真热舞']
选中: a（分类命中，is_av 由 False 置 True）、b（原 is_av=True）
a categories=['伦理片','韩国伦理','写真热舞']  b categories=['福利片']
普通站点 "categories" in to_dict() -> False
```

## C. 移除旧口径 `speed_min`

`config.ini` 删 `speed_min = 1.0` 及注释；`settings.speed_min` 字段、`config_loader` 读取与传参、`CmsProbe.speed_min` 参数与 `speed_min*300` 折算逻辑、`main_workflow` 传参全部删除。现在吞吐下限只由 `speed_min_kbps` 决定（<=0 时回落 300 KB/s）。

## D. 自检

`compileall` 通过、36 模块全量导入 0 失败；上面 A/B 的 6 组用例全部符合预期。

# 第十一批改动：script_probe 下载阶段进度日志 + 线程安全日志行

## A. 问题

`ScriptProbe.run()` 的「准备阶段」（识别 py/js → 下载脚本）原来是**主线程串行**执行的，
一条脚本要经历「限流排队 → 最多 2 次退避重试（1s/3s） → 15s 超时」，单个失败最长近 20s，
期间**没有任何输出**。日志停在 `ProbeManager 执行探针 [script_probe]` 之后就静默几分钟，
看日志的人以为卡死了。

## B. 改法

1. **下载并发化**：准备阶段改成 `ThreadPoolExecutor(max_workers=max(2, min(4, workers)))`，
   真正的 host 限流仍由 `download_helper`（raw=2）兜底，所以既提速又不会重新打爆 503。
2. **逐条进度日志**：
   - 开始：`[ScriptProbe] 开始准备脚本源：共 N 个站点，下载并发=4（host 限流 raw=2），逐条打印进度`
   - 下载前：`[ScriptProbe] ⬇下载中 key=xxx kind=py url=...`（URL 截断 70 字符）
   - 完成：`[ScriptProbe] [12/N] ✅ key py 已下载 12.3KB (0.8s)` / `♻ … 复用缓存` / `❌ … 下载失败(20.1s) 原因`
   - 心跳：每 25 个站点一行 `准备进度 12/25…：下载=x 复用=y 失败=z 本地/透传/跳过=w`
   - 收尾：`准备完成：下载=… 复用=… 失败=… 跳过=…`，随后才是原来的「待真测活=…」行
3. **`log_helper` 线程安全**：原来 `log_info` = `print("[INFO]", msg)` 会分两次写 stdout，
   多线程下出现 `[INFO][INFO] [ScriptProbe] [1/9]...` 这种行内穿插。改为
   `threading.Lock` + 拼成一整行后**单次 write**，所有 `safe_print / log_info / log_warn / log_error` 共用同一把锁。
4. `_download_py_file` 内部的日志去掉（避免与调用方重复），失败原因只保留摘要（去掉完整 URL 与堆栈）。

## C. 自检

9 个假站点（6 个 404 py、1 个本地缺失、1 个 jar 站、1 个非法对象）实测输出：

```
[INFO] [ScriptProbe] 开始准备脚本源：共 9 个站点，下载并发=4（host 限流 raw=2），逐条打印进度
[INFO] [ScriptProbe] ⬇下载中 key=py_gone_0 kind=py url=https://raw.githubusercontent.com/...mai...
[INFO] [ScriptProbe] [1/9] ❌ py_gone_0 py 下载失败(0.0s) ❌下载失败 status=404 跳过：上轮已确认 404（缓存 7 天）
[INFO] [ScriptProbe] [5/9] · py_local_missing 本地py不存在，跳过
[INFO] [ScriptProbe] 准备进度 9/9：下载=0 复用=0 失败=6 本地/透传/跳过=3
[INFO] [ScriptProbe] 准备完成：下载=0 复用=0 失败=6 跳过=3
```

行间不再穿插；`file_not_found` / `skip` 状态与改动前一致。
