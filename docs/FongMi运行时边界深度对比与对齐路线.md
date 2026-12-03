# FongMi/TV 运行时边界深度对比与对齐路线

版本：2026-12-03  
对照对象：FongMi/TV `fongmi` 分支当前源码（`quickjs` + `chaquo` + `catvod`）  
本项目：`E:\Download\Project\tvbox-source` 当前工作区

## 一、结论先行

前十一批改造把“请求参数级”的边界已经对齐得比较细：请求体、`postType`、`buffer`、`redirect===1`、Cookie Domain、proxy 内层还原、RSA、播放返回 header，这些都已经接近 FongMi 的 `NetOptions/NetRequest/NetCache/Crypto` 语义。

但“运行时级”的兼容度仍然明显低于“方法名覆盖度”。当前更准确的判断是：

| 维度 | 当前判断 | 说明 |
|---|---|---|
| JS 方法名覆盖 | 约 85%～90% | `catvod.js`、`net.js` 基本是原版；主要缺口在 `js.eval`、`startDanmaku/stopDanmaku`、`ws/connect/stream`、`dialog/openWeb/wasm` |
| JS 行为语义 | 约 65%～75% | 现代源加载、输出契约、缓存并发、超时生命周期与 QuickJS 宿主不完全等价 |
| Python 方法名覆盖 | 约 75%～80% | 缺 `stream`、`ws`、`connect`，`download` 选项不完整 |
| Python 行为语义 | 约 60%～70% | 源加载器不是 FongMi 的 `Runtime`，输出校验更宽松，缓存没有 single-flight |
| 基础网络语义 | 约 85% | 请求方法、body、redirect、buffer、cookie 域、proxy、RSA 已基本对齐 |
| 输出契约 | 约 50%～60% | FongMi 会严格报错的返回类型，本项目有一部分被静默当成空结果 |
| 高级网络能力 | 约 30% | WebSocket、流式响应、`connect`、嵌套 JS 基本未实现或只有占位 |

**一句话：现在不是“运行时框架没对齐”，而是“基础请求对齐了，源加载、输出契约和高级能力还没有对齐”。** 对测活误判影响最大的，也不是少一个冷门 API，而是下面三件事：

1. 源返回类型不合法时，本项目可能静默变成空结果，FongMi 则会抛出运行时错误；
2. 一次调用超时后，本项目会把整个站点运行时标记为 broken，后续步骤全部失败；
3. 现代源/远程依赖加载失败，或 `ws/connect` 这类能力不可用时，错误被当成“源不可用”，没有区分“运行时能力不支持”。

这三类问题会把“运行时兼容性不足”伪装成“源本身失效”，直接污染测活结论。

## 二、双方运行时到底是什么

### 2.1 FongMi 的 JS 侧

FongMi 不是 Node.js 运行时，而是 **QuickJS + Java bridge**：

- `quickjs/.../crawler/Spider.java` 负责创建 QuickJS 上下文、绑定 `Global`、调用源码方法；
- `Global.java` 绑定 `req`、`stream`、`openStream`、`cached`、`local`、`rsaX` 等宿主能力；
- `assets/js/lib/catvod.js`、`net.js`、`spider.js` 是随 APK 分发的 JS 兼容层；
- `spider.js` 在加载时要求源码 `export default class ... extends Spider`，并用 `createSpider()` 包装所有方法；
- `output(value)` 只接受对象或数组（`liveContent` 额外允许字符串），否则抛 `Spider data must be an object or array`；
- `startDanmaku/stopDanmaku` 也在包装层统一处理。

也就是说，FongMi 的“源码方法”并不是直接被 Java 调用，而是先经过 `spider.js` 的包装层。这个包装层本身就是契约的一部分。

### 2.2 本项目的 JS 侧

本项目是 **Node.js 常驻进程 + JSON-RPC**：

- `script/vendor/node_runner/runner.mjs` 负责加载源码、创建 `host`、执行方法；
- `script/vendor/spider_doctor/runtimes/js_runtime.py` 负责一个站点一个 Node 进程、RPC 调用和超时；
- 现代源优先走原生 ESM，失败回退到 `vm + esmToCjs`；
- `callFn()` 负责方法别名、`await`、`JSON.stringify` 和少量 `MODERN` 校验。

