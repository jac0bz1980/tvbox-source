# FongMi TV 运行时 vs 本项目：边界契合度与改进分析

> 对比对象：FongMi/TV `fongmi` 分支的 QuickJS（JS）与 Chaquopy（Python）爬虫运行时，对本项目 `tvbox-source` 的 `script/vendor/node_runner/runner.mjs`、`script/vendor/spider_doctor/runtimes/py_base.py`、`py_runtime.py`、`script/vendor/base/spider.py`。
>
> 本文只讨论“源脚本能感知到的运行时契约”，不讨论 Android UI、播放器、代理服务端等外围能力。判断依据来自实际读取的 FongMi 源码和本项目当前实现，未做真实 155 条源全量回归，因此分数为边界粗估，不是精确覆盖率。

## 0. 结论先行

**第一，双方已经不是“API 名字像不像”的问题，而是三层边界成熟度不同。**

- API 门面层：本项目基本已对齐。`lib/catvod.js`、`lib/net.js`、`base/spider.py` 与 FongMi 的对外方法、参数顺序、默认返回值高度接近，普通源“能跑”主要靠这一层。
- 语义层：仍有明显偏差，集中在缓存 TTL/stale、Cookie/session 生命周期、二进制返回类型、`redirect` 合法值、错误对象形态、超时语义。这些偏差不会让所有源立刻报错，但会让一部分源**结果不同、慢一拍、或跨轮状态串味**。
- 引擎层：差距最大。FongMi JS 是 QuickJS + 真 ESM 模块加载 + 官方 `spider.js` 包装 + 同一上下文 `eval`；本项目是 Node `vm` + ESM→CJS 正则转换 + 独立 `eval` 上下文。FongMi Python 是 Chaquopy 进程内 CPython + generation 命名空间 + 模块级 `__import__` 改写 + 按需下载依赖；本项目已有类似骨架，但“按需”和“远程 `loadModule`”还没补齐。

**第二，如果目标只是 ScriptProbe 的测活链路，当前契合度已经不低；如果目标是完整替代 FongMi 运行时，差距仍然很大。**

ScriptProbe 实际只调用 `homeContent`、`homeVideoContent`、`categoryContent`、`detailContent`、`searchContent`、`playerContent`，不调用 `proxy`、`liveContent`、`danmaku`、`stream/ws`。因此：

| 场景 | JS 侧粗估 | Python 侧粗估 | 主要短板 |
|---|---:|---:|---|
| 探针链路（首页/分类/详情/搜索/播放） | 78% | 85% | JS 模块加载与真 ESM；Python 依赖按需加载与缓存语义 |
| 完整运行时（含代理/直播/流/弹幕） | 50% | 62% | proxy、stream、ws、socket、danmaku、dialog、wasm、RSA 基本是桩 |

**第三，最该优先修的不是“再加流媒体能力”，而是几个会直接造成测活误判的语义 Bug。**

按影响排序：Python `cached(ttl=0)` 永远命中旧值、Python `stale` 默认与 FongMi 相反、JS session cache 被持久化、JS 未知 session 回退到根 Cookie、`redirect=2` 被错误跟随、JS `local` 把空字符串当成不存在。这些都属于“小改动、高收益”，应排在真 ESM 改造之前。

## 1. 两套引擎的真实骨架

### 1.1 FongMi JS：QuickJS + 模块加载器 + 官方包装

FongMi 的 `quickjs/.../crawler/Spider.java` 不是简单 `eval` 一段源码，而是：

1. `initializeJS()` 创建 QuickJS 上下文，设置 `Module` 作为 `setModuleLoader`。
2. `createObj()` 先 `module.load(api)` 加载源模块，再 `evaluateModule(RuntimeModule.QUICKJS.readAsset("js/lib/spider.js"), api + "#spider")`。
3. `spider.js` 做的是硬契约：`import * as entry from %s`，要求 `entry.default` 是函数且 `prototype instanceof Spider`；然后用 `Object.create(api)` 包一层，对 `homeContent` 等返回对象/数组的方法统一 `stringify`，对 `liveContent` 允许字符串，对 `init`、`proxy`、`manualVideoCheck`、`isVideoFormat` 保持原值；`danmaku` 另外包 `startDanmaku/stopDanmaku`。
4. `Global` 把 `host` 的 `req`、`session`、`getCookie/setCookie`、`cached`、`local`、`eval`、`htmlQuery`、`aesX/desX/rsaX`、`stream/ws/connect` 等挂到 JS。
5. `Network` 用递增 session id 管理子 `Net`；子 `Net` 用独立 `SessionCookies`，且 `parent != null` 时自动带 Cookie；根 `Net` 的 Cookie 由宿主注入。
6. `Net` 是共享网络语义层：`NetOptions`、`NetCache/NetStore`、`Result.parts`、`Download`、`StreamResult`、`NetSocket` 都在这一层统一。

