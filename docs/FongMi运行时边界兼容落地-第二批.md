# FongMi 运行时边界兼容落地（第二批）

> 衔接：`docs/FongMi运行时边界兼容落地-第一批.md`
>
> 本批继续收口 P1 中“跨进程状态”和“错误形态”问题，并把上一轮未覆盖的根 Cookie 持久化补上。

## 1. 改动清单

| 文件 | 改动 |
|---|---|
| `script/vendor/node_runner/runner.mjs` | `PersistentCache` 增加 `persisted` 集合，`net_cache.json` 只写 `persist=true` 的 key；根 Cookie 按 siteKey 持久化到 `cookies.json`；`syncCurl` 失败也走 `netErrorText` 归一化 |
| `script/vendor/spider_doctor/runtimes/py_base.py` | `PyNet` 根 Cookie 按 siteKey 持久化到 `cookies.json`；新增 `_net_error_text()` 归一化超时/TLS/DNS；GET/HEAD 强制不发送 body |
| `script/vendor/spider_doctor/runtimes/py_runtime.py` | `destroy()` 对没有 `destroy` 方法的裸 Spider 类做 `getattr(..., None)` 保护；`load_reference` 加载到源目录外的模块登记并在 `_remove_meta` 清理 |

## 2. 关键语义

### JS NetCache 持久化边界

上一批只修了 `ttl=0` 绕过缓存，但 `PersistentCache.save()` 仍会把所有内存条目写进 `net_cache.json`，导致 `persist=false` 的临时值在进程重启后又“复活”。本批增加：

- 文件加载时把所有已有 key 记为 persisted；
- `set(key, value, persist)` 时，`persist=true` 加入集合，`false` 从集合移除；
- `save()` 只序列化 persisted 集合中的 key；
- `delete/clear` 同步清理集合。

这与 FongMi `NetCache` 的持久层边界一致：内存缓存可以有，落盘只保存显式持久化的条目。

### 根 Cookie

- JS：`makeBridges(siteKey)` 启动时从 `cookies.json` 还原 root jar；根请求收到 `Set-Cookie` 或 `host.setCookie` 后原子写回。session Cookie 仍在 `sessions` 内存中，不落盘。
- Python：`PyNet(site_key)` 的根实例从 `cookies.json` 还原 `_cookies`；`_absorb_cookies` / `setCookie` 只在有变化时写回。session 子实例 `parent != None` 独立 Cookie jar，不继承根 Cookie，也不写盘（对齐 FongMi `SessionCookies`）。

这样 runner/PyRuntime 重启后，登录或挑战拿到的根 Cookie 不会丢；session 生命周期仍按 FongMi 的短生命周期处理。

### 错误形态

- JS `syncCurl` 的 `spawnSync` 失败、子进程异常、解析异常统一走 `netErrorText`，不再把 `ETIMEDOUT` / `ENOTFOUND` 原样透给源。
- Python `PyNet.req` / `download` 的非 HTTP 异常统一为 `_net_error_text`：
  - `TimeoutError: Timed out`
  - `SSLError: TLS verification failed`
  - `URLError: Host resolution failed`

HTTP 4xx/5xx 仍保留 `HTTPError` 的 code/content，不把状态码错误误判成网络错误。

### Python destroy

`PyRuntime.destroy()` 现在：

```python
destroy = getattr(self.spider, "destroy", None)
if not self._broken and callable(destroy):
    self._call("destroy", destroy)
```

裸 `Spider` 类没有继承 base 的 `destroy` 时，不会再抛 `AttributeError`；`_remove_meta` 仍会清理命名空间。

## 3. 验证结果

已执行：

```powershell
python -m compileall -q E:\Download\Project\tvbox-source\script
node --check E:\Download\Project\tvbox-source\script\vendor\node_runner\runner.mjs
```

均通过。

定向测试：

- JS 根 Cookie：第一次 `host.setCookie('https://example.com/','a=1; b=2')`，runner 关闭后重启，第二次 `host.getCookie(...)` 返回 `a=1; b=2`；`cookies.json` 内容为 `{"example.com":{"a":"1","b":"2"}}`。
- JS 持久缓存：`persist=true` 的 `p` 写入 `net_cache.json`，`persist=false` 的 `q` 不写入；文件内容只含 `p`。
- Python 根 Cookie：`PyNet('py-cookie').setCookie(...)` 后，新实例读取到相同 Cookie。
- Python session Cookie：根实例注入 `root=1`，`session()` 初始为空；子 session `setCookie('child=2')` 后只读到 `child=2`，根实例仍只有 `root=1`。
- Python 错误归一化：`socket.timeout('timed out')` -> `TimeoutError: Timed out`；含 `certificate verify failed` -> 含 `TLS`；含 `getaddrinfo` -> 含 `Host resolution failed`。
- Python `download`：补上 `redirect` 控制与响应 Cookie 吸收，且自动创建目标文件父目录。
- Python 裸 Spider：`PyRuntime(...).destroy()` 不再因缺少 `destroy` 抛 `AttributeError`。

## 4. 仍未覆盖

- JS 真 ESM 已接入“`import {Spider} from 'catvod'` + `export default`”的现代源；官方 `spider.js` 的完整 `attach`/dialog scope 仍未完全复刻，drpy/旧源仍走 `esmToCjs` + CJS。
- `postType=form-data`、`data/body` 完整互斥规则。
- `buffer=1/3` 的 `ByteArray/Binary` 类型身份（当前 JS 仍是普通数组）。
- `proxy` 真实端点、`stream/openStream`、`ws/connect`、`danmaku`、`dialog/openWeb/wasm/rsaX` 完整实现。
- 155 条真实源全量回归与真实站点 `--mode once` 回归。

## 5. 风险提示

- `cookies.json` 会保存站点 Cookie，属于本地测活状态；如果同一目录被多个站点复用，已按 siteKey 子目录隔离，不会互相覆盖。
- 根 Cookie 现在跨 runner 重启复用；如果某站点要求每次进程启动都从匿名态开始，需要显式清理对应 siteKey 的 `cookies.json`。
- `syncCurl` 的错误归一化只改错误文本，不改变 HTTP 状态码；对依赖原始 errno 文本做特殊判断的源，可能需要额外兼容。
