# FongMi/TV 与 tvbox-source 运行时边界兼容性分析

分析对象：

- FongMi/TV `fongmi` 分支的 QuickJS（JS）和 Chaquopy（Python）运行时。
- 本项目 `script/vendor/node_runner/runner.mjs`、`script/vendor/spider_doctor/runtimes/js_runtime.py`、`py_runtime.py`、`py_base.py`、`script/vendor/base/spider.py`。

结论先行：当前差距主要不是“JS/Python 引擎本身像不像”，而是**宿主边界（host contract）不完整**。入口、方法名、参数序列化已经做得比较接近；真正影响源能不能跑起来的是模块加载、网络选项、会话/Cookie、持久化缓存、Python 侧 `js.eval` 和流式/WebSocket 能力。

---

## 一、FongMi 的真实运行时结构

### 1. JS：QuickJS + `spider.js` 包装层

FongMi 的 JS 源不是直接在 QuickJS 里调用源码，而是：

1. `crawler/Spider.java` 创建 QuickJS context；
2. 设置 `Module` 作为模块加载器；
3. `evaluateModule(api)` 执行源模块；
4. 再执行 `assets://js/lib/spider.js`；
5. `spider.js` 要求源 `export default class extends Spider`；
6. 包装 `homeContent/categoryContent/detailContent/searchContent/playerContent/liveContent/action`，把返回值序列化成 JSON 字符串；
7. 通过 `host.attach(wrapped, dialogActions)` 把包装对象交给宿主；
8. `Global` 把 `catvod:host` 的 `req/sleep/local/cached/dialog/proxyUrl/stream/openStream/ws/wasm/...` 绑定到 QuickJS。

关键源码：

- `quickjs/src/main/java/com/fongmi/quickjs/crawler/Spider.java`
- `quickjs/src/main/assets/js/lib/spider.js`
- `quickjs/src/main/java/com/fongmi/quickjs/method/Global.java`
- `quickjs/src/main/java/com/fongmi/quickjs/method/Network.java`
- `quickjs/src/main/java/com/fongmi/quickjs/utils/Module.java`

其中：

- `spider.js` 只接受 `export default class extends Spider`，不是任意对象；
- 内容方法由 `output()` 强制校验并 `JSON.stringify`；
- `liveContent` 必须返回字符串；
- `destroy()` 会先停止 danmaku，再调用源 `destroy`；
- 模块加载器支持 `http(s)`、`assets://`，`catvod` 归一化为 `assets://js/lib/catvod.js`；
- 网络请求由 Java `Net` + OkHttp 完成，支持 `timeout`、`callTimeout`、`buffer`、`redirect`、`params`、`cookie`、`postType`、`data/body`、`headers`、session、stream、WebSocket。

### 2. Python：Chaquopy + `runtime/loader.py`

FongMi Python 不是简单 `exec` 源码，而是：

1. `Loader` 启动 Chaquopy，拿到 `app` 模块；
2. `app.spider()` 创建 `Runtime`；
3. `runtime/loader.py` 给每个源生成唯一命名空间 `_tv_py_<uuid>`，把源和依赖放到独立目录；
4. 自定义 `MetaPathFinder` 处理 `import util`、相对导入、`getDependence()`、远程 `.py`；
5. `app.py` 负责方法分发和参数/返回值序列化；
6. `base/spider.py` 提供 `Spider` 基类；
7. `runtime/net.py` 提供 `NetAdapter/LocalAdapter/JsAdapter/DialogAdapter/StreamAdapter`；
8. `chaquo/Spider.java` 负责 Java 与 Python 之间的参数转换。

关键源码：

- `chaquo/src/main/python/app.py`
- `chaquo/src/main/python/runtime/loader.py`
- `chaquo/src/main/python/runtime/net.py`
- `chaquo/src/main/python/base/spider.py`
- `chaquo/src/main/java/com/fongmi/chaquo/Spider.java`

Python 侧同样有严格的类型边界：

- `encode_json()` 只接受 `dict/list`，其他类型直接抛 `TypeError`；
- Python 方法必须是同步的，返回 awaitable 会被拒绝；
- `detailContent` 收到的是原生 list，`categoryContent` 的 extend 是原生 dict；
- `net.req` 返回的 `content` 按 `buffer` 决定类型：0 文本、1 字节列表、2 base64、3 bytes；
- `LocalAdapter` 是持久化存储，不是内存字典；
- `net.session()` 返回独立 Cookie 会话；
- `JsAdapter.eval` 是真正执行 JS，不是空实现。

---

## 二、本项目当前结构

### JS

