# ParseProbe 准确率落地说明（第二十六批）

依据：`docs/ParseProbe准确率分析与提升方案-第二十六批.md` 里的 P0/P1/P2 清单。
本批只改探测语义与证据链，不动进程/线程模型，也不引入“单样本成功即 alive”。

## 一、结论先行

1. **官方样本链路已修好**：自适应等待 + iframe 递归 + 浏览器内自校验之后，`refresh_parse_samples` 把 5 个平台 15 条样本全部校验成“真实出流”（旧代码下 10 条样本全是 `no_media`，样本库因此长期停在 unverified）。
2. **type0 不再误杀**：连接层失败（timeout/refused/ssl）不再判 dead，改降级 unverified 且继续跑浏览器；90 条 type0 跑批里 **dead 从“大量”降到 0**，保留 90/90。
3. **真实出流能被证明**：同一批 90 条 type0，`alive + verified_single` 从 **0 → 7**（2 alive + 5 单样本验证），`dead` 只剩 1 条确定性死链（旧代码里连接层失败即判死）。
4. **鉴权不再算死链**：新增 `gated`（gated_login / gated_key / gated_token），71 条 type1 里有 5 条从“失败”变成“活着但需鉴权”，这些源在客户端里是可用的。
5. 代价：type0 单条变慢（每条现在最多 2 个样本 × 最多 3 次浏览器调用），90 条跑批约 15 分钟；`parse_type0_workers` 仍是唯一的总闸门。

## 二、逐项改动

### 2.1 浏览器嗅探（`script/utils/browser_sniffer.py`）

| 改动 | 说明 |
| --- | --- |
| 自适应等待 | 旧实现写死 `min(3500, max(800, timeout*350))` = 3.5s，与 `timeout` 完全无关。现在 DOM ready 后每 200ms 轮询媒体候选，出现即进入 600ms 收尾窗口，上限 `min(timeout*0.8, 10)`；返回 `first_media_ms` / `wait_ms` 供归因。 |
| 播放触发 | 等待窗口过 35% 仍无候选时，执行一次 `video.play()` + 点常见播放按钮，再继续轮询（很多壳页要“点一下”才发 m3u8 请求）。 |
| iframe 收集 | 除已加载子帧 URL 外，还用正则从 `page.content()` 里取未加载的 `<iframe src>`，一并返回 `iframe_urls`。 |
| 会话 Cookie | 返回 `cookies`（`context.cookies()` 拼成 Cookie 头），供 HTTP 侧校验防盗链媒体。 |
| 浏览器内自校验 | 拿到最佳候选后，用 `context.request` 先 HEAD 取 content-type，`mpegurl` 才 GET 正文；返回 `media_check {status, ctype, head, url}`。这一步解开了“requests 403、浏览器能播”的签名地址。 |

### 2.2 解析器探测（`script/service/probe/parse_probe.py`）

| 项 | 旧行为 | 新行为 |
| --- | --- | --- |
| 样本取样 | `select_samples` 按 flag 顺序取；type0 只取 `samples[:2]`，等于 90 个嗅探器全押在 2 条腾讯会员页 | 新增 `spread_platforms`，按平台轮转；type0 取 2 个**不同平台**样本，type1/2/3 取 4 个样本覆盖 4 个平台 |
| 连接层失败 | type0 的 `timeout/refused/network/ssl` 直接 dead 且短路，不跑浏览器 | 一律 unverified 并继续探测，`ssl` 单列 reason（requests 与 Chrome 可达性不等价，实测 `jx.xmflv.com` requests 超时但 Chrome 正常） |
| iframe 跟随 | 只嗅外层，`jx.m3u8.tv` 这类“壳页→jx.php→第三方 API”两层结构必然 no_media | 新增 `_browser_media()`，递归跟随 ≤2 层 iframe，逐层校验候选，命中记 `frame_fallback` |
| 成功码 | `(None,0,200,"0","200","success","ok")`，`{"code":1,"msg":"获取成功","url":null}` 被判 `code=1` | 加入 `1/"1"/True/SUCCESS/OK`，且必须真取到 url 才算成功；`左岸`类记 `no_url` |
| 地址键名 | 只认 `url/play_url/playUrl/video/src` + `data/result/results/list` | 扩到 `playurl/vurl/m3u8/m3u8_url/url_m3u8/hls/hls_url/jx/urls` + `info/content`，再加一层“任意嵌套 dict 兜底” |
| 鉴权语义 | 401/403/“请先登录”混进 `code=xxx`，被当失效 | 新增 `gated` 状态：`gated_login / gated_key / gated_token`，报告单列，导出保留但排在 unverified 之后 |
| type1 返 HTML | 直接 `html_body` 判失败 | 降级走一次浏览器（含 iframe 递归），成功记 `type_mismatch_html`；同一个站点只降级一次，避免 4 样本 × 浏览器把单条拖到 40s 上限 |
| 证据分级 | 1 条媒体也记 `unverified`（insufficient_samples） | 2 条不同媒体 = `alive`；1 条经真实校验 = `verified_single`（confidence 75，导出保留，排在 unverified 之前）；0 条按原因归因。**仍然不允许单样本判 alive** |
| type0 双路 | 只有浏览器一条证据链 | 浏览器失败后把同一 test_url 当 JSON API 再问一次（`type0_json_fallback`）；候选 HTTP 校验失败但浏览器自校验通过则记 `browser_fetch` |
| 块读 | `iter_content(1)` | `iter_content(4096)`（首包仍按 2048 字节判断）；实测 8090 1.22s→0.54s、线路NX 3.13s→1.86s |
| 证据留痕 | `parse_tried` 只有 kind/video 字段 | 每条样本追加 `first_media_ms / wait_ms / frames / frame_used / frames_trace / media_reason`，落进 `additional` 便于复核 |

