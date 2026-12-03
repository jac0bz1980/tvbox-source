# FongMi 运行时边界兼容落地（第十九批）：9978 真代理、openStream 真流式、ws/connect 与 Cookie 属性

## 1. 本批目标

继续把桌面探针从“JS/Python API 名义存在”推进到“FongMi/TV 源实际调用时能跑通”。本批只处理四类此前明确缺失的边界：

1. `http://127.0.0.1:9978/proxy` 只有 URL 生成、没有真实服务；
2. `openStream` 仍是整包读取后切片，不是真流式；
3. `ws` / `connect` 在 host 端直接抛 `RuntimeUnsupportedError`；
4. Cookie 只保存 `name -> value`，没有 `Path` / `Secure` / `HttpOnly` / `SameSite`。

## 2. 改动清单

### 2.1 openStream 真流式

- JS `runner.mjs`：`fetchPromise` 增加 `__stream===true` 分支，只返回 `Response` 与状态/头，不执行 `arrayBuffer()`；`host.openStream` 保存 `response.body.getReader()`，`streamRead` 按网络 chunk 累积到请求大小，EOF 返回 `null`；`streamClose` 调 `reader.cancel()`。
- JS 全局 `net` 补齐 `openStream/ws/connect/stream/streamBody`，避免源直接调用 `net.openStream` 时 `TypeError`。
- Python `py_base.py`：`PyStream` 支持包装底层 `HTTPResponse`，`read(size)` 直接 `response.read(size)`；`PyNet.openStream` 用 `urllib` 打开响应后交给 `PyStream`，不再走 `req(buffer=3)`。

验证：本地 chunked 慢速服务每 150ms 发 8 字节，JS 与 Python 的连续三次 `read(8)` 均耗时约 150ms，返回 8/8/8 字节，确认不是整包缓冲。

### 2.2 ws / connect

- JS：`host.connect` 使用 Node 22 全局 `WebSocket` 建立真实连接，支持 `open/message/close/error`、`binaryType='arraybuffer'`、连接中发送队列；`socketSend` 支持 text/bytes；`host.ws` 返回带 `send/close/cancel/on/addEventListener` 的 socket；`net.connect(url, opts, cb)` 兼容回调拿到 `(socket,event)`。
- Python：新增最小 RFC6455 客户端 `PySocket`，支持 ws/wss 握手、文本/二进制帧、ping/pong、close；`PyNet.ws` 同步返回 socket，`PyNet.connect(url, opts, cb)` 先回调 `open`，再由后台线程投递 `message/close/error`。

验证：
- JS 源 `net.connect` 打开后 `send('ping')`，收到 `"ping"`，约 31ms。
- Python `net.ws` 同步收发 `"ping"`；`net.connect` 回调序列为 `open -> message`。

### 2.3 Cookie 属性

- JS cookie jar 由 `name -> string` 改为 `name -> {value,path,secure,httpOnly,sameSite,expires}`；`cookieHeader` 按请求 path 匹配、仅 https 发送 `Secure`、跳过过期；`absorbCookies` 解析 `Path/Secure/HttpOnly/SameSite/Max-Age/Expires`；删除只删同名同路径项；`__setCookie` 支持带属性的 `Set-Cookie` 风格字符串。
- Python 同步为属性字典，`_cookie_header` 按 path/secure/expires 过滤，`_absorb_cookies`/`setCookie` 解析属性，并兼容旧 `cookies.json`。

验证：`sid=1; Path=/a; Secure; HttpOnly; SameSite=Lax` 在 `https://example.com/a/x` 返回 `sid=1`，在 `http://.../a/x` 返回空，在 `/other/x` 不返回；`other=2; Path=/other` 只在 `/other/x` 返回。

### 2.4 真实 9978 /proxy 服务

新增 `script/utils/local_proxy.py`：

- `ThreadingHTTPServer` 监听 `127.0.0.1:9978`；端口被占用时回退随机端口，并写 `SD_PROXY_BASE`；
- `/proxy?url=`：直接转发内层地址，透传 `header/headers/cookie`，保留状态码/Content-Type/响应头；转发 body 改为 64KB 分块流式写回，不再整包读入内存；
- `/proxy` 无 `url`：按 `siteKey` 调注册的 resolver（源运行时 `proxy(params)`），把 FongMi 的 `[status, contentType, body]` / `{code,headers,content}` 写回；`body` 为 `list[int]` 时转 bytes；
- 服务端响应统一 `Connection: close`，避免 `requests(stream=True)` 提前关闭时产生 `ConnectionResetError` 噪声。

接入：

- `script/main.py` 启动时 `local_proxy.ensure_started()`；
- `pipeline.py` 创建运行时后 `ensure_started()` 并 `register_resolver(site.key, ...)`，探测结束 `unregister_resolver` 防止同 key 旧 runtime；
- `JsRuntime.proxy()` 新增 `proxy(params)` 调用；`py_base.proxyUrl` 使用 `SD_PROXY_BASE`；`runner.mjs` 的 `PROXY_BASE` 改为可环境覆盖；
- `_verify_play` 对“本地 proxy 无内层 url”不再直接 skipped：先确保服务启动，请求本地 proxy，状态 200 且 Content-Type 属于 `video/audio/mpegurl/octet-stream/mp2t/dash+xml` 时记 `play=ok` + `play_mode=proxy`；否则保持 skipped。