这套结构对桌面测活是合理的，但它目前是“直接调用 SPIDER 方法”，没有完整复刻 `spider.js` 的包装层。因此 FongMi 在加载期就会拒绝的源，本项目可能接受；FongMi 在返回期会抛错的源，本项目可能得到一个空字符串或 `null`。

### 2.3 FongMi 的 Python 侧

FongMi Python 是 **Chaquopy + 每站点 Runtime 代际目录**：

- `chaquo/.../app.py` 的 `spider()` 调用 `Runtime(...).create()`；
- `runtime/loader.py` 每次创建唯一 `generation` 目录，源和依赖都落在该代际目录；
- `read_source()` 支持 HTTP、`file://`、本地路径和内联源码；远程依赖用 `urljoin` 解析相对路径；
- `loader.py` 实现包、`__init__.py`、循环依赖等待、模块锁，以及关闭时的清理；
- `app.py` 的 `encode_json()` 严格要求 `dict` 或 `list`；`isVideoFormat`/`manualVideoCheck` 严格要求 `bool`；
- `runtime/net.py` 的 `NetAdapter` 提供 `stream`、`openStream`、`ws`、`connect`、`batch`、`map`、`download`、`cached/cachedText`、`peek/refresh`。

本项目的 `py_runtime.py` 是自定义加载器：按 API 哈希目录、默认 900 秒 TTL、`_SourceLocalFinder` 做命名空间隔离、预下载依赖。它能跑通不少源，但不是 FongMi `Runtime` 的等价实现。

## 三、逐项对比

### 3.1 JS 源加载与出口

| 项目 | FongMi | 本项目 | 影响 |
|---|---|---|---|
| 默认出口 | 必须是 `export default class extends Spider` | 允许 `export default` 函数/类/对象；`MODERN` 只用 `Function.toString()` 是否以 `class` 开头判断 | 会接受 FongMi 会拒绝的源；转译/压缩后的 class 可能被误判 |
| 方法包装 | `spider.js` 的 `createSpider` 统一包装 | `callFn` 直接调用 `SPIDER` 方法 | 输出契约、`this` 绑定、`destroy` 行为不完全一致 |
| 输出校验 | `output()` 严格检查对象/数组，`liveContent` 允许字符串 | 只有 `MODERN` 分支做部分检查；`isVideo`/`manualCheck` 不校验 bool | 非法返回可能被 `parse_result` 静默成 `{}`，形成假阴性 |
| 模块路径 | `catvod` 别名、`assets://`、相对路径、HTTP 相对依赖都由 `Module` 解析 | 原生 ESM 只保证 `catvod` 包装；本地同级 `.js` 会复制；远程相对依赖直接回退 vm | 远程现代源、`assets://` 依赖、循环 ESM 的行为不同 |
| 依赖缓存 | 模块缓存 + 字节码缓存 | 原生 `import()` 每次带 `?t=` 重新加载；vm 路径有 7 天远程缓存 | 加载耗时和热更新行为不同 |
| 源码下载 | `Global` 走 Net，带超时/状态码语义 | `fetchSource()` 直接 `fetch`，无超时、无 404 分类 | 网络失败可能表现为长时间挂起或普通异常 |

最需要修的是**远程现代源的相对依赖**。当前 `tryLoadModernEsm()` 遇到远程源且 import 里有 `./xxx` 时会直接退出原生 ESM 路径，落到 `vm + esmToCjs`。这对普通源码可能还能跑，但对使用 `import.meta`、顶层 `await`、ESM 循环依赖、`export *` 的现代源不等价。FongMi 的 `Module` 是能处理这些的。

### 3.2 JS 方法与能力

