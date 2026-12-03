# FongMi 运行时边界兼容落地：第四批（请求体语义）

## 背景

前三批已经收敛 session/cache/Cookie、错误形态和真 ESM。第四批补齐 `NetOptions.body/data/postType` 与 `NetRequest` 的请求体校验，避免“看起来能跑、但 FongMi 会直接拒绝”的源在探针里被误判为可用。

## 本批改动

### JS `runner.mjs`

`buildBody(options, sync, headers)` 重写为 FongMi `NetRequest` 的语义：

- `data` 与 `body` 同时存在直接报错 `data and body are mutually exclusive`，不再让 `body` 静默覆盖 `data`。
- 方法白名单：`GET/HEAD/POST/PUT/PATCH/DELETE/OPTIONS`，`HEADER` 归一化为 `HEAD`；其他方法报 `Unsupported method`。
- `GET/HEAD` 带 `data` 或 `body` 报 `Method ... does not accept a body`。
- `postType` 只接受 `json/form/form-data`，其他值报 `Unsupported postType`。
- `body` 是 raw body：
  - 字符串原样发送；
  - 数组按 `0..255` 整数转 `Uint8Array`，越界或非整数报 `Raw body bytes must be integers from 0 to 255`；
  - 对象报 `Raw body must be text or bytes`；
  - 必须显式提供 `Content-Type`，否则报 `Raw body requires Content-Type`。
- `data`：
  - `json` 允许对象或数组，`JSON.stringify`；
  - `form` 只允许对象，输出 `application/x-www-form-urlencoded`；
  - `form-data` 只允许对象，使用原生 `FormData`，由 `fetch` 生成 boundary；调用方手写的 `Content-Type` 会被删除，避免 boundary 丢失；
  - `form`/`form-data` 传数组或标量报 `Form data must be an object`。
- 自动 `Content-Type`：
  - `json` -> `application/json; charset=utf-8`；
  - `form` -> `application/x-www-form-urlencoded; charset=utf-8`；
  - `form-data` -> 交给 `fetch` 自动生成 `multipart/form-data; boundary=...`。
- `syncCurl` 复用同一套校验：`form-data` 和 raw bytes 明确返回 `form-data requires async request` / `raw bytes require async request`，不再把无法序列化的 body 塞进 JSON 子进程。

### Python `py_base.py`

`PyNet.req` 对齐同一套规则：

- `data`/`body` 互斥、方法白名单、`GET/HEAD` 拒绝 body、`postType` 白名单。
- raw `body` 支持 `str`、`bytes`、`bytearray`、`list[int]`（0..255），且必须显式 `Content-Type`。
- `data` 的 `json` 支持对象/数组；`form` 只接受对象并 `urlencode`；`form-data` 只接受对象，使用新增 `_multipart_body()` 生成真实 multipart 字节和 boundary。
- 自动补 `Content-Type`：`json`、`form`、`form-data` 分别设置对应类型；`form-data` 使用本次生成的 boundary。
- 校验失败返回 `{code: 0, content: "", error: "ValueError: ..."}`，与 FongMi `Connect.error` 的错误形态一致，不再抛到 Python 调用栈外。

## 为什么这样改

此前 `body` 会静默覆盖 `data`，`postType` 未知值会退化成 JSON，`form-data` 实际发的是 JSON。这些差异不会让源在本地立刻报错，却会让测活结果偏离 FongMi：

- 真正依赖 `form` 登录的源，FongMi 发的是表单，我们发 JSON，服务器返回的 Cookie/跳转不同；
- 真正依赖 `multipart` 上传的源，FongMi 有 boundary，我们没有，服务端直接 400；
- 源里同时写 `data` 和 `body` 时，FongMi 抛错，我们却“成功”请求，测活误判为可用。

## 验证

- `node --check runner.mjs` 通过。
- `python -m compileall -q script` 通过。
- JS 真 ESM 源定向测试：
  - `postType=form` 服务端收到 `application/x-www-form-urlencoded; charset=utf-8|a=1`；
  - `postType=form-data` 收到 `multipart/form-data; boundary=----formdata-undici-...`，body 内含 `name="b"`；
  - `data`+`body` 同时出现返回错误，不再发请求。
- Python `PyNet.req` 定向测试：
  - `form` 收到 `application/x-www-form-urlencoded; charset=utf-8|a=1`；
  - `form-data` 收到 `multipart/form-data; boundary=----sdform...`；
  - `data`+`body` 返回 `ValueError: data and body are mutually exclusive`；
  - raw body 缺 `Content-Type` 返回 `ValueError: Raw body requires Content-Type`；
  - raw `[1,2,255]` 以 `application/octet-stream` 发出，服务端收到 `\x01\x02\xff`。

## 限制与风险

- JS 同步桥仍不支持 `form-data` 和 raw bytes：同步子进程只能 JSON 传输，这两类 body 已明确报错，不再静默降级。异步 `req` 不受影响。
- Python `form-data` 目前只支持字符串字段，和 FongMi `NetOptions.toMap()` 对值的字符串化一致；文件上传仍不支持。
- 严格校验会让少数“本地能跑、FongMi 也会失败”的源从“可用”变为“失败”。这是有意的：测活应贴近真实运行时，而不是比 FongMi 更宽容。
- 未跑 155 条真实源全量回归；本批只验证了本地构造的 form、form-data、raw bytes 和错误分支。
