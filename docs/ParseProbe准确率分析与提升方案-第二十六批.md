# ParseProbe 探测准确率分析与提升方案（第二十六批）

- 日期：2026-12-05
- 范围：只分析、不改代码。基于当前 `script/service/probe/parse_probe.py`（52KB，12-05 版本）+ 真实网络实测。
- 数据来源：`output/cache/subsource_last_good.jsonl`（36 条订阅快照）还原的解析器清单；`output/regression-20261203-live-deep-r3.log` 基线；本轮现场实测（HTTP、Chrome、样本页）。

---

## 1. 现状基线

### 1.1 解析器构成（从 36 条订阅快照还原，去重后 179 条）

| type | 数量 | 说明 |
|---|---|---|
| 0（WebView/嗅探） | 90 | 全部靠浏览器，实测最容易误判 |
| 1（JSON API） | 71 | 真实解析请求 |
| 3（jar/spider） | 9 | 一般不跑 ParseProbe 主逻辑 |
| 2 | 2 | — |
| 4 | 1 | — |

`flag` 覆盖：**138 条没有 flag**（占 77%），只有 41 条声明了平台。没有 flag 的会被 `select_samples` 默认补成 `qq+qiyi` 两组共 4 条样本。

### 1.2 基线成绩（r3 日志，155 条输入）

`alive=2 / unverified=64 / blocked=3 / dead=86`，耗时 491.9s，失败原因 TOP：`dns(32) / browser_no_media(31) / timeout(27) / refused(9) / other(8) / no_url(6)`。

注意：`_KEEP_STATUS = (alive, unverified, blocked)`，**dead 不进导出**。所以"误判 dead"不是报告问题，是直接丢源。

### 1.3 本轮用当前代码实测（71 条 type1/2，8s 读超时，10 并发）

```
status  {'unverified': 20, 'dead': 48, 'blocked': 3}    alive = 0
reason  timeout 18 / dns 17 / html_body 6 / refused 6 / code=403 4 /
        no_url 3 / no_platform_sample 3 / dead 3 / code=404 1 /
        code=401 1 / code=1 1 / fixed_output 1 / ssl 1 / not_json 1
```

也就是：**当前实现下 type1 一个能判活的都没有**，而其中 17 条 dns + 6 条 refused 是确定性死链（正常），18 条 timeout 才是可疑区（占 25%）。

### 1.4 type0 端点 HTTP 侧实测（90 条，喂 qq 样本）

| 结果 | 数量 |
|---|---|
| 连接层直接失败（ReadTimeout/ConnectTimeout/ConnectionError/SSLError） | 36 |
| HTTP 403 / 526 | 4 |
| 返回 HTML（其中只有 7 条页面里带播放器关键字） | 42 |
| 返回非 HTML 非 JSON | 8 |
| 返回 JSON | 0 |

结论：type0 这一类在探测机上**四成连不上**，剩下的四成多是"播放器壳页"，m3u8 基本都在 XHR 里、不在 HTML 里。

---

## 2. 实测发现的具体问题（按影响排序）

### P0-1 官方样本和目标错配：90 个 type0 全都押在同 2 个会员页上

- `select_samples` 对无 flag 站点返回 `qq(2条)+qiyi(2条)`；而 type0 只取 `samples[:2]`，即**只有两条 v.qq.com 链接**。
- 实测 5 个平台 10 条样本：全部 HTTP 200，但**没有一条 HTML 里带 m3u8**；youku 样本页带 `isVip:1`，bilibili 是"试看"，mgtv 是"会员加更版第13期"。未登录的 Chrome 拿不到媒体是必然的。
- 直接后果：`browser_no_media(31)` 里相当一部分不是解析器的错，是样本的错。这是单点最大误判源。

**修法**：样本库按平台 3–4 条，优先"免费、非地区限制、短内容"（预告/花絮/纪录片非会员集）；`refresh_parse_samples` 的校验标准从"HTTP 200"改成"未登录 Chrome 能实际观察到 m3u8/mp4 请求"；type0 强制至少跨 2 个平台取样本。

### P0-2 浏览器等待窗口固定 3.5s，加 timeout 完全无效

```python
page.wait_for_timeout(min(3500, max(800, int(timeout * 350))))   # timeout=10 或 25 都只等 3.5s
```

