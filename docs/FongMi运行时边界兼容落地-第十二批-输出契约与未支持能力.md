# FongMi 运行时边界兼容落地 — 第十二批：输出契约、未支持能力与加密修正

本轮回到本地 Windows 项目 `E:\Download\Project\tvbox-source`，按《FongMi 运行时边界深度对比与对齐路线》的 P0 先做三件事：

1. 把 JS/Python 的输出契约收紧到 FongMi 的 `encode_json` / `boolean_result` 语义；
2. 把桌面明确不支持的能力（WebSocket、原生流、UI、wasm、嵌套 eval）从“普通异常/静默假值”改成可识别的 `RuntimeUnsupported`；
3. 修正 AES/DES 与 `randomX` 的实际实现偏差，避免“算法能跑但结果不对”。

## 1. JS 输出契约

`runner.mjs::callFn.normalize()` 现在在 `MODERN` 分支下：

- `isVideo` / `manualCheck` 必须返回布尔值；`1/0`、字符串、对象都判 `TypeError`；
- `live` 允许 `null`、字符串、对象或数组，不再只接受字符串；
- `home/homeVod/category/detail/search/play/action` 必须返回对象或数组，`null`、字符串、标量都判 `TypeError`；
- `sniffer/proxy/destroy` 仍保持原有自定义返回，不套官方契约。

这与 FongMi `quickjs/assets/js/lib/spider.js` 的 `output()` 检查一致；错误会以 `TypeError: ...` 从 RPC 返回，`checker` 记该步骤失败，而不是把非法返回静默解析成空列表。

## 2. 未支持能力显式化

`runner.mjs` 新增 `RuntimeUnsupportedError`，用于桌面探针不具备、但 FongMi 端存在的能力：

- `host.connect()` 以前返回 `0` 且永不回调，现在抛 `RuntimeUnsupportedError: websocket connect is not supported...`；
- `host.ws()`、`host.socketSend()`、`host.socketClose()`、`host.stream()`、`host.streamBody()`、`host.dialog()`、`host.eval()`（无嵌套上下文时）、`host.wasm.load()` 同样抛 `RuntimeUnsupportedError`；
- `host.openWeb()` 仍返回 `false`（FongMi 桌面端本来也可能返回 false，不作为异常）。

Python 侧 `py_base.py` 新增 `RuntimeUnsupportedError`，并补了：

- `PyNet.stream(source)`：URL 源转 `openStream()`；非 URL 源明确报不支持，不再静默返回错误对象；
- `PyNet.ws()`、`PyNet.connect()`：明确报不支持。

这样 WebSocket/UI 类源不会再因为“调用了不存在的能力”被当作站点死亡，而是由上层记 `skipped`。

## 3. 探针错误分类

`checker.py` 新增 `runtime_skip_reason(err)`：

- 错误文本包含 `RuntimeUnsupported` 或 `RuntimeTimeout` → 返回非空原因；
- `check_home` 在 home 和 homeVideo 都失败时，如果属于上述错误，返回 `skipped`；
- `check_category` / `check_detail` / `check_play` / `check_search` 遇到上述错误也返回 `skipped`，不再记 `false`。

`score.normalize_steps()` 本来就把 `skipped` 映射为 `STATE_NT`（未测），因此这类源不会因为“桌面不支持”被扣成死亡；`RuntimeContractError` 不在此列，仍然按源输出不合法记失败。

## 4. Python 输出契约

`py_runtime.py::_call()` 在序列化前调用 `_check_result_contract()`：

- `homeContent/homeVideoContent/categoryContent/detailContent/searchContent/playerContent/action`：只接受 `dict`/`list`；
- `liveContent`：接受 `str`/`dict`/`list`；
- `isVideoFormat/manualVideoCheck`：只接受 `bool`；
- 其他标签（`init`、`proxy`、`destroy` 等）不套该契约。

非法返回抛 `RuntimeContractError`（包在 `TypeError` 里返回），不再用 `json.dumps(标量)` 伪装成合法 JSON，也不会让 `checker.parse_result()` 静默返回 `{}`。

## 5. AES/DES/randomX 修正

`runner.mjs` 两套 host（`makeBridges` 与 `createHost`）统一修正：

- `aesX`：FongMi `Crypto.aes` 会把 key 补齐/截断到 `AES_BLOCK_SIZE=16`，所以固定使用 `aes-128-cbc`；mode 含 `ecb`/`ctr` 时切到 `aes-128-ecb`/`aes-128-ctr`；mode 含 `NoPadding` 时关闭 Node 自动补位。旧实现按 mode 里的 `256/192` 选 `aes-256/192-cbc`，但只给 16 字节 key，Node 直接抛 key 长度错误并返回空串。
- `desX`：FongMi `Crypto.des` 是 `DESede`（3DES），旧实现是单 DES-CBC。现在 key 整理为 24 字节（8 字节重复三次、16 字节补前 8 字节、24 字节截断），使用 `des-ede3-cbc`。
- `randomX`：上限从 64 放宽到 1024，对齐 FongMi `random` 的允许范围。

## 6. 验证结果

已执行：

```text
node --check script\vendor\node_runner\runner.mjs                 # 通过
python -m compileall -q py_base.py py_runtime.py checker.py        # 通过
```

定向测试：

```text
homeContent dict/list -> PASS
homeContent str       -> RuntimeContractError
liveContent str/dict  -> PASS
isVideoFormat bool    -> PASS
isVideoFormat 1       -> RuntimeContractError
runtime_skip_reason("RuntimeUnsupportedError: dialog ...") -> True
runtime_skip_reason("RuntimeTimeout: homeContent ...")      -> True
runtime_skip_reason("RuntimeContractError: ...")             -> False
check_category / check_detail / check_play 的 RuntimeUnsupported/RuntimeTimeout -> skipped=True
check_home(home+video 都超时) -> skipped="RuntimeTimeout: home"
```

JS runner 端到端（现代 ESM 源）：

```text
init -> style=esm-default
home -> aes_roundtrip="hello-aes", des_roundtrip="hello-des"
homeContent 返回字符串 -> TypeError: home 必须返回对象或数组
```

Python `PyRuntime` 端到端（临时 py 源）：

```text
home/homeVideo/category/detail/search/play -> 全部 err=None，raw 为合法 JSON
homeContent 返回字符串 -> TypeError: RuntimeContractError: homeContent 必须返回 dict/list，实际 str
isVideoFormat 返回 1   -> TypeError: RuntimeContractError: isVideoFormat 必须返回 bool，实际 int
playerContent 返回字符串 -> TypeError: RuntimeContractError: playerContent 必须返回 dict/list，实际 str
```

## 7. 本轮未做

- 超时后的步骤级重启：`PyRuntime._broken` 仍会让后续步骤直接返回 `RuntimeTimeout`，`JsRuntime` 也不自动重启；当前只是把这类结果从 false 改成 skipped，避免误判，但没有恢复执行。
- `openStream` 仍是整包缓冲后分块，不是真正网络流。
- 真实 9978 proxy 服务仍未实现；当前只有 URL 语义、内层还原和请求头透传。
- 缓存 single-flight、容量上限、跨进程文件锁、Play header 缓存迁移仍未做。
- JS `buffer=1` 仍是普通数组，不是 `QuickJS.ByteArray`；Python `base.spider` 仍是全局模块。