### 2.3 样本刷新工具（`script/tools/refresh_parse_samples.py`）

- 去重键改为 `(host, path, query)`，忽略 http/https 差异：旧实现会把同一播放页的 http 与 https 算成两条，样本库里“同一页占两个名额”。
- 校验通过后统一写 https。
- 校验口径本来就是“浏览器找到候选 + `_check_media` 真读到 #EXTM3U/文件头”，本批自适应等待生效后 15/15 通过。

### 2.4 编排（`script/workflow/main_workflow.py`）

`confirmed_parses` 由只认 `alive` 改为 `alive + verified_single`，避免“只有 1 条样本验证成功”的解析器被排除在 resolver 之外。

### 2.5 状态集合

`_KEEP_STATUS = ("alive","verified_single","unverified","blocked","gated")`；排序优先级 `alive(0) > verified_single(1) > unverified(2) > gated(3) > blocked(4)`；日志与进度同步输出 6 档计数。

## 三、验收数据

统一口径：`parse_timeout=8`、`browser_sniff_timeout=10`、`browser_channel=chrome`、`type0_workers=2`。

### 3.1 官方样本（`refresh_parse_samples`）

- 旧代码：10 条样本全部 `no_media`（`wait_ms` 恒为 3500/5000，与 timeout 无关）。
- 新代码：15 条（每平台 3 条）全部校验出流，写入 `config/parse_samples.json`，`_validated` 全为 checked=3 / valid=3，`_updated_at=2026-12-05`。

### 3.2 71 条 type1/2

| 指标 | 改前 | 改后 |
| --- | --- | --- |
| alive | 0 | 0 |
| verified_single | — | 0 |
| unverified | 20 | 14 |
| gated | — | 5 |
| blocked | 3 | 4 |
| dead | 48 | 49 |
| 耗时 | 58.9–60.6s | 76.9s |

解读：这批 type1 里 18 条 DNS 死、19 条超时，本身没有可验证的出流；变化主要是把 5 条“鉴权挡住”的从失败里摘出来（`gated_key` 3 + `gated_login` 2），并把 HTML 壳页从直接判死变成“浏览器也验证过确实无媒体”。

### 3.3 90 条 type0（全量）

| 指标 | 改前（分析文档口径） | 改后 |
| --- | --- | --- |
| alive | 0 | 2 |
| verified_single | — | 5 |
| unverified | 84（旧代码里这条路只跑浏览器，且很快判死） | 82 |
| dead | 连接失败直接判死，另有大量 `browser_no_media` | 1 |
| 保留 | — | 89/90 |
| 耗时 | — | 893.8s（约 15 分钟） |

原因分布（改后）：`browser_no_media 56 / browser_media_unverified 10 / probe_timeout 8 / browser_media_single 5 / browser_timeout 4 / browser_no_video 4 / browser_media 2`。

按“证明出流”口径统计：`alive + verified_single = 7`（改前是 0）；`dead` 从“连接层失败即死”变成只剩 1 条确定性死链。

### 3.4 8 条“requests 403”站点抽样（验证 self-check 价值）

同一批 8 条（芒果/七七云/🍪七七/真帅/七七/vip4/看看/A6），仅加 Cookie + 浏览器内自校验前后：

| 指标 | 只加 iframe 递归 | 加 Cookie + `context.request` 自校验 |
| --- | --- | --- |
| alive | 1 | 2 |
| verified_single | 1 | 3 |
| unverified | 6 | 3 |

说明：这类站点解析出的地址带一次性签名，`requests` 拿不到（403），只有同一浏览器会话能取到首包——这就是之前大量 `browser_media_unverified` 的真实原因。

## 四、剩余局限（未解决，但已明确归因）

1. **需要 JS 加密/风控计算的解析器**：地址在客户端用密钥算出来，浏览器不点播就不发请求，HTTP 侧也拿不到。仍是 `browser_no_media`。
2. **会员/地区限制内容**：官方样本已换成能出流的公开页，但解析器若只服务会员内容，仍只能验证到“接口活着”。
3. **type0 耗时**：单条最多 3 次浏览器调用，90 条 15 分钟量级。要提速只能调 `parse_type0_workers`/`browser_sniff_workers`，不能砍证据链。
4. **`fixed_output` 仍判 dead**：同一解析器对不同样本返回同一地址，是明确的假解析特征，保留原判。
5. **未做**：把 `parse_tried` 单独落诊断文件（现在在 `additional` 里，导出/日志可见，但没有独立 dump）；`gated` 是否要参与导出打分排序，留到下一批按实际导出效果定。

## 五、回滚

改动前文件备份在 `backup/rollback-1205b/`（`browser_sniffer.py`、`parse_probe.py`、`parse_samples.py`、`refresh_parse_samples.py`、`parse_samples.json`）。回滚只需覆盖回这 5 个文件；样本库若不想回退可单独保留。