| 能力 | FongMi | 本项目 | 判断 |
|---|---|---|---|
| `net.req` | 完整 OkHttp 语义 | `fetchPromise`/`syncCurl` 两套 | 基础请求已较接近；两套路径存在语义差 |
| `net.stream` | 真实流式 | `host.stream()` 返回错误对象 | 不支持，源会抛错 |
| `net.openStream` | 真流式、分块读 | 先整响应缓冲再分块 | 读语义接近，内存/首包时间不同 |
| `net.ws` | WebSocket | 抛 `websocket is not supported` | 不支持 |
| `net.connect` | WebSocket 事件 + 回调 | 返回 `0`，回调永远不触发 | 比抛错更危险，源会挂到超时 |
| `net.batch/map` | 有失败即停止新任务 | 线程池/限流实现，失败传播接近 | 中等 |
| `net.cached` | single-flight、容量 64/16MB、stale 后台刷新 | TTL/stale/后台刷新有，缺 single-flight 和容量控制 | 高并发下会重复加载、内存无上限 |
| `js.eval` | 最多 10 个嵌套上下文 | `host.eval` 依赖 `__evalContext`，JS 侧 `SPIDER.js` 被替换成抛错桩 | JS 嵌套源不支持；Python 侧反而有 eval worker |
| `startDanmaku/stopDanmaku` | `spider.js` 包装 | 未实现 | 弹幕源不兼容 |
| `dialog` | Android 对话框 | `host.dialog()` 返回 `null` | UI 类源不应判失败，应判跳过 |
| `openWeb` | 可打开网页 | 恒 `false` | 登录/验证类源不兼容 |
| `wasm.load` | 支持 | 抛错占位 | 不支持 |
| `aesX` | AES-CBC/GCM，key 按 16 字节处理 | 选 `aes-256/192-cbc` 但 key 仍固定 16 字节，Node 会因 key 长度报错并返回空串 | **实际 bug**：AES-256/192 源会静默失败 |
| `desX` | DESede（3DES） | 单 DES-CBC | **实际 bug**：3DES 源结果错误 |
| `s2t/t2s` | 简繁转换 | 原样返回 | 标题类源可能显示差异，通常不致命 |
| `randomX` | 1～1024 字节 | 上限 64 字节 | 少数 nonce 场景不兼容 |

`net.connect` 返回 0 这一条要特别强调：FongMi 的 `connect` 是 WebSocket 连接，源码通常会等 `callback` 的 `open/message/close` 事件。本项目返回 0 但不触发回调，源码会一直等到 `JsRuntime` 超时，随后整个运行时被标记 broken。这比“立即抛 unsupported”更容易造成连续误判。

### 3.3 JS 网络与状态

已对齐较好的部分：

- `data` 与 `body` 互斥；
- GET/HEAD 拒绝 body；
- `postType` 只允许 `json/form/form-data`；
- raw body 必须有显式 `Content-Type`；
- raw 数组按 0..255 校验并转字节；
- `buffer` 0/1/2/3 的身份语义；
- `redirect === 1` 才跟随；
- proxy 内层 `url` 还原与 proxy header；
- `rsaX` 的 PKCS1/OAEP/NoPadding 和分块；
- Cookie 的 Domain 合并和过期删除；
- 播放返回 `header/headers` 的持久化。

仍存在的差异：

1. **缓存没有 single-flight**：FongMi 的 `NetCache` 对同一 key 的并发 miss 只允许一个 loader，其他等待同一个结果；本项目每个调用都会起 loader。多个分类/详情/播放步骤同时触发同一个缓存 key 时，会重复请求站点。
2. **缓存没有容量上限**：FongMi 默认 64 条/16MB，本项目按站点持久化，没有 LRU 淘汰。长时间跑大量源时，`net_cache.json` 会持续变大。
3. **跨进程持久化没有锁**：`writeJsonAtomic()` 是临时文件 + `os.replace`，但多个进程对同一 `siteKey` 并发写 `cookies.json`、`net_cache.json`、`local.json` 时是 last-write-wins。若探针并行复用同一站点，可能丢 Cookie 或丢缓存更新。
4. **Cookie 只做了 Domain/过期**：没有 Path 隔离、Secure/HttpOnly/SameSite。FongMi 的 OkHttp CookieJar 会按 Path 和 Scheme 选择 Cookie，本项目可能把不应发送的 Cookie 带到子路径或 HTTP 请求。
5. **两套请求路径**：`makeNetGlobal.req` 用 `bridges.__fetch`（异步），`makeBridges.req` 和 vm 全局 `req` 用 `syncCurl`。`syncCurl` 会隐式补 `User-Agent` 和 `Referer`，而 FongMi 的 `NetRequest` 不做这个隐式注入；对依赖精确请求头的站点会产生不同响应。`syncCurl` 也不支持 `form-data` 和 raw bytes，只能报错或降级。