关键点：**FongMi 的“兼容性”不是靠 `catvod.js` 一个文件，而是靠“模块加载 + 官方包装 + 同一 QuickJS 上下文 + 统一 Net”四件套。** 本项目复制了 `catvod.js`/`net.js` 的门面，但没有完整复制后三件。

### 1.2 FongMi Python：Chaquopy + generation 命名空间

FongMi 的 `chaquo/src/main/python/app.py`、`runtime/loader.py`、`runtime/net.py` 结构是：

1. `spider(cache, api, site_key, net)` 创建 `Runtime(...).create()`。
2. `read_source(api, net, inline)` 用 `NetAdapter.req(api, {"timeout":10000,"callTimeout":10000,"buffer":3})` 读远程源；404 抛 `SourceNotFoundError`，非 2xx 抛 `RuntimeError("HTTP ...")`。
3. `Runtime` 身份是 `sha256(json.dumps([site_key, source]))`，每次创建追加 `uuid4` generation；目录 `cache/identity/generation`，命名空间 `_tv_py_<generation>`。
4. 自定义 `MetaPathFinder` 只处理该命名空间；`_package` 建 namespace 包；`_download` 按 `_resolve` 取源，写进 generation 目录。
5. `_configure_module` 给每个模块注入自定义 `__builtins__.__import__`；`_import` 对本地已知模块映射到 namespace 模块，相对导入校验 `__package__` 前缀，未知模块先走标准 `__import__`，失败后再尝试下载同名 `.py`。
6. `prepare(spider)` 读取 `getDependence()` 预下载声明依赖；`spider(name)` 从 `base.spider import Spider` 加载 entry，校验必须是 `Spider` 子类，设置 `cls.runtime/siteKey`，再 `bind(cls())`；`bind_helpers` 把 net/local/js/dialog 共享给同 runtime 下其它 spider。
7. `load_reference(reference)` -> `_name` -> `load_module`；`load_module` 支持 `.__init__` 包初始化和延迟加载。
8. `close()` 移除 meta_path、清 namespace 模块、清状态并删除 generation 目录。

关键点：**FongMi Python 的隔离粒度是“每次加载一个 generation 目录 + 唯一命名空间 + 模块级 import 改写”，不是简单 `sys.path`；依赖既可以预取，也可以在 import 失败时按需下载。**

### 1.3 本项目当前骨架

- JS：`runner.mjs` 用 Node `vm` 创建上下文，把源 ESM 通过 `esmToCjs()` 正则转成 CJS，再用 `require`/`exports` 包装执行；`loadSpider` 按 `__jsEvalReturn`、`__JS_SPIDER__`、`export default`、`exports` 方法、global 方法、drpy rule 多路兜底。
- JS 网络：`makeBridges()` 提供根 Cookie jar、`sessions` Map、`PersistentLocal`、`PersistentCache`；`createHost()` 提供 `req/session/cached/local/eval` 等；`makeNetGlobal()` 暴露 `net`。
- JS eval：`handle("eval")` 调 `createEvalContext()`，每次新建 `makeBridges()` + `createHost()` + `vm` 上下文；和主 Spider 的 bridges/host 不是同一套。
- Python：`py_runtime.py` 用 `_SourceLocalFinder` 把源目录模块映射到 `sd_<hash>_<uuid>` 命名空间，`load_spider()` 建模块、注入自定义 `__import__`、执行、实例化、注入 `net/local/js/dialog`；`PyRuntime._call()` 用守护线程做硬超时。
- Python 网络：`PyNet` 实现 `req/json/batch/map/cached/peek/clearCache/download/session/closeSession`，`PyLocal` 按 siteKey 持久化 JSON；`PyJs` 绑定 `JsRuntime` 的 Node eval worker。
- Python 基础类：`py_base.Spider` 已接近 FongMi `base/spider.py`，但 `loadModule` 主要是 `importlib.import_module`，`proxyUrl` 固定 `127.0.0.1:9978`，`danmakuUrl` 是 `spider://` 伪 URL。

## 2. 边界契合度矩阵

