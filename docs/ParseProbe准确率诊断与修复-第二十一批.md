# ParseProbe 准确率诊断与修复（第二十一批）

## 一、结论

这轮没有靠“放宽阈值”把更多解析器抬成 alive，而是先修掉了几处会造成**假 alive、假 no_media、假 dead**的结构性问题：

- 浏览器把解析器页面 URL 自身当成 m3u8 候选，导致 `status=ok / video_count=0` 的假媒体；
- 浏览器池繁忙被归入 `browser_no_media`，把“没验证”当成“页面没媒体”；
- type0 通用解析器用官方平台页做样本，官方页会员/地区/DRM 限制会误判；
- type1/2/3 的裸地址超时/拒连直接判死，没有再用 `?url=` 样本验证；
- `_check_media` 对无扩展名 m3u8、错误标 `text/html` 的 m3u8、Range 403 的 CDN 识别不足；
- 单次请求预算共用一个 deadline，第一次超时后重试没有实际时间。

132 条离线诊断从 `dead=79 / unverified=50 / blocked=3` 变为 `dead=77 / unverified=52 / blocked=3`。数量变化不大，但死链/保留的**原因更真实**：原来的 16 条 `browser_no_media` 中大部分其实是 `browser_busy`；原来的 `browser_no_video` 中大量 `video_count=0`，实际页面没有 video 元素。

r14 全量回归结果：`parses 155→69`，`alive=2 unverified=64 blocked=3 dead=86`，退出码 0；r12 为 `155→62`，`alive=2 unverified=57 blocked=3 dead=93`。r14 把 7 条原本判 dead 的解析器降为 unverified（主要是裸地址网络失败、但带样本有 HTTP 响应的 type1/2/3），属于“避免误杀、保留待复核”，不是直接抬成 alive；alive 数与 r12 持平，保留数从 62 增至 69。

## 二、根因与修复

### 1. 浏览器假媒体候选（P0，已修）

`browser_sniffer._media_score()` 原来在整个 URL（含 query）里找 `.m3u8`。解析器页面：

```text
https://h5.freejson.xyz/player/?url=https%3A%2F%2F...%2Findex.m3u8
```

因为 query 里带 `.m3u8`，页面自身被评分为 4，成为 `best` 候选，返回 `status=ok`，但 `video_count=0`。上层再把页面 URL 当媒体去校验，得到 `media_html`，最终语义混乱。

修复：

- `_media_score` 只看 `urlparse(url).path` 的媒体扩展名；
- 只额外接受 `?format=m3u8`、`?type=mp4` 这类显式格式参数；
- 不再把 `?url=<m3u8>` 当成媒体；
- 无扩展名的真实流由响应 `Content-Type: mpegurl/video` 兜底。

验证：同一批 type0 页面从 `status=ok, best_score=4, candidates=[页面自身]` 变为 `status=no_media, best_score=0`，不再产生假媒体。

### 2. type0 样本选择（已诊断，未替换官方样本）

原逻辑无 `flag` 时固定用 `_MAJOR_PLATFORMS`（QQ/爱奇艺/优酷/芒果/B站）。通用嗅探器拿官方会员页测试，页面经常不产生媒体请求，最后全部 `browser_no_media/no_video`。

排查时尝试过让 type0 无 flag 优先用本轮 CMS 播放页/直链，但实测 `freejson`、`咸鱼`、`云解` 等通用解析器对 CMS 播放页仍然没有媒体请求：

```text
freejson  cms -> no_media, video_count=0
咸鱼       cms -> no_media, video_count=0
云解       cms -> no_media, video_count=0
```

同时这次替换会让原本依赖官方样本的解析器少测一个样本，全量回归 alive 从 2 掉到 1。因此最终**没有启用 CMS 优先替换**，保留官方样本顺序；只做了两件事：

- `set_cms_samples()` 将本轮 CMS 地址按“播放页优先、裸媒体其次”排序并去重，供 `select_samples` 在域名匹配官方平台时使用；
- 增加 HTTP 侧兜底 `_extract_media_urls()`：从解析器页面 HTML/JS 中提取真实的 `.m3u8/.mp4` 地址并做媒体校验，只接受 path 以媒体扩展名结尾的 URL，排除页面自身和裸样本回显。

这个兜底对“页面 HTML 里直接写了真实 m3u8、但 Chromium 不发请求”的 type0 有效；对需要 JS 计算/防盗链的页面仍然无能为力。

### 3. 浏览器状态语义（P0，已修）

原 type0 把 `busy / disabled / circuit_open` 记进 `tried`，但最终落到 `browser_no_media`，等于把“浏览器没验证”说成“页面没媒体”。

修复：

- busy 增加一次短等待重试；
- 仍 busy 时单独返回 `unverified/browser_busy`；
- `browser_timeout` 单独返回，不混入 no_media；
- `browser_no_video` 只在 `video_count > 0`（页面确实有 video 元素但拿不到元数据）时使用；
- `video_count=0` 且无候选时才是 `browser_no_media`；
- 媒体候选存在但校验失败时单独返回 `browser_media_unverified`；
- 浏览器 `status=ok` 但 `video_ok=false` 时，也校验浏览器给出的最佳候选流，不再直接 `browser_no_video`。

132 条诊断中，原 `browser_no_media=16` 现在拆成 `browser_no_media=17 + browser_busy=11 + browser_no_video=2 + browser_timeout=2`（不同轮次浏览器池负载会浮动），语义不再混用。