### 3.4 Python 源加载

| 项目 | FongMi | 本项目 | 影响 |
|---|---|---|---|
| 远程源缓存 | 每次 `Runtime` 创建都重新读取；无 TTL | 默认 900 秒 TTL，可用 `SPIDER_DOCTOR_PY_SOURCE_TTL` 覆盖 | 源更新后最多 15 分钟仍旧代码；跨轮测活可能测到旧版本 |
| 依赖解析 | `urljoin` 处理 HTTP 相对路径；包/`__init__.py`；循环依赖等待 | 预下载依赖 + `_SourceLocalFinder` 命名空间 | 复杂包、循环依赖、动态 `getDependence` 不等价 |
| 内联源码 | 支持非文件字符串 | 非 HTTP 时按本地路径读取 | 内联源不能直接加载 |
| 命名空间 | 每 Runtime 唯一 `_tv_py_<generation>` | 每源 `sd_<hash>_<uuid>` 命名空间 | 单源隔离接近；但 `base.spider` 仍是全局模块 |
| 生命周期 | 关闭时删除代际目录、清理模块 | 有 finder 清理和模块清理，但目录保留 | 长期运行会积累临时源目录 |

`base.spider` 是全局 `sys.modules` 条目，`use_project_base()` 会把它替换成项目 helper 版。多个 `PyRuntime` 实例共享同一个 `base.spider` 模块；如果 helper 内部有缓存/状态，理论上会跨站点串。FongMi 的 Runtime 是把 `base` 放进自己的命名空间的，这一点本项目还没有完全做到。

### 3.5 Python 方法与输出契约

| 能力 | FongMi | 本项目 | 判断 |
|---|---|---|---|
| `homeContent` 等 | `encode_json` 只接受 dict/list | `_call` 对非字符串直接 `json.dumps`，字符串原样返回 | 返回字符串/标量时本项目不报错，后续 `parse_result` 变 `{}` |
| `isVideoFormat` | 必须 bool | 原样返回 | 非 bool 可能被探针当成假值 |
| `manualVideoCheck` | 必须 bool | 原样返回 | 同上 |
| `action` | `encode_json` 严格要求 dict/list | `_call` 接受字符串/标量 | 契约更宽松 |
| `proxy` | 要求 list/tuple 且至少 3 项，body 支持 text/bytes/stream | 有 proxy 支持，但缺少严格的长度/类型校验 | 错误可能更晚才暴露 |
| `openStream` | `StreamAdapter`，真流式 | `PyStream`，先缓冲后分块 | 读语义接近，内存/首包不同 |
| `stream` | 支持字符串 URL 和 async iterable | 无 | 不支持 |
| `ws` | WebSocket | 无 | 不支持 |
| `connect` | WebSocket 回调 | 无 | 不支持 |
| `download` | 支持 maxBytes、threads、size、断点续传等 | 简单 urllib 下载，只有 redirect/cookie/timeout | 大文件/限速场景不等价 |
| `json` | 强制文本响应，校验 status | 未检查 `buffer` 是否文本 | `buffer=1` 时可能把 list 丢给 `json.loads` |
| `cached` | 单飞、容量、loader 异常包装 | TTL/stale/持久化有，缺单飞和容量 | 并发重复加载 |
| `getUserAgent` | 宿主 UA | 固定 Android Chrome UA | 依赖 UA 的站点响应可能不同 |

Python 侧最关键的并不是“少几个方法”，而是 **`encode_json` 的严格性没有复刻**。`checker.parse_result()` 对非法 JSON 直接返回 `{}`，所以一个本应抛 `TypeError` 的源，在本项目里会表现为“首页为空”，然后被评分成低质量或不可用。这是测活误判的典型路径。