| 维度 | FongMi 契约 | 本项目现状 | JS 契合度 | Py 契合度 | 主要缺口 |
|---|---|---|---:|---:|---|
| API 门面 | `catvod`/`net`/`local`/`js`/`Spider` 方法齐全 | `lib/catvod.js`、`lib/net.js`、`base/spider.py` 基本同构 | 90% | 90% | 少数方法桩化、参数校验弱 |
| 入口与包装 | 必须 `default class extends Spider`，官方 `spider.js` 包装 | 多路兜底，直接调用 `SPIDER`，未加载官方包装 | 60% | 88% | JS 返回/销毁/弹幕契约不严格 |
| 模块/import | 真 ESM + 远程/`assets://` 模块加载；Python 命名空间 + 按需下载 | JS 正则转 CJS；Python 预取声明依赖，未按需下载 | 45% | 75% | `export *`、`import.meta`、动态 import、远程 `loadModule` |
| 网络 options | `timeout/callTimeout/buffer/redirect/postType/body/data/params/cookie` | 大部分已实现，部分语义偏差 | 70% | 80% | `redirect`、`form-data`、raw body、HEADER |
| 响应类型 | `buffer=0` 文本、1 ByteArray、2 base64、3 Binary | 1/3 返回普通数组；2 文本 | 60% | 85% | JS 二进制身份；错误对象形态 |
| Cookie/session | 根 Cookie 宿主管理；session 独立 Cookie，缓存仅内存 | 根 Cookie 进程内；session Cookie 独立；JS session cache 落盘 | 60% | 80% | 根 Cookie 持久化、JS session 缓存生命周期 |
| 缓存/local | `ttl=0` 绕过；`stale` 默认 true；`persist` 才落盘 | `ttl=0`/`stale` 语义偏差；JS local 空串误判 | 70% | 65% | Py `ttl=0` 永远命中、stale 默认相反 |
| JS eval | 同一 QuickJS 上下文，返回 `QuickJS.Json` | 独立 vm 上下文、独立 bridges | 35% | 75% | 看不到主运行时的 Cookie/session/全局 |
| 超时/错误/销毁 | 普通调用 `callTimeout`；destroy 5s；错误归一化 | 线程硬超时；destroy 无专用 5s；错误字符串较原始 | 55% | 75% | 超时语义、错误前缀、资源关闭 |
| 代理/流/直播 | `proxy`、`stream/openStream`、`ws/connect`、danmaku 完整 | 多数是桩；无真实 `9978` 服务 | 15% | 15% | 全链路缺失 |

> 说明：分数是“源脚本可感知契约”的粗估。API 门面分数高，不代表完整运行时分数高；探针链路只覆盖其中一部分。

## 3. 已确认的语义偏差（按影响排序）

### 3.1 Python `cached(ttl=0)` 永远命中旧值（高影响）

FongMi `NetCache.cached()` 的第一行逻辑是：

```java
Entry entry = options.ttl == 0 ? null : entries.get(key);
```

也就是说 **`ttl=0` 表示本次不使用缓存，必须重新执行 loader**。本项目 `py_base.PyNet.cached()` 当前是：

```python
if hit and (ttl <= 0 or time.time() - hit[0] <= ttl):
    return hit[1]
```

`ttl=0` 反而变成“任何已有值都命中”。这会让源在需要强制刷新时继续返回旧数据，测活可能把“旧数据仍可用”误判成“当前可用”，也可能让详情/播放地址长期不更新。

同一处还有两个偏差：

- FongMi `CacheOptions.from()` 的 `stale` 默认是 `true`；本项目 `options.get("stale")` 默认是 `false`。
- FongMi `persist` 只有在 `ttl > 0` 时才真正写持久缓存；本项目 `ttl=0, persist=true` 仍会写。

**建议先修这三个点，不需要改架构。**

### 3.2 JS session cache 被持久化，FongMi 是内存缓存（中高影响）

FongMi `Net.session()` 创建子 `Net` 时使用 `new NetCache()`，没有 `NetStore`：

```java
private Net(OkHttpClient client, Cookies cookies, Net parent, NetStore store, NetTrace trace) {
    ...
    this.cache = store == null ? new NetCache() : new NetCache(store);
}
```

所以 **session 的 cache 只在这次 session 生命周期内存在**。本项目 `runner.mjs` 的 `cacheFor()` 对 session 也创建 `PersistentCache(path.join(siteDir, `session_${id}.json`))`，会把 session 缓存写到磁盘，跨轮/跨进程复用。后果是：

- session 已关闭后，下一次进程仍可能读到旧 session cache；
- 不同轮次的 session id 递增，产生大量 `session_*.json`；
- 与 FongMi 的“session 关闭即清”语义不一致。

建议：根 cache 保留持久化；session cache 改成纯内存 `Map`，`closeSession` 时删除并清空。

### 3.3 JS 未知/已关闭 session 会回退到根 Cookie（中高影响）

FongMi `Network.client(json)` 会校验 `netId`，非法 id 抛错；本项目 `cookieJar(netId)` 是：

```js
return sessions.get(Number(netId))?.cookies || rootCookies;
```

当 `netId` 不存在或 session 已关闭时，请求会**静默使用根 Cookie**，而不是报“session closed”。这会让源在 session 失效后继续带着根 Cookie 请求，产生难排查的串号/登录态错误。

建议：`cookieJar` 对显式 `netId` 找不到时抛 `Network session is closed`，只有 `null`/空才走根 jar。

