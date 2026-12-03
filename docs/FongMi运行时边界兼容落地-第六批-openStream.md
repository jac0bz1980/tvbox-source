# FongMi 运行时边界兼容落地：第六批（openStream 分块读取）

## 背景

现代源除了 `req`，还会用 `net.openStream()` 分块读取图片、m3u8、二进制片段。此前 JS 和 Python 都把 `openStream` 标成“不支持”，源一旦走到这里就直接失败；这类失败容易被误判成站点不可用。

## 本批改动

### JS `runner.mjs`

- `fetchPromise` 增加内部 `__raw` 模式：不做文本/JSON 解码，直接返回 `buffer`、`contentType` 和响应头。
- `host.openStream(url, options)` 现在可用：
  - 复用现有 `fetchPromise`，因此超时、`callTimeout`、`redirect`、Cookie、`params`、代理环境变量等行为与普通请求一致；
  - 返回 `{code, headers, contentType, token}`；
  - `host.streamRead(token, size)` 按 `1..1048576` 返回 `ArrayBuffer` 块，读完返回 `null`；
  - `host.streamClose(token)` 释放 token，重复关闭返回 `false`；
  - token 关闭后再读抛 `Stream reader is closed`。
- `net.js` 原有的 `openStream` 包装无需改动，源的 `read(size)`、`close()`、`contentType` 语义直接生效。
- `stream` / `streamBody` 仍明确返回不支持：它们需要宿主真实代理或上传通道，不能伪装成可用。

### Python `py_base.py`

- 新增 `PyStream`：保存 `code`、`headers`、`contentType`，提供 `read(size=65536)`、`close()` 和上下文管理器。
- 新增 `PyNet.openStream(url, options)`：内部用 `req(..., buffer=3)` 取原始 `bytes`，再按块返回。
- 空响应、关闭后读取、非法块大小分别返回 `None`、抛 `Stream reader is closed`、`Chunk size must be 1..1048576 bytes`，与 JS 端一致。

## 验证

- `node --check runner.mjs` 通过。
- `python -m compileall -q script` 通过。
- JS 真 ESM 源对 `00 01 02 ff` 端点测试：
  - `openStream` + `read(2)` 循环得到 `0,1,2,255`；
  - 第二次 `read(4)` 返回 `ArrayBuffer`，`byteLength=4`；
  - `close()` 后 token 释放。
- Python `PyNet.openStream` 对同一端点：
  - `code=200`、`contentType=application/octet-stream`；
  - 两次 `read(2)` 后拼接得到 `b'\x00\x01\x02\xff'`；
  - `close()` 正常释放。

## 限制

- 两端都是“先读完整个响应，再按块返回”，不是网络级流式读取；对大文件会占用内存，也没有真正的背压。对探针场景足够，但不能当成播放器的流式代理。
- JS 端 `stream` / 上传型 `streamBody` 仍未实现；真正的 proxy 服务、`9978` 端口和播放器接管不在本批范围。
- 未跑 155 条真实源全量回归；本批只验证了本地二进制端点和分块 API。
