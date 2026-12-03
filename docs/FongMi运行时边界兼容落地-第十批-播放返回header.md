# FongMi 运行时边界兼容落地：第十批（playerContent 返回 header 透传）

## 背景

`playerContent` 除了返回 `url`，还可能返回 `header` / `headers`：

```json
{"url": "https://cdn.example.com/a.m3u8", "header": {"Referer": "https://site/", "Cookie": "sid=1"}}
```

FongMi 播放器会把这些头带进实际媒体请求；探针之前只记录 `header_keys`，直链复核、页面嗅探和 4K 实测都没有使用，导致防盗链源被误判成死链。

## 本批改动

### 1. `play_response_headers()`

`checker.py` 新增：

- 读取 play 返回的 `header` 或 `headers`；
- 支持对象和 JSON 字符串两种形态；
- 只接受字符串/数字/布尔值，过滤 `Host`、`Content-Length`、`Connection`、`Transfer-Encoding`；
- 无 header 时返回空字典。

### 2. 测活复核使用 play header

`pipeline.py`：

- `_verify_play()` 合并 `proxy_headers` 与 `play_headers`，后者优先；
- 直链可达性、页面嗅探、嗅探出的媒体地址复核都使用合并后的 `media_headers`；
- 原有 proxy 请求头逻辑不变，二者可同时存在。

### 3. 4K 探测使用 play header

`fourk_probe.py`：

- py/js `playerContent` 返回后，把 `play_response_headers()` 存到候选线路的 `play_headers`；
- `_probe_lines()` 按线路合并 `base_headers` → `proxy_headers` → `play_headers`；
- `_best_hls_variant()` 和 `media_open()` 都使用最终头集合；
- 嗅探阶段转存的候选线路同时保留 `proxy_headers` 和 `play_headers`。

## 验证

- `play_response_headers` 对 `header={"Referer":"https://site/","Cookie":"sid=1","Host":"bad"}` 返回 2 个头，`Host` 被过滤。
- `_verify_play` 调用 `_media_reachable` 时实参为直链地址 + `{"Referer":"https://site/","Cookie":"sid=1"}`。
- `python -m compileall -q script` 通过；`node --check runner.mjs` 通过。

## 限制

- 只读取 `header`/`headers` 两个键；源把请求头放在其它字段时不会识别。
- VideoProbe/T4 仍主要按 URL 推导 Referer，未把 play header 写进报告附加字段，后续可单独补。
- 未跑 155 条真实源全量回归。