### 3.4 `redirect` 合法值判断偏差（中影响）

FongMi `NetOptions.isRedirect()` 的实现是“只有 `getRedirect() == 1` 才跟随”，`0/2/其它` 都不跟随。本项目 JS：

```js
redirect: options.redirect === false || options.redirect === 0 || options.redirect === '0' ? 'manual' : 'follow'
```

`redirect=2` 会被当成跟随。Python `PyNet.req()` 同样是 `redirect not in (False, 0, "0")` 即跟随。

建议：统一改成 `Number(options.redirect ?? 1) === 1` 才 follow；`0/2/其它` 一律 manual。这是低风险改动。

### 3.5 JS `local` 空字符串被当成“不存在”（中影响）

FongMi `Local.get()` 以 `SharedPreferences.getString()` 返回 `null` 判断不存在；空字符串 `""` 是合法值。FongMi JS `local.get(key, fallback)` 通过 `result.found` 判断，`found=true, value=""` 会返回空串。

本项目 `host.local("get")` 是：

```js
const found = local.get('host', key);
return JSON.stringify(found === '' ? { found: false } : { found: true, value: parse(found, found) });
```

`PersistentLocal.get()` 对缺失返回 `''`，无法区分“缺失”和“存了空串”。源如果存 `""` 再读，会拿到 `fallback` 而不是 `""`。

建议：`PersistentLocal` 用 `has()`/`null` 区分缺失；`local.set` 统一 JSON 序列化，`get` 解析；旧数据做一次兼容迁移。

### 3.6 `buffer=1/3` 的二进制身份不同（中影响）

FongMi `Net.Result.parts()` 对 `buffer=1,3` 返回 `byte[]`，`Connect.content()` 再按 `buffer` 包成：

- `buffer=1` -> `QuickJS.ByteArray`
- `buffer=3` -> `QuickJS.Binary`

本项目 `responseContent()` 直接 `Array.from(buf)` 返回普通数组。普通数组能 `Buffer.from(array)`，但不具备 `ArrayBuffer.isView`、`byteLength`、`slice` 等二进制身份。部分源会写：

```js
const bytes = result.content;
const text = new TextDecoder('gbk').decode(new Uint8Array(bytes));
```

普通数组传给 `Uint8Array` 通常可以，但如果源判断 `content instanceof ArrayBuffer` 或 `ArrayBuffer.isView(content)`，行为就不同。

建议：JS 桥在 `buffer=1/3` 时返回 `Uint8Array`/`ArrayBuffer` 视图，而不是 `Array.from`；如果跨 vm realm 的 `instanceof` 有问题，用宿主侧构造后注入，或在文档中明确“本项目二进制是 Uint8Array”。Python 侧 `buffer=1 -> list`、`3 -> bytes` 已接近 FongMi，可保留。

### 3.7 `timeout` 语义：总超时 vs 连接/读超时（中影响）

FongMi `Net` 把 `timeout` 用于 OkHttp 的 `connectTimeout/readTimeout/writeTimeout`，`callTimeout` 才是整次调用 deadline。因此一个 10 秒 `timeout` 的请求，只要持续有数据，可以超过 10 秒。

本项目 `fetchPromise()` 用 `AbortController` + `setTimeout(timeout)` 把 `timeout` 当**整次请求总时限**。大文件、慢站点、分页较多的页面可能在 10 秒被 abort，而 FongMi 不会。`callTimeout=0` 时也没有“总 deadline 关闭”的等价能力。

建议：短期把 `timeout` 作为总时限但至少把默认值提高到与 FongMi 接近的 15–30 秒；中期用 `undici` 的 `headersTimeout/bodyTimeout/connectTimeout` 或 Node `http` 实现连接/读超时，`callTimeout` 单独做总 deadline。

### 3.8 `postType`/raw body/HEADER 不完整（中影响）

FongMi `NetRequest` 支持：

- `postType` 只允许 `json`、`form`、`form-data`；
- `data` 与 `body` 互斥；
- `body` 为字符串或字节数组时，必须自带 `Content-Type`；
- `method=HEADER` 会映射为 `HEAD`；
- `GET/HEAD` 不接受 body。

本项目 `buildBody()` 目前：

- `body` 是数组时直接 `JSON.stringify`，不会转字节；
- `postType=form-data` 走默认 JSON；
- `method=HEADER` 没有映射为 `HEAD`；
- `data`/`body` 互斥没有校验。

建议：按 FongMi `NetRequest` 的规则补齐，尤其是 `form-data` 和 byte body。对源上传封面、提交表单、调用某些 JSON API 很关键。

### 3.9 Python 依赖“按需下载”缺失（中高影响）