实测：同一条 `jx.m3u8.tv` 页面，`timeout=10` 和 `timeout=25` 都是 5.0s 返回、`status=no_media`、`video_count=0`。解析器的典型链路是"壳页 → 解析 API → 解密 → 拼 m3u8"，普遍 5–15s，3.5s 窗口必然错过。

**修法**：改成轮询式自适应等待——DOM ready 后每 200ms 检查"是否出现媒体请求/媒体候选"，一旦出现立即返回；上限 `min(timeout*0.8, 10)`；同时记录 `first_media_ms`，用来判断到底该给多少预算。

### P0-3 type0 的网络失败被直接判 dead，且短路不跑浏览器

`_base_probe` 只对 `type != 0` 把 timeout/refused/network/other 降级为 unverified；type0 走到最后是 `dead`，而 `_probe_single_parse` 见到 dead 就 return，**浏览器一次都不试**。

实测证据：`jx.xmflv.com` 用 requests 是 ReadTimeout，用 Chrome 能正常打开页面（status 虽然 no_media，但页面确实可达）。requests 与 Chrome 的 TLS/HTTP2/证书栈不同，4433 端口的站点尤其明显（`jx.parwix.com:4433` requests SSLError；这条 Chrome 也打不开，属真死）。

**修法**：type0 的连接层失败一律降级 `unverified` 并继续跑浏览器；`ssl` 单独记 reason，便于识别自签/老旧 TLS 的 4433 站点。

### P0-4 只扫 frame 里的 video，不跟随 iframe 播放器

实测 `https://jx.m3u8.tv/jiexi/?url=...` 返回的 6.9KB 页面里只有一个 `<iframe src="/jx/jx.php?url=...">`，真正的播放器在里层。外层和里层分别嗅探，两层都是 `no_media`、`candidates=[]`。当前实现对"iframe 里层的 media 请求"只能靠 Playwright 自动加载子帧，一旦子帧是懒加载（点击才起播），就永远抓不到。

**修法**：主框架无媒体但存在 iframe src 时，把 iframe URL 当作第二个测试目标再跑一次（预算内一次）；`parse_tried` 里记录 `frame_fallback`。

### P1-5 `code=1` 被当成失败，而 TVBox 生态里 1 常表示成功

实测 `左岸` 端点返回：`{"code":1,"msg":"获取成功","url":null}`。当前成功码集合是 `(None, 0, 200, "0", "200", "success", "ok")`，`1` 被判 `code=1` 失败。

**修法**：成功码加 `1 / "1" / true`，并强制"成功码 + 必须真取到 url"双条件（本例 url 为 null，仍应算失败，但 reason 应记 `no_url` 而不是 `code=1`）。

### P1-6 类型声明与实际实现不一致：type1 返回的是 HTML 播放页

实测 22 条可达 type1 端点里，`8090`、`M3U8解析`、`🍊默认1` 返回的都是 6–7KB 的 HTML 播放器壳页（`m3u8.css` / `player`），不是 JSON。当前判 `html_body` → unverified，然后什么都不做。

**修法**:`_validate_parse_body` 判定 html 后，降级走 type0 的浏览器/HTML 流程（这是同一个解析器的另一种形态，不是死链）；reason 记 `type_mismatch_html`。

### P1-7 alive 门槛要求"2 个不同媒体"，type0 结构上达不到

type0 只有在两次样本都拿到媒体、且 `_media_identity` 不同才算 alive；浏览器拿不到 HLS 解码时基本只有 0 或 1 条证据。所以 `insufficient_samples` 会长期是 type0 的主出口之一。

**修法**：分证据等级——2 条不同媒体=`alive`；1 条经 HTTP 校验可用=`verified_single`（可导出、排在 alive 之后）；0 条仍按现有归因。保留"单样本不判 alive"的既有决策。

### P1-8 鉴权类响应没有独立语义

实测多个端点返回：`{"code":403,"msg":"请先登录！"}`、`{"code":403,"msg":"KEY无效"}`、`{"code":401,"message":"API Key 无效或用户被禁用"}`、`{"code":-1,"msg":"无效或已失效的 Token"}`。这些既不是"死链"，也不是"未验证"，而是"配置里的 key/登录态有问题"。

