# FongMi 运行时边界兼容落地：第七批（proxy 地址还原与 RSA）

## 背景

第六批补了 `openStream`，但上一条分析里真正高风险的两项还没落地：

1. `playerContent` 返回 `http://127.0.0.1:9978/proxy?...&url=...` 时，探针没有本地代理服务，直接测代理地址会失败。
2. `rsaX()` 一直返回空串，使用 RSA 签名/加密的源会在入口失败。

本批处理这两项，不实现完整的 9978 代理服务。

## 本批改动

### 1. proxy 地址还原

`script/vendor/spider_doctor/core/checker.py` 新增 `unwrap_local_proxy(url)`：

- 只识别 `host` 为 `127.0.0.1` / `localhost` / `::1`、路径为 `/proxy` 的地址；
- 从 query 中提取 `url` 参数，还原成真实媒体地址；
- 没有内层 `url` 的代理地址保持原样，不臆造地址。

`extract_media_url()` 和 `_raw_play_url()` 都接入了这个函数，因此：

- `playerContent` 返回 `proxy?...&url=https%3A%2F%2Fcdn...%2Fmovie.mp4` 时，`play` 阶段直接测 `https://cdn.../movie.mp4`；
- 4K/视频探测拿到的也是内层真实地址，不再把“9978 未启动”误判成“源不可播放”。

### 2. JS `rsaX()` 实现

`runner.mjs` 新增 `rsaXCompat()`，对齐 FongMi `Crypto.rsa`：

- 支持 `RSA/PKCS1`、`RSA/None/OAEPPadding`、`RSA/None/NoPadding`；
- 公钥/私钥均可加解密，覆盖 `publicEncrypt/publicDecrypt/privateEncrypt/privateDecrypt`；
- key 支持完整 PEM，也支持不带 header 的裸 base64 DER；
- `inputBase64` 支持 URL-safe base64；`outBase64` 控制输出 base64 或 UTF-8 文本；
- 按密钥模长分块，PKCS1 预留 11 字节、OAEP 预留 42 字节；NoPadding 加密时左侧补零到块大小；
- 非法 mode 或异常返回空串，与 FongMi `Crypto.rsa` 的失败形态一致。

`makeBridges` 和 `createHost` 两处 `rsaX` 都已从空实现替换为 `rsaXCompat`，覆盖 vm 和真 ESM 两条路径。

## 验证

- `node --check runner.mjs` 通过。
- `python -m compileall -q script` 通过。
- proxy 还原：
  - `http://127.0.0.1:9978/proxy?do=js&siteKey=k&url=https%3A%2F%2Fcdn.example.com%2Fmovie.mp4&headers=%7B%7D`
    -> `https://cdn.example.com/movie.mp4`；
  - `extract_media_url` 与 `_raw_play_url` 结果一致；
  - 只有 `do=js&siteKey=k`、没有 `url` 的代理地址保持原样。
- RSA：
  - `RSA/PKCS1` 公钥加密 + 私钥解密得到 `hello-rsa`；
  - `RSA/None/OAEPPadding` 往返得到 `hello-oaep`；
  - 未知 mode 返回空串。

## 限制与风险

- 仍然没有启动真实 `9978` 代理服务。带内层 `url` 的代理已经可测；只有 `siteKey`/header、没有 `url` 的代理仍无法验证，探针会按原地址处理。
- 内层地址会按直链重新请求，代理层附加的 `headers`/`cookie` 不会自动带过去；防盗链严格的 CDN 仍可能失败。
- RSA 只在 JS 侧实现，Python `PyNet` 还没有 `rsaX`；Python 源若使用 RSA 签名，仍会失败。
- 未跑 155 条真实源全量回归；本批只验证了构造的 proxy URL 和 RSA 往返。