FongMi `Runtime._import` 在标准 `__import__` 抛 `ModuleNotFoundError` 后，会尝试 `_download(name)` 下载同名 `.py`，再映射到 namespace 模块。本项目 `_make_import_wrapper()` 只检查 `src_dir/top.py` 或 `src_dir/top/__init__.py` 是否存在；不存在就直接走标准 import，标准 import 失败就抛错。

这意味着：

- 源只在 `getDependence()` 里声明了一部分依赖，运行时才 `import util` 的，本项目会失败；
- 远程源依赖未在 `getDependence()` 声明，FongMi 能救，本项目不能；
- 源用 `import pkg.sub` 而 `pkg` 是远程包时，本项目也可能失败。

建议：给 `_make_import_wrapper` 增加 `ensure(name)` 回调，首次 `ModuleNotFoundError` 时按源 base URL 下载 `name.replace('.', '/') + '.py'`，写进当前源目录，再重试。注意保持“远程同名 util.py 按源目录隔离”，不要回退到全局 `sys.path`。

### 3.10 Python `loadModule` 只支持 namespace，FongMi 支持 reference（中高影响）

FongMi `Spider.loadModule(name)` 调 `self.runtime.load_reference(name)`；`load_reference` 支持：

- 本地相对路径；
- 远程 URL；
- 模块名（`load_module` 延迟加载）。

本项目 `PyRuntime.load_module()` 目前只做：

```python
rel = str(name).replace("\\", "/").strip("/")
rel = rel[:-3] if rel.endswith(".py") else rel
rel = rel.replace("/", ".")
return importlib.import_module(f"{mod_name}.{rel}")
```

如果源写 `self.loadModule("https://.../helper.py")`，或 `self.loadModule("./helper")`，会直接失败。很多“聚合源”会用远程公共模块，这是实际兼容性风险。

建议：实现 `load_reference()`，按 FongMi `_resolve` 规则区分 URL/本地相对路径/模块名；远程引用下载到当前源目录并生成命名空间模块，不要放进全局 `sys.modules`。

### 3.11 Python 远程源缓存从不刷新（中高影响）

FongMi `Runtime` 每次创建新 generation，`read_source()` 都会重新读远程源；`close()` 删除 generation 目录。本项目 `load_spider()` 对远程源：

```python
if not os.path.exists(path):
    ... _fetch(api, timeout) ...
```

文件存在就直接复用，**没有 TTL、ETag、Last-Modified 或内容哈希校验**。上游修复源后，本项目可能长期跑旧代码，测活结果与 FongMi 不一致，且旧缓存会一直留在磁盘。

建议：至少加 TTL（例如 15 分钟或 1 小时，按探测轮次可配），或条件请求 `If-None-Match/If-Modified-Since`；`PyRuntime.destroy()` 清理本次 generation 的临时源文件（持久化 `sites/` 仍保留）。

### 3.12 JS 真 ESM 加载缺失（高影响，但改造量大）

FongMi `Module` 是真正的 ESM 模块加载器：

- `normalize("catvod") -> "assets://js/lib/catvod.js"`；
- `load(name)` 支持 `http(s)` 和 `assets://`；
- `pending` 去重、`LruCache` 缓存、Bytecode 缓存；
- `evaluateModule` 直接执行 ESM，支持 `import/export` 语义。

本项目 `esmToCjs()` 是正则转换，能覆盖常见 `import {A as a} from 'x'`、`export default`、`export function`、`export {A as a} from`，但以下情况会落到未覆盖分支：

- `export * from './x.js'`；
- `import.meta.url`；
- 动态 `import()`；
- top-level await；
- 带注释/多行/复杂别名/条件导入；
- 循环依赖的 ESM 语义。

这些不是“理论问题”：现代 ESM 源和部分公共库会用 `export *`、`import.meta`、动态 import。正则转换一旦漏掉，`assertNoEsmSyntax()` 会抛 `ESM_UNCONVERTED`，源直接判加载失败。

建议：**双模式**。

- 严格模式：用 Node 22 的 `vm.SourceTextModule`（`js_runtime.py` 已经带 `--experimental-vm-modules`）实现 `ModuleLoader`，支持 `catvod:host`、`assets://`、远程 URL，加载官方 `spider.js` 包装，要求 `default class extends Spider`。
- 兼容模式：保留现有 `esmToCjs`，专门兜底 drpy/老式 `__jsEvalReturn`/CJS 源。

探针报告里应标注 `style: esm-strict / cjs-legacy / drpy-rule`，这样“源本身不兼容 FongMi”与“本项目转换失败”可以区分。

### 3.13 JS `eval` 独立上下文（中高影响）

FongMi `Global.eval()` 是 `js.evalAsync(source, options)`，和当前 Spider 的 QuickJS 上下文绑定；`host.eval` 通过 `this.__evalContext` 执行。理论上源在 `init` 里设置的 Cookie、session、全局变量，`eval` 里的代码应能复用同一运行时环境。

