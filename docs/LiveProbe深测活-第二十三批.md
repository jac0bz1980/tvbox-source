# LiveProbe 深测活（第二十三批）

## 目标

原来的 LiveProbe 只验证 `lives[].url`（播放列表入口）能否返回 HTTP 2xx。很多直播分组入口正常，但里面频道已经全挂；这种源会被误判成“可用”。

本批增加“深测活”：

1. 抓取 m3u/txt 播放列表正文；
2. 解析频道列表与 `#EXTVLCOPT` 请求头；
3. 抽样频道，验证至少一条 HLS/直链媒体真实可读；
4. 浅层成功但抽测失败时标记 `unverified`，保留但不计“可用”。

## 实现

### 播放列表解析

`LiveProbe._parse_playlist()` 支持：

- `#EXTM3U` + `#EXTINF` 下一行 URL；
- `#EXTVLCOPT:http-user-agent` / `http-referrer` / `http-cookie`；
- 纯文本 `频道名,http://...`；
- 纯文本无逗号写法 `频道名http://...`（TVBox txt 常见，例如斗鱼轮播）；
- 相对 URL 按播放列表地址补全；
- 截掉 TVBox 的 `$` 线路后缀（例如 `live.m3u8$LR•IPV4•2『线路1』`），否则会 404。

### 请求头继承

- 播放列表入口请求使用 `lives[].ua`；
- 频道抽测优先使用 `#EXTVLCOPT` 的 UA/Referer/Cookie；
- 频道没有自己的 UA 时，继承 `lives[].ua`，与 TVBox 实际请求一致；
- 缓存键包含归一化 URL 与自定义 UA，避免不同 UA 的结果互相污染。

### 抽样规则

- 跳过空 URL、重复 URL、私网/本机地址；
- 跳过名字含“更新时间 / 更新公告 / 公告 / 测试 / demo / test”，或日期开头的占位频道；
- 默认每个分组最多抽测 3 条，取首、中、尾各一条，避免同一域名连续失败造成误判。

### 媒体验证

HLS：

- 读到 `#EXTM3U` 才继续；
- master playlist 下钻前 2 个 variant；
- media playlist 抽测前 2 个切片；
- 切片必须返回 2xx/3xx、至少 64 字节、不是 HTML/JSON；
- 支持相对切片地址。

直链：

- `Range: bytes=0-4095` 读取前 4KB；
- 拒绝 HTML、JSON、过小响应；
- 接受 TS/fMP4/MP4 等二进制实际字节。

### 状态语义

| 状态 | 含义 | 是否保留 | live_alive |
| --- | --- | --- | --- |
| `ok` | 播放列表可达，且至少一条抽测频道媒体可读 | 是 | true |
| `unverified` | 播放列表可达/可解析，但抽测频道未能证明媒体可读 | 是 | false |
| `blocked` | 播放列表或抽测频道全部 401/403/405/429 | 是 | false |
| `local_proxy` | 本地/私网代理，无法离线验证 | 是 | true |
| `dead` | 播放列表 DNS/超时/拒绝连接/4xx/5xx | 否 | false |
| `invalid` | 空值、占位符、非 http(s) | 否 | false |

深测结果写入 `additional`，不进入 TVBox 订阅 JSON：

- `live_deep`
- `live_deep_total`
- `live_deep_checked`
- `live_deep_ok`
- `live_deep_channel`
- `live_deep_stream_url`

## 配置

`config.ini`：

```ini
live_deep = true
live_deep_samples = 3
live_deep_timeout = 6
live_deep_max_bytes = 524288
```

`config.limit.ini` 默认关闭：

```ini
live_deep = false
live_deep_samples = 2
live_deep_timeout = 10
live_deep_max_bytes = 524288
```

配置读取链路：`AppSettings.live_deep*` → `config_loader` → `main_workflow` → `LiveProbe`。

## 验证

### 解析单元测试

- `#EXTINF` + `#EXTVLCOPT` 正确产出频道名、URL、UA、Referer；
- “更新时间”频道被抽样过滤；
- 纯文本 `频道名,URL` 正确解析；
- 纯文本无逗号 `频道名URL` 正确解析；
- `LiveItem.ua` 在入口与无 `#EXTVLCOPT` 的频道请求中生效；
- `#EXTM3U` 与纯文本不会重复解析。

### 真实源抽测

4 条样本（3 个真实 m3u + 1 个无效域名）：

- `iptv.degeweb.top`：`ok`，`deep_ok:CCTV-1`，列表 480 条；
- `mgtv.ottiptv.cc`：`ok`，`deep_ok:歌手2026`，列表 197 条；
- `sub.ottiptv.cc/huyayqk`：`ok`，`deep_ok:武林萌主唐小姐`，列表 1072 条；
- 无效域名：`dead`。

耗时 9.8s（并发 2），旧浅层探测同组约 1~2s。

另外 `clun.top/lib/iptv.m3u` 的频道 URL 带 `$LR•IPV4•2『线路1』` 后缀，修复前 3 条抽测全部 404，被判 `unverified`；截掉 `$` 后缀后 `deep_ok:东方卫视4K`，证明列表有效。

### 当前 135 条直播源

全量 LiveProbe 深测（135 条中 105 条带自定义 UA，已继承到频道请求）：

- 输入 135，保留 134；
- `ok=64`、`unverified=54`、`blocked=1`、`local_proxy=15`、`dead=1`、`invalid=0`；
- 耗时 `131.9s`，并发 6。

主要 `unverified` 原因：`media_http_0` / `hls_http_0`（抽测频道连接失败或超时）、`hls_http_404`（抽到的频道已失效）、`deep_not_playlist`（返回的是统计报告/JSON 错误页，不是播放列表）。这些都保留为未验证，不再计入可用。

对照旧口径“可用 118”左右，深测活把约 50 条“入口可达但频道抽测失败”的源降为 `unverified`，不再计入可用；这些源仍保留，避免把防盗链/地区限制误判成死源。

无逗号 txt 修复后，`tvbox_直播源_斗鱼轮播` 能从 0 条解析为 1000 条；该源当前抽测仍全部连接失败，因此保持 `unverified`，但不再被误报为“非播放列表”。

### 全量回归

已启动最终代码的 `python -u -m script.main --mode once`，日志：

`output/regression-20261203-live-deep-r3.log`

`r1` 因 `$` 后缀误判被停止，`r2` 在合并自定义 UA 前被停止，均不代表最终代码；最终结果以 `r3` 为准。

`r3` 结果（退出码 0）：

- 直播源：输入 `161`，保留 `133`，`ok=65 unverified=52 local_proxy=15 blocked=1 dead=25 invalid=3`，LiveProbe 耗时 `136.0s`；
- 解析器：输入 `155`，保留 `69`，`alive=2 unverified=64 blocked=3 dead=86`，ParseProbe 耗时 `491.9s`；
- 全流程总耗时 `1295.5s`（21 分 35 秒），全部导出文件生成完成。

## 注意

1. `unverified` 不是死源，只是“未证明可播”；导出层仍会保留。
2. 深测是抽样，不保证整份列表所有频道可用；它的目标是排除“入口活着、实际全挂”的假可用。
3. 频道级 `#EXTVLCOPT` 已支持；频道未提供 UA 时继承 `LiveItem.ua`。`rtmp/rtp/udp` 等非 HTTP 流不在抽测范围，会保持 `unverified`。
4. 低配机默认关闭深测，避免 2 并发下播放列表 + 多频道抽测拖长总耗时。