- `runner.mjs` 用 Node `vm` 创建上下文，不是 QuickJS；
- 用正则 `esmToCjs()` 把 ESM 改成 CJS；
- 每个站点一个常驻 Node 进程；
- `createHost()` 实现 `catvod:host` 的桌面子集；
- `lib/catvod.js`、`lib/net.js` 已从 FongMi 复制，API 形状基本一致。

### Python

- `PyRuntime` 在当前 Python 进程里加载源；
- `PyNet` 用 `urllib.request`，`PyLocal` 是内存字典，`PyJs` 直接抛“不支持”，`PyDialog` 返回默认值；
- `_SourceLocalFinder` 只做源目录 `.py` 文件的近似隔离；
- `base.spider` 仍保留旧项目 helper（`fetch/post/html/getCache`）。

---

## 三、边界契合度矩阵

下面是按“源真正会调用的边界”做的粗略评估，不是代码行数比例。

| 边界 | FongMi 契约 | 本项目 | 契合度 | 主要影响 |
|---|---|---|---|---|
| 入口识别 | `export default class extends Spider` / 旧式 `__jsEvalReturn` | 现代 class、default 对象、cat/drpy 都识别 | 高 | 比 FongMi 更宽松，通常不是阻碍 |
| 方法映射 | `homeContent/homeVideoContent/categoryContent/detailContent/searchContent/playerContent` | 已做别名映射 | 高 | 基本一致 |
| init/ext | 原始 extend；cat 风格由源自己处理 | cat 风格包成 `{stype,skey,ext}` | 中高 | 个别 cat 源对 ext 结构敏感 |
| 返回值校验 | 内容必须是对象/数组，live 必须是字符串 | 现代 JS 有基础校验；Python 过宽 | 中 | 错误类型可能被当成有效结果 |
| JS 模块加载 | QuickJS 原生 ESM，支持 http/assets/相对/远程 | 正则转 CJS，静态 import 预取，深度 3 | 中低 | `export *`、`import.meta`、顶层 await、动态 import 易失败 |
| JS host 网络 | OkHttp + `NetOptions` 全量 | 原生 fetch 的子集 | 中 | `buffer=1`、`params`、`callTimeout`、session 等不一致 |
| JS Cookie | 根 Net 默认不带 Cookie，`cookie:true` 或 session 才带 | 默认自动带 Cookie，session id 被忽略 | 低 | 登录态、跨请求污染、并发站点串 Cookie |
| JS cache/local | 持久化 + `ttl/stale/persist` | 进程内 Map，`persist` 忽略 | 低 | 二次运行、缓存型源行为不一致 |
| JS `js.eval` | 同宿主 JS 执行 | Node `vm` 执行，但上下文能力不完整 | 中 | 简单表达式可用，依赖宿主对象的脚本失败 |
| JS crypto | AES/DES/RSA 全量 | AES 仅 CBC 近似，DES/RSA 返回空 | 低 | 加密接口源直接失败 |
| JS stream/ws/wasm | 完整 | 明确 unsupported | 0 | 直播、代理、WASM 源不可用 |
| JS dialog/activity | 真实 UI/Activity | 返回 null/默认值 | 低 | 需要交互的源不可用；探针场景可接受 |
| Python 方法签名 | 原生 list/dict/字符串 | 已对齐 detail/category/search | 高 | 这部分做得较好 |
| Python 模块加载 | 唯一命名空间 + 完整 finder + 远程依赖 | 唯一模块名前缀 + 简易 finder | 中低 | 多站点 `import util`、包导入、远程依赖易冲突/失败 |
| Python Net | `NetAdapter` 全套 | `urllib` 子集 | 中低 | buffer/params/session/stream/二进制下载不一致 |
| Python local/cache | 持久化 Local + NetCache | 内存 Local + 内存 cache | 低 | 重启后状态丢失，缓存源重复请求 |
| Python `js.eval` | 真实 JS 执行 | 直接抛错 | 0 | 依赖 JS 解密的 Python 源不可用 |
| Python stream/ws | 完整 | 缺失 | 0 | 直播/流式代理源不可用 |
| Python dialog | 真实 DialogAdapter | 固定默认值 | 低 | 需要选择的源行为偏离 |
| 生命周期 | cancel/close/destroy 有序 | destroy 先调源再关运行时；超时靠 daemon | 中 | 卡死可控，但资源释放顺序不完全一致 |

---

## 四、最值得先补的差距

### P0-1：JS/Python 的 `buffer`、`params`、`callTimeout`、`redirect`

这是最容易造成“看起来能跑，实际返回错类型”的边界。

FongMi `NetOptions`：

