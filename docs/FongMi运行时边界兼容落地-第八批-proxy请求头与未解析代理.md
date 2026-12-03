# FongMi 运行时边界兼容落地：第八批（proxy 请求头透传与未解析代理语义）

## 背景

第七批把 `9978/proxy?...&url=...` 还原成内层地址，但只解决了“能测”，没有解决“测得准”：

1. FongMi `proxyUrl(params, local)` 会把源传入的 `headers` 原样 append 到代理 URL。真实源常用它带 `Referer`/`Cookie`。探针直测内层地址时如果丢掉这些头，防盗链 CDN 会把正常源判成死链。
2. 只有 `do`/`siteKey`、没有内层 `url` 的 proxy 地址，探针没有 9978 服务，无法请求；此前会进入普通直链分支并最终判 `play=false`，属于把“无法验证”误判成“不可播放”。
3. 4K 探测也会走 `extract_media_url`，但没有继承 proxy 头，导致播放测活通过、4K 实测却打不开。

## 本批改动

### 1. `local_proxy_request_headers()`

`checker.py` 新增：

- 只对本机 `127.0.0.1` / `localhost` / `::1` 的 `/proxy` 地址生效；
- 读取 query 的 `headers` 或 `header`，按 JSON 对象解析；
- 读取顶层 `cookie` / `cookies`，补成 `Cookie` 头；
- 过滤 `Host`、`Content-Length`、`Connection`、`Transfer-Encoding` 这些会破坏请求的逐跳头；
- 非代理地址、没有 headers 参数都返回空字典。

同时新增 `is_local_proxy_url()`，`unwrap_local_proxy()` 改为复用它。

### 2. 测活直链复核透传 proxy 头

`pipeline.py`：

- `_raw_play_url(play_raw, unwrap=True)` 新增 `unwrap=False`，保留原始 proxy 地址；
- `_verify_play()` 先从原始地址取 `proxy_headers`，再对还原后的内层地址做可达性校验；
- `_media_reachable()` 和 `_sniff_page_media()` 增加 `extra_headers`，源声明的 `Referer`/`Cookie`/`UA` 会覆盖默认值；
- 页面嗅探出的媒体地址复核也带同一组头。

### 3. 未解析 proxy 改为“待验证”

`_verify_play()` 在以下条件直接返回 skipped，而不是 `play=false`：

- 原始播放地址是本机 `/proxy`；
- 还原前后地址相同，说明 query 里没有内层 `url`。

结果样本带 `proxy_unresolved=true`，报告里能区分“源真的不可播放”和“探针没有本地代理服务”。

### 4. 4K 探测继承 proxy 头

`fourk_probe.py`：

- py/js 重新 `playerContent` 后，从原始页面地址提取 `proxy_headers` 存到候选线路；
- `_probe_lines()` 为每条线路合并 `base_headers` 与候选自带的 proxy 头；
- `_best_hls_variant()` 和 `media_open()` 都使用合并后的头，避免 master m3u8 预读和 ffprobe 打开阶段因缺 Referer 被拒。

## 验证

- `python -m compileall -q script` 通过；`node --check runner.mjs` 通过。
- proxy 头提取：
  - `headers={"Referer":"https://example.com/","User-Agent":"UA-X","Cookie":"a=b","Host":"bad"}` 解析为 3 个头，`Host` 被过滤；
  - 非代理地址、无 `headers` 参数均返回 `{}`。
- 请求头确实影响结果：本地 HTTP 服务要求 `Referer`，不带头返回 403，带头返回 200 + `#EXTM3U`。
- `_verify_play` 对带内层 `url` 的 proxy 调用 `_media_reachable` 时，实参为内层地址 + `{"Referer": "https://site/"}`。
- 只有 `do=js&siteKey=k` 的 proxy 返回 `skipped="本地 proxy 缺少 url 参数"`，`proxy_unresolved=true`。

## 限制

- 仍未启动真实 9978 代理服务；只有 `siteKey`、header 而无内层 `url` 的源只能标“待验证”，不会判死也不会记可用。
- proxy 头只从 `headers`/`header` JSON 和顶层 `cookie` 提取；如果源把请求头放在其它自定义参数里，仍会丢失。
- 4K 的 proxy 头依赖原始页面地址仍是 proxy 形式；如果源返回的是已还原的相对地址，无法反推代理头。
- 未跑 155 条真实源全量回归。