验证：
- `url=` 直转发返回 `200 / X-Upstream: yes / inner-body`；
- resolver 返回 `200 video/mp4 / proxy-body`；
- JS `proxyUrl + proxy(params)` 端到端返回 `200 video/mp4` 且 body 为 `b'\x01\x02\x03\x04'`；
- `_verify_play` 对本地 proxy 返回 `ok=True`。

## 3. 全量回归（r10 / r11）

命令：

```powershell
Set-Location 'E:\Download\Project\tvbox-source'
python -u -m script.main --mode once
```

r10 验证四项主改动：`output/regression-20261203-155-r10.log`，总耗时 **883.7s**，退出码 0。

- Filter 后：`cms=72, csp=978, lives=161, parses=155`。
- ScriptProbe：输入 742，输出 742；`A=386 B=56 C=75 D=224`，可用 386；fresh 真测活 378。
- Parse：155 输入，保留 62；`alive=2 unverified=57 blocked=3 dead=93`。
- Live：161 输入，保留 130；可用 115、本地代理 15、失效 28、非法 3。
- Video：输入 779，测速 21，流畅 3；`ok=3 failed=12 below_threshold=6`。
- 4K：探测 30，确认 2；`ok=2 insufficient_sample=18 label_only=1 none=9`。
- 导出：`full.json 2627/74/62/130`、`tvbox.json 359/41/50/0`、`clean.json 267/57/50/0`、`partial.json 318/57/50/0`、`cms.json 0/18/50/0`、`py.json 256/0/50/0`、`js.json 11/0/50/0`、`4k.json 23/0/50/0`、`tiny.json 34/0/50/0`。
- 运行时错误：`RuntimeUnsupported=0`、`RuntimeContractError=0`、`serialization=0`、`AttributeError=0`、`写锁失败=0`；`KeyError=2`（源 init 自身）、`SyntaxError=4`（源文件自身）、`timeout>50s=3`。

r10 暴露一个代理服务噪声：`_verify_play` 用 `requests(stream=True)` 提前关闭时，旧 handler 在 keep-alive 下一次 `readline` 触发 `ConnectionResetError` traceback。最终代码已改为服务端 `Connection: close` + 写回异常吞掉。

r11 用最终代码复验：`output/regression-20261203-155-r11.log`，总耗时 **906.2s**，退出码 0。

- Filter 后：`cms=71, csp=975, lives=161, parses=155`。
- ScriptProbe：输入 645，输出 645；`A=284 B=55 C=71 D=234`，可用 284；缓存复用 380。
- Parse：155 输入，保留 63；`alive=2 unverified=58 blocked=3 dead=92`。
- Live：161 输入，保留 135；可用 120、本地代理 15、失效 23、非法 3。
- Video：输入 682，测速 20，流畅 1；`ok=1 failed=12 below_threshold=7`。
- 4K：探测 30，确认 3；`ok=3 insufficient_sample=21 label_only=1 none=5`。
- 导出：`full.json 2541/76/63/135`、`tvbox.json 339/42/50/0`、`clean.json 267/57/50/0`、`partial.json 314/57/50/0`、`cms.json 0/22/50/0`、`py.json 256/0/50/0`、`js.json 11/0/50/0`、`4k.json 24/0/50/0`、`tiny.json 34/1/50/0`。
- 运行时错误：`RuntimeUnsupported=0`、`RuntimeContractError=0`、`serialization=0`、`AttributeError=0`、`Traceback=0`、`Exception occurred during processing of request=0`、`ConnectionResetError=0`、`写锁失败=0`；`KeyError=2`（源 init 自身）。

r10 与 r11 的 csp 输入、缓存状态和网络状态不同（975/978，fresh 378 vs 缓存复用 380），A/B/C/D 与导出数量只作方向性参考，不作严格 A/B。

## 4. 已知边界

- `host.streamBody` 仍抛 `RuntimeUnsupported`；`stream` 已用 `openStream` 等价实现。
- Python `openStream` 目前只支持 GET，不支持 method/body；FongMi 是否允许 POST 未核实。
- `local_proxy` resolver 没有独立超时/熔断，只有 runtime 自身 call timeout；长时间阻塞会占用 HTTP 服务线程。
- `_verify_play` 只看状态码与 Content-Type，不读取 body，也不处理 302 Location；`text/plain` 但实际是 m3u8 的代理响应仍可能被判 skipped。
- Cookie 仍按 name 存一个 entry，同名不同 Path 的 cookie 会互相覆盖；`SameSite=None`、`__Host-`/`__Secure-` 前缀未做特殊语义。
- Python `ws/connect` 回调在线程中执行，回调抛异常会被吞掉；生产源若依赖回调返回值需自行处理。

## 5. 结论

四项能力已从“API 占位”推进到可运行：JS/Python 真流式、JS/Python WebSocket、带属性 Cookie、真实 9978 proxy 与源 `proxy(params)` 端到端。r10 全量回归通过，r11 最终代码复验没有 `RuntimeUnsupported/RuntimeContractError`，也没有代理服务的 `ConnectionResetError`/request traceback。