- `buffer=0`：文本；
- `buffer=1`：字节数组；
- `buffer=2`：base64；
- `buffer=3`：bytes；
- `params`：查询参数；
- `callTimeout`：整个调用 deadline；
- `redirect`：是否跟随重定向；
- `timeout`：连接/读写超时。

本项目当前：

- JS `runner.mjs` 的 `fetchPromise()` 只处理 `buffer=2/3`，`buffer=1` 落到了文本分支；
- `params` 没有拼进 URL；
- `callTimeout` 没有作为总 deadline；
- `redirect` 只识别布尔 `false`；
- `PyNet.req()` 的 `buffer=3` 返回 list，`buffer=1` 返回文本，`session` 共享同一个 Cookie jar；
- `PyNet.download()` 把文本写进文件，不是二进制落盘。

建议抽出统一的 `NetOptions` 解释器，JS 和 Python 各自只负责传输，不再各自解释一套选项。

### P0-2：session/Cookie 语义

FongMi 的 `net.session()` 是**独立 Cookie/Cache 会话**，`host.req` 会带 `netId`；根 Net 默认不自动带 Cookie，只有 `cookie:true` 或 session 才带。

本项目当前：

- JS `host.session()` 固定返回 `1`，`host.req` 忽略 `netId`，所有请求共享同一个 hostname Cookie jar；
- Python `PyNet.session()` 返回 `self`，也是共享 jar。

后果：

- 同一站点并发登录/切换账号会串 Cookie；
- 需要“先登录再请求”的源可能因为旧 Cookie 被污染；
- 多站点同 hostname 时更明显。

建议：

- JS `session()` 返回递增 id，`req` 按 `netId` 路由到独立 cookie jar；
- Python `session()` 返回新的 `PyNet` 实例，复制必要的 UA/超时配置但不共享 jar；
- 根 `req` 默认不带 Cookie，显式 `cookie:true` 或 session 才带；若担心现有源回归，可先加配置开关，默认按 FongMi 语义。

### P0-3：持久化 `local` 与 `cache`

FongMi：

- `Local(siteKey)` 是持久化键值存储；
- `NetCache` 支持 `ttl/stale/persist`，`persist` 会落盘；
- `peek/clearCache` 操作的是同一个持久化 cache。

本项目：

- JS `createHost()` 的 `cache` 是 `new Map()`；
- Python `PyLocal` 是内存 dict，`PyNet._cache` 也是内存 dict；
- `persist` 参数没有实际作用。

这会让“首次请求写入缓存、二次运行直接读缓存”的源在探针里表现为重复请求、超时或状态漂移。

建议：

- 增加 `output/cache/spider_runtime/<siteKey>/local.json` 与 `net_cache.json`；
- 使用原子写（临时文件 + `os.replace`）；
- cache key 包含 siteKey、URL/method/options 摘要；
- `persist=false` 仅内存，`persist=true` 落盘；
- `clearCache` 同时清内存和磁盘。

### P0-4：Python `js.eval`

FongMi Python 的 `JsAdapter.eval()` 是真实执行 JS：

```python
def eval(self, source, options=None):
    ...
    return json.loads(self._native.eval(source, settings))
```

本项目 `PyJs.eval()` 直接抛：

```python
raise RuntimeError("桌面探针不支持嵌套 JS eval")
```

这会让大量 Python 源在 `init` 或 `playerContent` 阶段直接失败。建议增加一个**独立的 Node eval worker**：

- 复用 `runner.mjs` 的 RPC 协议，但增加 `method="eval"`；
- 每次 `PyJs` 持有一个常驻 Node 进程，传入 `siteKey`、上下文变量；
- 输入 JS 源码 + options，输出 JSON；
- 设置硬超时，超时杀进程；
- 与 `PyNet` 的 cookie/UA 共享同一份宿主状态。

这比在 Python 里模拟 JS 简单，也比每个调用起一次 Node 进程稳定。

### P0-5：Python Runtime 的模块隔离

FongMi `runtime/loader.py` 的核心不是“把源下载到临时文件”，而是：

- 每个源唯一命名空间；
- `MetaPathFinder` 管包、相对导入、`__init__.py`；
- `getDependence()` 在 `init` 前 `prepare`；
- 支持从源 URL 下载依赖；
- `close()` 清理 `sys.modules`、finder、临时目录。

本项目当前：

- `_SourceLocalFinder` 只处理源目录的 `.py`；
- `_predownload_deps()` 用正则扫 `getDependence()`，只抓引号里的 `.py`；
- 不处理包 `__init__.py`、嵌套相对导入、远程包；
- `load_spider()` 用 URL 的 MD5 缓存，源更新后可能读旧文件；
- `loadModule()` 仍走本地 `SourceFileLoader`，不是 runtime 的 `load_reference`。