### 4. type1/2/3 裸地址误杀（已修）

`_base_probe` 原来对 `timeout/refused/network/other` 直接返回 dead，`_probe_single_parse` 见到 base dead 就不再跑功能探测。很多解析器地址是：

```text
https://api.xxx/?url=
```

裸地址带空 `url=`，服务端会一直等上游而超时；填入真实样本后可能正常。

修复：

- `_base_probe` 对 type1/2/3 的 `timeout/refused/network/other` 降级为 `unverified/base_network_*`；
- 功能探测仍会执行；如果所有样本仍是网络失败，`_functional_probe` 统一返回 `dead/network_failed`，并由 `_probe_single_parse` 保留为 dead；
- 裸地址网络失败时只先测 1 个样本，样本仍超时就停止，避免把 4 个样本和 40s 单条预算全部耗满；
- base 5xx 也降级为 unverified，带样本复测，不再因裸地址 500 直接判死。

这条改动没有把大量 timeout 解析器变成 alive（本轮这些 IP:端口在当前网络确实连不上），但把“裸地址超时即死”改成了“样本也失败才死”，dead 的证据链完整了。

### 5. 媒体真实性校验（已修）

`_check_media` 原规则：

- 只有 Content-Type 含 `mpegurl` 或 path 含 `.m3u8` 才检查 `#EXTM3U`；
- `text/html` 直接拒绝；
- Range 403/416 直接失败；
- 无扩展名 `application/octet-stream` 基本不识别。

修复：

- 先看正文是否 `#EXTM3U`，再判断 Content-Type，兼容 CDN 错标 `text/html` 的 m3u8；
- 无扩展名/octet-stream 的 m3u8 也能识别；
- Range 返回 400/403/405/416 时，自动退回普通 GET 再校验；
- TS/MP4 的 octet-stream 继续按文件头识别，HTML 仍一律拒绝。

用本地 HTTP 服务定向验证：

```text
/hls        -> (True, m3u8)
/wronghtml  -> (True, m3u8)     # text/html 但正文是 #EXTM3U
/html       -> (False, media_html)
/range403   -> (True, m3u8)     # Range 403，普通 GET 成功
```

### 6. 请求重试预算（已修）

`_request_once` 原来两次 attempt 共用一个 `max(4, timeout)` deadline。第一次读超时后，第二次已经没有预算，最终仍记 `dead/timeout`。

修复：

- 每次 attempt 独立 `attempt_budget` 和 deadline；
- `timeout/network/other/dns/refused` 第一次失败后允许第二次；
- 返回值增加 `attempts`，便于后续区分“一次超时”和“两次都超时”。

## 三、回归数据

### 132 条离线诊断

| 轮次 | dead | unverified | blocked | 说明 |
|---|---:|---:|---:|---|
| 修复前 | 79 | 50 | 3 | dead 中 dns=30、timeout=25；unverified 中 browser_no_media=16 |
| 修复后 | 77 | 52 | 3 | 原因拆分为 browser_no_media=17、browser_busy=11、browser_no_video=2、browser_timeout=2；dead 中 dns=30、timeout=28 |

type 分布不变：`type1=64、type0=61、type3=4、type2=2、type4=1`。type1 dead 仍占多数（43/64），主要是当前网络确实不可达的固定 IP:端口；这些 dead 已由功能样本确认，而不是只看裸地址。

### r14 全量回归

- 命令：`python -u -m script.main --mode once`
- 日志：`output/regression-20261203-155-r14.log`
- 退出码：0
- 总耗时：902.0s（r12 为 922.3s）
- ParseProbe：输入 155，保留 69，`alive=2 unverified=64 blocked=3 dead=86`，耗时 149.5s
- 导出：`full.json csp=2553 cms=78 parses=69 lives=135`

ParseProbe 耗时从 89.3s 增至 149.5s，主要来自 type1 裸地址超时后的样本复测和 type0 的 busy 重试；这是用时间换真实判定。整体耗时反而略降，是因为其他阶段缓存命中更高。

## 四、仍未解决的问题

1. **type0 的本质验证仍受 Chromium 限制**：HLS/H.264 不能原生播放，页面不发出媒体请求时，只能靠 HTML 提取兜底；仍有大量解析器停在 `browser_no_media`，不能证明其真实可用。
2. **浏览器池并发**：`browser_sniff_workers=3`、Parse 并发 10，type0 集中时仍会出现 `browser_busy`；本轮已让它语义独立，但没有改配置。若要继续压 busy，需要把 type0 单独串行/限流，或适当提高浏览器 worker。
3. **官方样本可能过期**：`config/parse_samples.json` 的 QQ/爱奇艺/优酷/芒果/B站样本是固定旧播放页，样本失效时只能 unverified。需要定期刷新为当前公开、非会员、非地区限制页面。
4. **单样本可用解析器**：type1/2/3 仍要求 2 个不同媒体地址才 alive；只有一个有效样本时保留 unverified，避免把单次成功误判为稳定可用。
5. **DNS 永久失败与临时失败未细分**：当前 `getaddrinfo failed` 统一按 dead；如果后续发现 DNS 污染导致误杀，可在 `_classify_error` 里按 `socket.EAI_AGAIN` / `EAI_NONAME` 细分。