**修法**：新增 `gated` 结果与 reason（`gated_login` / `gated_key` / `gated_token`），报告单独统计。导出策略可保留（客户端带正确 key 时能用），但排在 unverified 之后。

### P1-9 `_json_url` 认的键太少

只认 `url/play_url/playUrl/video/src`，外加 `data/result/results/list`。实测和生态常见还有 `m3u8/hls/playurl/vurl/jx/urls`，`data` 为字符串 URL 时也没覆盖。会直接误判成 `no_url`。

### P1-10 逐字节读 body：`iter_content(1)`

实测同一 URL：`1.22s → 0.54s`（8090）、`3.13s → 1.86s`（线路NX）、`0.68s → 0.22s`（xy4k）。在 8s 预算里 1.5–2 倍的读取开销会实打实地吃掉成功率（叠加 4 个样本 × 2 次尝试）。

**修法**：`iter_content(4096)`，上限 256KB 不变；`_check_media` 的 2048 字节首包也用块读。

### P2-11 预算与重试的粒度

`attempt_budget = max(4, timeout)`、每 URL 2 次尝试，单样本最坏 16s；样本循环在 `item_timeout*0.65` 处切分。但对"连接慢但能通"的站点，两次尝试仍是同一预算，没有"第二次给更长读超时"的口径。建议：连接失败给短预算快失败，读到首包后按剩余预算继续。

### P2-12 证据留痕不足

`parse_tried` 已经记录了每样本的 http/kind/media_reason，但**没有进报告和缓存**（probe_cache 只存 csp/cms）。所以"误判"无法复核，只能重跑。建议把这部分摘要落到解析器诊断文件里，用于人工抽样校准。

### P2-13 UA 不对称

`_headers_for` 默认用 Android WebView UA，浏览器嗅探用桌面 Chrome UA。若站点按 UA 下发不同的解析接口/签名，HTTP 侧与浏览器侧会走到两条不同的路径。建议 type0 的 HTTP 侧也用与浏览器一致的 UA。

---

## 3. 建议的落地顺序与验收口径

| 顺序 | 改动 | 验收方式（同一批站点前后对比） |
|---|---|---|
| 1 | 样本库重建 + refresh 校验改成"Chrome 看到媒体" | 20 条 type0 的 `browser_no_media` 数量下降；`insufficient_samples` 上升（说明真拿到媒体了） |
| 2 | 自适应等待窗口（轮询 + first_media_ms） | `no_media` 中 `first_media_ms ≤ 窗口` 的占比 → 应接近 100%；预算从 3.5s 提到 8s 后 alive/partial 增加 |
| 3 | type0 网络失败不再短路、ssl 单列 | `dead` 中类型为 timeout/refused/ssl 的条目数应下降，转成 unverified |
| 4 | iframe 跟随 | `jx.m3u8.tv` 这类壳页站点从 no_media 变为 有候选/无候选，并留 frame_fallback 记录 |
| 5 | code 成功码 + `_json_url` 键扩展 | type1 的 `code=1 / no_url` 误判消失；`左岸` 类响应归到 `no_url` |
| 6 | type1→HTML 降级到浏览器流程 | `html_body` 6 条里的可达站点转为有证据 |
| 7 | gated 状态 | 报告里 "需 key/登录" 独立一栏，dead 数下降 |
| 8 | 块读 + 预算细化 | 71 条 type1 总耗时下降；timeout 18 条中的一部分转为成功 |

**统一验收基线**：用本轮同样的 71 条 type1 + 20 条 type0，跑前后各一次，比 `alive / verified_single / gated / unverified / dead` 五档分布和总耗时。

---

## 4. 明确不改的

- 不引入"单样本成功即 alive"（沿用你之前的决策）。
- 不改 ParseProbe 的进程/线程模型，不动浏览器池大小（type0 并发仍按池容量收敛）。

## 5. 本轮实测的局限

- 没有跑全量 155 条回归；179 条是从订阅快照还原的，与基线 155 条不是同一时刻的快照。
- type0 只抽样验了 3 个站点 × 2 个样本；`browser_no_media` 的整体归因比例需要在样本刷新后用全量再统计一次。