### 3.6 Python 网络细节

已对齐较好的部分：

- `req` 的 method/header/params/body/data/postType；
- `buffer` 0/1/2/3；
- `redirect` 0/1；
- Cookie 域合并和过期删除；
- `session` 独立 Cookie；
- `cached/cachedText` 的 ttl/stale/persist；
- `openStream` 的 `read/close` 基本形状；
- `loadModule/load_reference` 的按需依赖。

仍需补的差异：

1. `download` 没有 `maxBytes`、`threads`、`size`、断点续传；
2. `stream`/`ws`/`connect` 缺失；
3. `cached` 没有 single-flight，且 loader 抛异常时的包装语义不同；
4. `json` 没有强制 `buffer=0` 或检查 `content` 是否为文本；
5. `getUserAgent` 固定值；
6. `base.spider` 全局共享，跨站点状态隔离不彻底。

## 四、为什么“看起来方法都有了，兼容性还是不一致”

### 4.1 方法名覆盖 ≠ 行为覆盖

`lib/net.js` 和 `lib/catvod.js` 是原版文件，所以源码调用 `net.ws`、`net.connect`、`net.stream` 时不会报“方法不存在”，而是进入本项目的 `host` 占位实现：

- `ws` 抛错；
- `connect` 返回 0 但不回调；
- `stream` 返回 `{error}`；
- `openStream` 能读但先整包缓冲；
- `dialog` 返回 null；
- `wasm` 抛错。

对源码来说，这比“方法不存在”更隐蔽：它可能继续执行，也可能挂起，最后表现为超时或空数据。

### 4.2 FongMi 的包装层被绕过了

FongMi 的 `spider.js` 负责：

- 强制 `default class extends Spider`；
- 统一 `await`；
- 统一输出序列化；
- 统一 `destroy` 和弹幕停止；
- 统一 `startDanmaku/stopDanmaku`。

本项目是直接调用 `SPIDER`，只在 `MODERN` 分支做少量检查。结果是：

- 加载期少了一道类型门；
- 返回期少了一道序列化门；
- `destroy` 少了对弹幕的清理；
- `this` 绑定和包装对象行为不完全一致。

### 4.3 超时语义不同

FongMi 的 QuickJS 调用有 invocation 概念，单个调用失败/取消不等于整个上下文永久损坏；本项目 `JsRuntime` 一旦超时就 `_kill()` 并标记 `_broken`，之后所有调用都直接返回 `RuntimeTimeout`。`PyRuntime` 同样把 `_broken` 永久置位。

在测活链路里，这会造成：

- 首页慢一次 → 分类/详情/播放全部失败；
- 某个源在 init 时慢 → 整站被判不可用；
- 一次临时网络抖动 → 后续步骤没有机会恢复。

这不是“FongMi 也会超时”能解释的：FongMi 失败一次后，下一次可以新建调用/新上下文；本项目是把同一个运行时的后续全部封死。

### 4.4 缓存并发与跨轮状态

FongMi `NetCache` 对并发 miss 做 single-flight，且有 64 条/16MB 上限；本项目没有。探针在一次站点检查里可能连续触发 `home/category/detail/play`，同一个缓存 key 被多个步骤同时请求时，本项目会重复打站点，既增加被限流概率，也让“本轮结果”和“下一轮结果”不一致。

跨进程方面，`cookies.json`、`net_cache.json`、`local.json` 都是按 `siteKey` 持久化的普通 JSON 文件，没有跨进程锁。只要同一站点被两个 worker 同时探测，最后写入者会覆盖另一个进程的更新。FongMi 是单应用进程内的 CookieJar/NetStore，不存在这个问题。

## 五、建议的对齐路线

### P0：先让测活结论不被运行时差异污染（1～2 天）