本项目 `handle("eval")` 每次 `createEvalContext()`：

- 新建 `makeBridges(siteKey)`：新的根 Cookie、新的 sessions；
- 新建 `createHost()`：新的 cache 实例；
- 新建 `vm` 上下文：看不到主 Spider 的 module 全局、`net` 对象、session id。

如果源写 `this.js.eval("net.getCookie(...)")` 或 `eval` 里依赖 `init` 登录后的 Cookie，本项目会拿到空/旧状态。建议：`eval` 复用主运行时的 `bridges`/`host`，至少共享 Cookie/session/local/cache；模块级变量是否可见可单独评估，不要新建一套网络状态。

### 3.14 `htmlQuery`、`openWeb`、`dialog`、`wasm`、`rsaX` 等能力桩化（中影响）

FongMi `Global` 提供：

- `htmlQuery`：原生 HTML 选择器；
- `openWeb`：打开网页/WebView；
- `dialog`：选择/确认/输入；
- `wasm`：WASM 加载；
- `rsaX`：RSA；
- `s2t/t2s`：简繁转换。

本项目 `runner.mjs` 中：

- `htmlQuery()` 直接返回 `null`；
- `openWeb()` 返回 `false`；
- `dialog()` 返回 `null`；
- `wasm.load()` 抛“不支持”；
- `rsaX()` 返回空字符串；
- `s2t/t2s` 原样返回。

`htmlQuery` 对现代 JS 源影响较大：源可能用它替代 cheerio 做轻量选择。`openWeb/dialog` 对探针影响小，但对登录型源影响大。`rsaX` 对少数加密 API 源影响大。建议至少把 `htmlQuery` 用现有 `parseByRule`/cheerio 实现，`s2t/t2s` 接简繁表；其余按 P2 处理。

### 3.15 根 Cookie 跨轮不持久（中影响）

FongMi 根 `Net` 的 `Cookies` 由 `Spider.java` 构造时注入，生命周期由 App 管理；session 才是内存独立。本项目 JS `rootCookies` 是 `makeBridges()` 内的 `Map`，Python `PyNet._cookies` 是实例字典，进程结束即丢。

如果源在 `init` 里登录，探针同一进程内后续调用没问题；但下一轮重新加载源时，登录态丢失，可能被判“首页/详情失败”。建议：根 Cookie 按 siteKey 落盘（与 `local.json` 同目录），session Cookie 保持内存；写入要带域名/path 过期时间，不能只存 host。

### 3.16 错误对象与销毁超时（低中影响）

FongMi `Net.Result.failure()` 会把异常归一化为：

- `SSLException -> TLS verification failed`
- 超时 -> `Timed out`
- 取消 -> `Canceled`
- DNS -> `Host resolution failed`
- 非法参数 -> `Invalid request options`
并在前面拼异常类名。

本项目 `fetchPromise` 直接返回 `String(e.message)`，Python 返回 `str(e)`。源如果按 `Timed out`/`Canceled` 分支处理，行为不同。FongMi JS `destroy` 有 5 秒专用超时；本项目 `handle("destroy")` 直接 `await SPIDER.destroy()`，没有超时，坏源可能拖住 runner 退出。

建议：统一 `error` 字符串格式；`destroy` 加 5 秒 `Promise.race`，超时后放弃并关闭进程。

## 4. 为什么“引擎完全一致”不是正确目标

FongMi JS 是 QuickJS，Python 是 Chaquopy；本项目是 Node + CPython 子进程。把 Node 换成 QuickJS、把 CPython 换成 Chaquopy 既不现实，也没有必要。

真正要一致的是**源脚本可感知的契约**：

1. 源能 `import` 什么、`export default` 什么、`extends Spider` 后拿到什么；
2. `net.req` 返回什么形状、什么类型、什么错误；
3. `local/cache/session` 的生命周期和默认值；
4. `proxy/live/danmaku` 的返回约定；
5. 超时、销毁、异常如何表现。

所以正确策略是：**门面共享 + 语义对齐 + 引擎适配 + 差分测试**。不是复制 FongMi 的每个 Java 类。

## 5. 改进路线

### P0：先修“会造成误判”的语义 Bug（不改架构）