建议直接对齐 `loader.py` 的模型，而不是继续在 `_SourceLocalFinder` 上打补丁。至少要做：

1. 每个 `PyRuntime` 一个唯一前缀；
2. `find_spec` 支持包和 `__init__.py`；
3. `prepare()` 在 `init()` 前执行；
4. 源文件按 `siteKey + api` 的哈希隔离，不跨版本复用；
5. `destroy()` 移除 `sys.modules`、finder、`sys.path` 和临时目录。

### P0-6：JS ESM 加载不要继续靠正则

当前 `esmToCjs()` 是正则转换，已经处理了常见 `import/export`，但仍有明显缺口：

- `export * from './x.js'`；
- `export * as ns from './x.js'`；
- `import.meta.url`；
- 顶层 `await`；
- 动态 `import()`；
- `import ... with { type: 'json' }`；
- 远程模块多层依赖；
- `assets://` 路径。

FongMi 的 `Module` 是 QuickJS 原生模块加载器，支持 `http(s)` 和 `assets://`。本项目继续在正则上叠规则，维护成本会越来越高。

建议分两层：

1. **现代 `export default class extends Spider` 源**走 Node `vm.SourceTextModule` + 自定义 linker；
2. 旧式 cat/drpy 源继续走现有 `esmToCjs` 兼容路径。

`SourceTextModule` 需要 `--experimental-vm-modules`，当前 `js_runtime.py` 启动参数已经有这个 flag，具备条件。

---

## 五、P1：流式、WebSocket、代理和加密

这些不是所有源都用到，但决定“高价值源”的上限。

### 1. stream/openStream/ws/connect

FongMi 有完整的：

- `stream`：把 HTTP 响应包装成可读流；
- `openStream`：流式读取；
- `ws`：WebSocket 请求；
- `connect`：长连接；
- `socketSend/socketClose`；
- `wasm`。

本项目当前是明确 unsupported。对探针来说，很多源的主流程不需要流；但直播源、代理源、WebSocket 源会直接失败。

建议优先级：

1. 先实现 `openStream` 的 HTTP 版本（`fetch` + `ReadableStream`），至少返回 `{code, headers, contentType, stream}`；
2. `stream` 的 body 包装；
3. `ws/connect` 用 `ws` npm 包，或明确返回 `unsupported` 且保持错误形状；
4. `wasm` 最后做，优先级最低。

### 2. `proxyUrl` / `proxy` / `localProxy`

FongMi 的 `proxyUrl()` 总是生成 `Proxy.getUrl(local)` 的代理地址，源实现 `proxy()` 后由宿主回调。

本项目 JS `host.proxyUrl()` 有一个捷径：

```js
if (typeof values.url === 'string' && values.url) return values.url;
```

这会让 `proxy()` 永远不会被调用，直接把原始 URL 返回给播放器。对探针可能“看起来能播”，但和 FongMi 的代理契约不一致。

建议：

- 不要在 `proxyUrl` 里返回原始 URL；
- 增加一个最小的本地 HTTP proxy 端点，或至少在探针里记录“proxy 未实现”，不要把原始 URL 当成代理结果；
- Python 侧同样处理 `proxyUrl` 和 `proxy` 返回值 `[code, mime, body, headers]`。

### 3. 加密/转码/HTML

FongMi 的 host 提供：

- `aesX/desX/rsaX`；
- `s2t/t2s`；
- `htmlQuery`；
- `joinUrl`；
- `md5X/sha256X/randomX`。

本项目：

- `aesX` 只支持 CBC 近似，密钥长度处理不严格；
- `desX/rsaX` 返回空字符串；
- `s2t/t2s` 是 identity；
- `htmlQuery` 在 JS host 返回 null；
- Python 侧没有这些 helper。

这类 API 一旦被源调用，失败通常不是“少一个功能”，而是整个 `init`/`playerContent` 直接异常。建议作为 P1 的第二批补齐，优先 `aesX` 的全模式、`desX`、`rsaX`、`htmlQuery`。

---

## 六、P2：生命周期和错误语义

FongMi 的调用边界有几个细节：

- `Invocation` 统一记录超时、网络、HTML、stream 指标；
- `destroy()` 先取消请求/关闭 host，再执行源 `destroy`；
- `close()` 会关闭 dialog、JS、Net；
- 取消后返回 `InterruptedIOException` / `CancellationException` 一类错误。

本项目：