1. **建立运行时错误分类**
   - 新增 `RuntimeUnsupported`、`RuntimeContractError`、`RuntimeTimeout`、`SourceLoadError` 四类。
   - 对 `ws/connect/stream/dialog/openWeb/wasm` 这类桌面端不实现的能力，返回 `RuntimeUnsupported`，探针标 `skipped`，不要标 `play=false` 或 `home=false`。
   - `connect` 不要返回 0 后静默等待，立即抛 `RuntimeUnsupported`，避免挂到超时。

2. **复刻输出契约**
   - JS：无论是否 `MODERN`，统一按 `spider.js` 的 `output()` 校验；`isVideoFormat/manualVideoCheck` 必须是 bool；`liveContent` 只允许字符串或对象/数组；`destroy` 不序列化。
   - Python：按 `app.py` 的 `encode_json()`/`boolean_result()` 校验；`home/category/detail/search/player/action` 只接受 dict/list；`isVideoFormat/manualVideoCheck` 只接受 bool。
   - 校验失败时记录 `RuntimeContractError`，不要让 `parse_result()` 静默变 `{}`。建议在 `checker.parse_result()` 增加一个“原始返回非空但类型非法”的分支，供评分层识别。

3. **超时改为步骤级，不污染整站**
   - `JsRuntime`/`PyRuntime` 超时后重启运行时，当前步骤失败，后续步骤仍可继续；不要永久 `_broken`。
   - 保留持久化的 Cookie/cache/local，重启后重新 `init` 一次。
   - 如果重启也失败，再把站点标为运行时不可用。

4. **加载错误分类**
   - `fetchSource()` 加超时、状态码、内容类型检查；404 归 `SourceNotFound`，网络错误归 `SourceLoadError`，语法/出口错误归 `SourceParseError`。
   - Python 侧区分“源下载失败”“依赖下载失败”“import 失败”“实例化失败”。

### P1：补齐高频能力（3～5 天）

5. **JS 包装层**
   - 实现 `createSpider` 等价包装：统一 `await`、输出校验、`destroy`、`startDanmaku/stopDanmaku`。
   - 加载时检查 `mod.default.prototype instanceof Spider`；不满足时按 FongMi 的方式报 `Spider requires a default class extending Spider`。
   - 保留现有 `__jsEvalReturn`/`__JS_SPIDER__`/drpy 兼容分支，但这些分支不要冒充现代源契约。

6. **JS 嵌套 eval**
   - 为 `SPIDER.js` 提供真正的 `eval`，复用 `createEvalContext`，限制嵌套深度（FongMi 是 10 层）。
   - 现在 Python 的 `PyJs` 已经有 `JsRuntime.eval`，JS 侧反而缺，属于不对称。

7. **Python `stream/ws/connect`**
   - `stream`：对字符串 URL 复用 `openStream`，包装成带 `read/close/__enter__/__exit__` 的对象；对 async iterable 提供分块读取。
   - `ws`/`connect`：优先用 Node 侧 WebSocket 或 Python `websocket-client`，没有依赖时明确抛 `RuntimeUnsupported`，不要静默缺失。
   - `download` 补 `maxBytes`、`threads`、`size`、断点续传的最小可用版本。

8. **缓存 single-flight 与上限**
   - JS/Python 都增加 per-key in-flight 表；同 key 的并发 miss 只允许一个 loader，其余等待同一个结果。
   - 增加容量上限（可先按 64 条/16MB），淘汰最旧条目。
   - 跨进程写文件时加站点级文件锁；或者探针模式默认关闭 `persist`，只保留内存缓存。

9. **AES/DES 修正**
   - `aesX` 按 FongMi 的 key 处理方式统一为 16 字节 key 的 AES-CBC；如果要支持真正的 256/192，必须按 key 长度选择算法，不能选 256 却给 16 字节 key。
   - `desX` 改为 DESede（3DES），按 FongMi `getDesEdeKey()` 的方式扩展 key。
   - `randomX` 放宽到 1～1024。

### P1/P2：现代源加载

10. **JS 远程相对依赖**
    - 不要让远程现代源因为 `./util.js` 直接退出原生 ESM。
    - 在 `workDir` 里按相对路径下载依赖，保留目录结构；把 `assets://js/lib/*` 重写到本地包路径；`catvod` 和 `catvod:host` 继续走包别名。
    - 对循环依赖、`export *`、`import.meta` 至少做到原生 ESM 可加载；无法处理时明确回退并记录 `SourceLoadError`，不要静默变成 vm。