| 文件 | 改动 | 验收 |
|---|---|---|
| `py_base.py` | `cached`：`ttl <= 0` 直接跳过缓存；`stale` 默认 `True`；`persist` 仅在 `ttl > 0` 时写 | `ttl=0` 连续调用两次，loader 执行 2 次；过期 + `stale` 缺失时立即返回旧值并后台刷新 |
| `runner.mjs` | session cache 改内存；`closeSession` 删除；未知 `netId` 抛错，不回退根 jar | 关闭 session 后请求报 `Network session is closed`；重启进程无 `session_*.json` |
| `runner.mjs` / `py_base.py` | `redirect` 仅 `== 1` 跟随 | `redirect=2` 不跟随 302 |
| `runner.mjs` | `local` 区分缺失与空串，统一 JSON 序列化 | `set(k, "")` 后 `get(k)` 返回 `""`，`fallback` 不生效 |
| `py_runtime.py` | `_make_import_wrapper` 增加 `ModuleNotFoundError -> ensure/download -> retry` | 删除本地 `util.py`，源 `import util` 仍能从源 base URL 下载并加载 |
| `py_runtime.py` | 远程源加 TTL/ETag；`destroy` 清理 generation 临时目录 | 上游改动在 TTL 后可见；临时目录不无限增长 |

### P1：补齐高频兼容边界

| 文件 | 改动 | 验收 |
|---|---|---|
| `runner.mjs` | 增加 `vm.SourceTextModule` 真 ESM 加载器 + 官方 `spider.js` 包装；保留 CJS 兜底 | `export *`、`import.meta`、top-level await 源可加载；`default class extends Spider` 被严格校验 |
| `py_runtime.py` / `base/spider.py` | `load_reference` 支持 URL/相对路径/模块名；`loadModule` 走它 | `self.loadModule("https://.../helper.py")` 成功且不污染全局 |
| `runner.mjs` | `eval` 复用主 `bridges`/`host`，不新建 Cookie/session | `init` 设 Cookie 后 `js.eval("net.getCookie(...)")` 能读到 |
| `runner.mjs` | `htmlQuery` 接 `parseByRule`/cheerio；`getUserAgent` 可配置；根 Cookie 落盘 | 使用 `htmlQuery` 的源通过；重启后根 Cookie 仍在 |
| `runner.mjs` / `py_base.py` | `postType=form-data`、raw byte body、`HEADER -> HEAD`、`data/body` 互斥 | 表单/上传/HEAD 请求与 FongMi 一致 |
| `runner.mjs` / `py_base.py` | `buffer=1/3` 返回二进制视图；错误字符串归一化 | 源用 `ArrayBuffer.isView`/`Timed out` 分支时行为一致 |
| `runner.mjs` | `destroy` 5 秒超时；`closeSession` 释放 cache/cookies | 坏源不会拖住 runner |

### P2：完整运行时能力（探针不需要，但“完整替代”需要）

| 能力 | 现状 | 建议 |
|---|---|---|
| `proxy` 端点 | 只有 URL 语义，无真实 `9978` 服务 | 单独实现本地 HTTP proxy；`proxy` 返回 `[status,mime,body,headers]`，支持 bytes/stream |
| `stream/openStream` | JS/Py 基本桩 | 基于 Node stream / Python http.client 实现分块读、close、错误 |
| `ws/connect` | JS `ws` 抛错、`connect` 返回 0；Py 无 | 接 `ws`/WebSocket 库；session 生命周期与 FongMi 对齐 |
| `danmaku` | 无 emitter | JS/Py 都实现 `emit` 回调 + stop callable |
| `dialog/openWeb/wasm/RSA` | 桩 | 按优先级补齐；探针可继续返回默认值 |
| `download` | 无 `maxBytes/size/threads/resume` | 至少支持 `maxBytes` 与断点续传；路径相对 app cache 目录 |

## 6. 边界契约测试建议

不要只跑“源能不能返回列表”，要跑“返回的类型和生命周期是否与 FongMi 一致”。建议新增一组独立于业务源的 `runtime_contract` 夹具：

| 用例 | 断言 |
|---|---|
| `cache_ttl0` | 连续两次 `cached(key, {ttl:0}, loader)`，loader 调用 2 次 |
| `cache_stale_default` | 过期条目 + 慢 loader，立即返回旧值，后台刷新 |
| `session_cache_isolated` | session 关闭/进程重启后无缓存命中；未知 id 报错 |
| `local_empty` | `set(k, "")` 后 `get(k)` 返回 `""`，fallback 不生效 |
| `redirect_2` | 302 不跟随，返回 302 |
| `import_on_demand` | 删除本地 `util.py`，`import util` 触发下载并成功 |
| `load_reference_url` | `loadModule("https://.../helper.py")` 成功 |
| `esm_export_star` | `export * from './x.js'` 能加载 |
| `esm_import_meta` | `import.meta.url` 有值 |
| `esm_top_level_await` | 顶层 await 能执行 |
| `eval_cookie` | `init` 设 Cookie 后 `js.eval` 内 `net.req` 携带 Cookie |
| `buffer_types` | `buffer=1/3` 是二进制视图，不是普通数组 |
| `post_form_data` | `postType=form-data` 生成 multipart，字段正确 |
| `error_normalize` | 超时错误含 `Timed out`，取消含 `Canceled` |
| `destroy_timeout` | `destroy` 卡住时 5 秒内返回 |