- JS 超时直接杀 Node 进程，简单可靠，但状态会丢；
- Python 超时把 runtime 标记 broken，底层 daemon 线程继续跑；
- `destroy()` 先调源 `destroy`，再关运行时；如果源 `destroy` 卡住，会拖慢收尾；
- 错误字符串格式与 FongMi 不完全一致。

建议：

- 统一错误对象：`{code, error, content}`，不要有时抛异常、有时返回空字符串；
- `destroy()` 先设置 `closing` 标志，再调用源 `destroy`，最后释放资源；
- 对 `init` 失败执行 `close`，不要留下半初始化实例；
- 把超时原因区分为 `timeout/canceled/closed`，便于探针统计。

---

## 七、建议的落地顺序

### 第一阶段：契约对齐（不改引擎）

1. 建一份 `runtime_contract` 测试夹具，覆盖 JS/Python 两套：
   - 现代 class；
   - 旧式 `__jsEvalReturn`；
   - `buffer=0/1/2/3`；
   - `params`、`redirect`、`callTimeout`；
   - `session` Cookie；
   - `local/cache` 持久化；
   - `js.eval`；
   - `proxyUrl`；
   - `aesX`。
2. 先修 `NetOptions` 解释器和 `session`，这两项最容易造成“看似成功、实际错误”。
3. 修 Python `download` 二进制、`buffer=1`、`batch/map` 并发。
4. 修 `local/cache` 落盘。

### 第二阶段：加载器

5. JS 现代源切到 `vm.SourceTextModule`，旧源保留 CJS 回退。
6. Python 按 `runtime/loader.py` 重做命名空间/finder/依赖。
7. 删除 `_SourceLocalFinder` 的临时补丁式路径。

### 第三阶段：高价值 host 能力

8. Python `js.eval` 接 Node eval worker。
9. `stream/openStream`、`ws/connect`。
10. `desX/rsaX/htmlQuery/s2t/t2s`。
11. `proxy/localProxy`。

### 第四阶段：收尾

12. 统一错误/取消/关闭语义。
13. 用真实站点做 A/B：同一批源分别在 FongMi 和本项目跑，比较失败阶段，而不是只比较最终 `ok` 数量。

---

## 八、验收标准

不要只看“通过率”，至少记录以下字段：

- `load_ok`：模块能否加载；
- `init_ok`：`init` 是否成功；
- `home_ok`、`detail_ok`、`search_ok`、`play_ok`；
- `host_calls`：调用了哪些 host 能力；
- `unsupported`：是否因为 stream/ws/dialog/js.eval 失败；
- `error_stage`：失败发生在加载、init、网络、解析还是输出序列化；
- `fallback`：是否用了 CJS/正则/默认值等兼容回退。

建议先做 20 个夹具源，再上真实源。只要夹具覆盖了边界，真实源的失败就能归因，而不是继续靠日志猜。

---

## 九、一句话建议

**优先把 `net + session + cache/local + js.eval + module loader` 做成和 FongMi 同一套契约；不要先做 UI/dialog，也不要把所有源都强行迁到 QuickJS。** 这五项决定大多数源能否启动；stream/ws/wasm 只是高价值子集的上限。

参考源码：

- [QuickJS Spider](https://raw.githubusercontent.com/FongMi/TV/fongmi/quickjs/src/main/java/com/fongmi/quickjs/crawler/Spider.java)
- [QuickJS spider.js](https://raw.githubusercontent.com/FongMi/TV/fongmi/quickjs/src/main/assets/js/lib/spider.js)
- [QuickJS Global](https://raw.githubusercontent.com/FongMi/TV/fongmi/quickjs/src/main/java/com/fongmi/quickjs/method/Global.java)
- [QuickJS Network](https://raw.githubusercontent.com/FongMi/TV/fongmi/quickjs/src/main/java/com/fongmi/quickjs/method/Network.java)
- [QuickJS Module](https://raw.githubusercontent.com/FongMi/TV/fongmi/quickjs/src/main/java/com/fongmi/quickjs/utils/Module.java)
- [CatVod NetOptions](https://raw.githubusercontent.com/FongMi/TV/fongmi/catvod/src/main/java/com/github/catvod/net/NetOptions.java)
- [Python app.py](https://raw.githubusercontent.com/FongMi/TV/fongmi/chaquo/src/main/python/app.py)
- [Python loader.py](https://raw.githubusercontent.com/FongMi/TV/fongmi/chaquo/src/main/python/runtime/loader.py)
- [Python net.py](https://raw.githubusercontent.com/FongMi/TV/fongmi/chaquo/src/main/python/runtime/net.py)
- [Python base/spider.py](https://raw.githubusercontent.com/FongMi/TV/fongmi/chaquo/src/main/python/base/spider.py)
