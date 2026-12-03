# FongMi 运行时边界兼容落地：第五批（二进制响应身份）

## 背景

第四批收敛了请求体。第五批处理响应侧的 `buffer` 语义：FongMi 的 `buffer=3` 返回的是 `ArrayBuffer`，不是普通数组。真实源经常写 `content.byteLength` 或 `new Uint8Array(content)`，普通数组在这里会直接拿到 `undefined` 或抛错，导致测活误判。

## 本批改动

### JS `runner.mjs`

`responseContent()` 现在严格按 FongMi `Connect.content()` 分派：

- `buffer=0`：文本，按 `options.charset` 解码。
- `buffer=1`：字节数组，`Array.from(buf)`，可索引、可 `length`。
- `buffer=2`：base64 字符串。
- `buffer=3`：真正的 `ArrayBuffer`，由 `buf.buffer.slice(byteOffset, byteOffset + byteLength)` 生成；`content.byteLength` 和 `new Uint8Array(content)` 均可用。
- `buffer` 非整数或不在 `0..3` 时抛 `Buffer must be an integer from 0 to 3`，与 `NetOptions.getBuffer()` 一致，不再静默返回文本。

### Python `py_base.py`

`PyNet.req` 增加同样的 `buffer` 校验：

- 非整数、布尔值、越界值返回 `{code:0, error:"ValueError: Buffer must be an integer from 0 to 3"}`。
- `buffer=1` 仍返回 `list[int]`，`buffer=2` 返回 base64 字符串，`buffer=3` 返回 `bytes`，与 FongMi Python `NetAdapter._parts()` 的行为一致。

## 验证

- `node --check runner.mjs` 通过。
- `python -m compileall -q script` 通过。
- JS 真 ESM 源对本地返回 `00 01 02 ff` 的端点测试：
  - `buffer=1` -> `b1:arr:4`；
  - `buffer=2` -> `AAEC/w==`；
  - `buffer=3` -> `b3:ab:4:255`，即 `ArrayBuffer`、`byteLength=4`、末字节 255。
- Python `buffer=4` -> `ValueError: Buffer must be an integer from 0 to 3`。

## 限制

- JS 同步桥仍不能传 `ArrayBuffer`，同步 `buffer=3` 会走 JSON 序列化后丢失类型；这类源必须走异步 `req`。异步路径已覆盖。
- 未跑 155 条真实源全量回归；本批只验证了本地二进制端点。