然后做两层回归：

1. **夹具差分**：同一组合约用例分别跑 JS/Py，输出 JSON 快照对比。
2. **真实源差分**：155 条源跑 `home/category/detail/search/play`，记录 `load/style/step/err`；把错误分类为 `source_broken`、`runtime_contract`、`network_external`。只有 `runtime_contract` 才计入运行时兼容性改进。

## 7. 风险与边界

- **严格 ESM 模式可能降低旧源通过率**：drpy/老式源依赖全局 `rule`、`__jsEvalReturn`、`eval`，不能一刀切。必须保留兼容模式，并在报告里标注 style。
- **二进制类型改造可能影响 JSON 序列化**：`Uint8Array` 在 RPC 结果里会被 `JSON.stringify` 成对象；只有 `net.req` 的 `content` 需要二进制身份，不要把整个 Spider 返回值都改成 typed array。
- **根 Cookie 持久化涉及安全**：不要明文存敏感 Cookie 到项目目录；按 siteKey 放运行时缓存目录，限制权限，提供清理入口。
- **proxy/stream 是另一条产品线**：桌面端没有 `9978` 服务时，不要为了“看起来一致”把 `proxyUrl` 指向不存在的端口；应明确 `proxyUrl` 只生成 URL，真实代理由宿主提供。
- **不要用 FongMi 的 Android `Download` 语义硬套桌面端**：`maxBytes/threads/resume` 可以实现，但路径、权限、磁盘配额要按桌面环境调整。

## 8. 一句话总结

**本项目与 FongMi 的“门面”已经很像，差的是“模块加载、缓存/session 生命周期、二进制/错误/超时语义、以及流媒体能力”。** 先把 P0 的语义 Bug 修掉，再用真 ESM + 官方 `spider.js` 包装 + Python `load_reference`/按需 import 把模块层补齐；proxy/stream 等放到 P2，不要和探针兼容性混在一起做。

## 参考源码

- <https://github.com/FongMi/TV>
- <https://raw.githubusercontent.com/FongMi/TV/fongmi/quickjs/src/main/java/com/fongmi/quickjs/crawler/Spider.java>
- <https://raw.githubusercontent.com/FongMi/TV/fongmi/quickjs/src/main/java/com/fongmi/quickjs/method/Global.java>
- <https://raw.githubusercontent.com/FongMi/TV/fongmi/quickjs/src/main/java/com/fongmi/quickjs/method/Network.java>
- <https://raw.githubusercontent.com/FongMi/TV/fongmi/quickjs/src/main/java/com/fongmi/quickjs/method/Cache.java>
- <https://raw.githubusercontent.com/FongMi/TV/fongmi/quickjs/src/main/assets/js/lib/spider.js>
- <https://raw.githubusercontent.com/FongMi/TV/fongmi/quickjs/src/main/assets/js/lib/catvod.js>
- <https://raw.githubusercontent.com/FongMi/TV/fongmi/quickjs/src/main/assets/js/lib/net.js>
- <https://raw.githubusercontent.com/FongMi/TV/fongmi/quickjs/src/main/java/com/fongmi/quickjs/utils/Module.java>
- <https://raw.githubusercontent.com/FongMi/TV/fongmi/catvod/src/main/java/com/github/catvod/net/Net.java>
- <https://raw.githubusercontent.com/FongMi/TV/fongmi/catvod/src/main/java/com/github/catvod/net/NetOptions.java>
- <https://raw.githubusercontent.com/FongMi/TV/fongmi/catvod/src/main/java/com/github/catvod/net/NetRequest.java>
- <https://raw.githubusercontent.com/FongMi/TV/fongmi/catvod/src/main/java/com/github/catvod/net/NetCache.java>
- <https://raw.githubusercontent.com/FongMi/TV/fongmi/catvod/src/main/java/com/github/catvod/net/CacheOptions.java>
- <https://raw.githubusercontent.com/FongMi/TV/fongmi/catvod/src/main/java/com/github/catvod/utils/Local.java>
- <https://raw.githubusercontent.com/FongMi/TV/fongmi/chaquo/src/main/python/app.py>
- <https://raw.githubusercontent.com/FongMi/TV/fongmi/chaquo/src/main/python/runtime/loader.py>
- <https://raw.githubusercontent.com/FongMi/TV/fongmi/chaquo/src/main/python/runtime/net.py>
- <https://raw.githubusercontent.com/FongMi/TV/fongmi/chaquo/src/main/python/base/spider.py>
- <https://raw.githubusercontent.com/FongMi/TV/fongmi/chaquo/src/main/java/com/fongmi/chaquo/Spider.java>