11. **Python 加载器向 Runtime 靠拢**
    - 探针模式把 `SPIDER_DOCTOR_PY_SOURCE_TTL` 默认设为 0，或按“每轮刷新一次”处理；至少不要让 15 分钟旧代码影响测活结论。
    - 支持 HTTP 相对依赖的 `urljoin`、包 `__init__.py`、循环依赖等待；这些 FongMi 已经有成熟实现，可以按它的 `loader.py` 结构移植。
    - `base.spider` 改为每 Runtime 命名空间隔离，避免全局模块串状态。

12. **Cookie 完整语义**
    - 补 Path 隔离、Secure、HttpOnly、SameSite；至少在发送前按 Path 前缀过滤，按 HTTPS 判断 Secure。
    - 过期时间持久化，避免重启后把已过期 Cookie 继续发送。

### P2：明确“桌面不支持”的能力

13. 对 `dialog`、`openWeb`、`wasm` 做能力声明，而不是假装可用：
    - `openWeb` 返回 false 可以；
    - `dialog` 返回 null 可以；
    - `wasm` 抛 `RuntimeUnsupported`；
    - 但探针必须把这类源标记为“能力跳过”，不能计入源质量失败。

## 六、验收方式

建议不要再用“语法检查 + 单测”作为主要验收，补三类对照测试：

1. **契约对照测试**
   - 同一个源分别返回 `null`、字符串、数组、非法 JSON、非 bool 的 `isVideoFormat`；
   - FongMi 抛错的情况，本项目应记录 `RuntimeContractError`，而不是 `{}`。

2. **加载对照测试**
   - 远程现代源：`import './util.js'`、`import 'assets://js/lib/net.js'`、`export default class extends Spider`；
   - 远程 Python 源：相对 `util.py`、包 `__init__.py`、循环 import、15 分钟内更新源；
   - 记录加载路径、耗时、是否命中原生 ESM/回退 vm。

3. **状态对照测试**
   - 两个进程同时探测同一 `siteKey`，检查 `cookies.json`/`net_cache.json` 是否丢更新；
   - 一次慢调用后继续调用下一个方法，检查是否还会被 `_broken` 封死；
   - 同一缓存 key 并发 10 次，检查站点请求次数是否只有 1 次。

4. **真实源抽样**
   - 选 30 条：10 条现代 ESM、10 条 legacy/drpy、10 条 Python；
   - 每条记录 `load_style`、`runtime_capability`、`contract_error`、`timeout_stage`、`cache_hit`；
   - 和 FongMi 同时间跑同一源的结果做 diff，重点看“FongMi 有数据、本项目空”的样本。

## 七、不要做的事

- 不要为了“兼容”把 `connect` 继续返回 0 并静默等待；这会把能力缺失伪装成网络超时。
- 不要把 `parse_result()` 的 `{}` 当成“源没有数据”；它同时吞掉了运行时契约错误。
- 不要只加方法名而不实现行为；`ws/connect/stream` 的方法名已经存在，问题在 host 占位。
- 不要用提高超时来掩盖 `connect`/`ws` 未实现；超时只会让误判更慢。
- 不要把 Android UI 能力（`dialog/openWeb`）强行模拟成成功；测活应标记跳过。

## 八、最终判断

本项目现在的运行时边界可以概括为：

**基础网络协议层已经接近 FongMi；源加载层和输出契约层仍是“能跑”而不是“同语义”；高级网络能力基本是占位。**

如果目标是“测活结果尽量和 FongMi 一致”，优先级应该是：

1. 先修输出契约和错误分类（直接减少假阴性）；
2. 再修超时生命周期和缓存并发（减少跨轮污染）；
3. 再修现代源加载（减少“明明能看的源被判死”）；
4. 最后补 `ws/connect/stream/dialog/wasm` 等长尾能力。

按这个顺序，收益最大；反过来先补长尾 API，测活结论仍然会被契约错误和超时污染。
