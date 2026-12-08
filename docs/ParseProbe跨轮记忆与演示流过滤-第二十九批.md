# ParseProbe 跨轮记忆与演示流过滤（第二十九批）

第二十八批文档第四节列了四条"下一步"，本轮按它们逐条落地，并在实测里又发现一个**假阳性来源**（解析器 demo 页里的公开测试流），一并修掉。

`config/config.ini` 依然一行未改。新增两个行为开关走环境变量：`TVBOX_PARSE_MEMORY`（默认开）、`TVBOX_PARSE_SECOND_MIN`（默认 10）。

## 一、结论

1. **`browser_no_media` 被拆开了**：同一"解析器域名 × 官方平台"连续 3 轮完全没有媒体活动，原因改记 `region_blocked`（状态仍是 unverified，绝不判死）。本轮全量 39 条 `browser_no_media` → **30 条 `browser_no_media` + 19 条 `region_blocked`**，第一次把"解析器坏"和"这台机器打不开该平台"分开。
2. **发现并修掉一个假阳性**：芒果 的 qq 样本 `frame_fallback` 拿到的是 `test-streams.mux.dev/x36xhzz/x36xhzz.m3u8`（公开演示流），却被当成真实出流，一度贡献一条 `verified_single`/`alive`。现在 `_check_media` 与 `frame_fallback` 分支都会识别 demo/测试流并返回 `demo_media`。修完之后 芒果 从 verified 掉回 unverified——**alive 数字变小了，但是真的**。
3. **第二样本门槛 13s → 10s**（A/B 各两轮，12 条冒烟集）：10s 组 alive 6/6，13s 组 alive 5/5，且更快（96s、97s vs 102s、116s）。门槛下沉后第二样本更早开始，用的是同一 `item_deadline` 内的剩余预算，不增加单条硬上限。
4. **gated 抗瞬态投票已实现但本轮未触发**：最近 2 轮一致为同一 gated 原因、本轮只是 5xx/超时这类瞬态时，沿用历史 gated 结论并记 `parse_vote=carried`。本轮问鼎4k、解析聚合 都没再抖，所以 `c=gated沿用=0`——这是"没坏所以没用上"，不是没生效（单元测试已验证）。
5. **导出排序补了一档**：`region_blocked` 排在普通 unverified 之后、gated_key 之前（2.6），`parses_num` 截断时先切掉已确认打不开的。

## 二、改动清单

| 文件 | 改动 | 作用 |
| --- | --- | --- |
| `script/service/probe/parse_verdict_store.py`（新增） | `ParseVerdictStore`：JSON 持久化 `region`（host×platform 计数）与 `votes`（最近 3 轮结论）；原子写、坏文件降级、条目数上限 800 | 跨轮记忆的唯一落地载体 |
| 同上 | `region_count(ttl_days=7)`：超过 7 天无新观测自动过期 | 平台恢复后能被重新测到，避免永久失明 |
| `script/service/probe/parse_probe.py` | `_apply_verdicts()`：出流即清计数；官方平台样本无媒体才计数；≥3 轮改 `region_blocked`；瞬态失败 + 历史一致 gated 时回填 gated | 归因与抗瞬态 |
| 同上 | `_functional_probe` 样本排序：`region_blocked` 的平台往后排（只换顺序不删样本） | 少在空平台上白花预算 |
| 同上 | `_DEMO_MEDIA_RE` / `_is_demo_media()`，`_check_media` 首判 + `frame_fallback` 前拦截 | 去掉演示流假阳性 |
| 同上 | `second_sample_min` 默认 13 → **10**，可用 `TVBOX_PARSE_SECOND_MIN` 覆盖 | 更早开第二样本，拿更多 alive |
| 同上 | `run()` 末尾落盘记忆并打印 `region_blocked` / `gated沿用` 计数 | 可观测 |
| `script/service/export/tvbox_exporter.py` | `_parse_rank` 增加 `unverified+region_blocked → 2.6` | 截断顺序更合理 |
| `script/tools/seed_parse_verdicts.py`（新增） | 用历史全量统计给记忆打底，按"每轮每 key 一次"去重 | 不必等三轮才生效 |

## 三、验收数据

### 3.1 139 条全量

| 轮次 | 耗时 | alive | verified_single | unverified | gated | blocked | dead | browser_no_media | region_blocked |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 第28批定版 | 777.3s | 1 | 2 | 76 | 5 | 5 | 50 | 39 | — |
| 第29批（含跨轮记忆，未含 demo 过滤） | 812.5s | 2 | 2 | 76 | 5 | 5 | 49 | 27 | 22 |
| 第29批定版（+ demo 过滤 + 门槛 10s） | 811.3s | 1 | 1 | 76 | 5 | 5 | 51 | 30 | 19 |

耗时差异属上游噪声带（近五轮 700~812s）。**关键结构变化是原因分布**：`browser_no_media` 从 39 降到 30，多出的 19 条被标成 `region_blocked`——这 19 条（欢雨、M1907、M3U8解析、盘古、嗷呜、jx、冰豆、8090、999、CK、全民、随便2、789、线路NX、🍊线路4、七哥、羽路均沾 …）是"三个平台样本、三轮都零媒体活动"，靠加预算已经救不回来。

### 3.2 演示流过滤

| 项 | 改动前 | 改动后 |
| --- | --- | --- |
| 芒果 qq 样本 | `frame_fallback` → `test-streams.mux.dev/x36xhzz/x36xhzz.m3u8`（计为出流） | `demo_media`，不计出流 |
| 芒果 状态 | alive / verified_single（含假出流） | unverified（`browser_media_unverified`） |
| 12 条冒烟集 alive | 8（含 1 条假） | 5（去掉假的一批后，另 2 条因上游抖动掉出） |

冒烟集 alive 从 8 掉到 5 并非全是 demo 的功劳：同一轮里 剖元 出现 `browser_media_unverified`、芒果 第二条 `probe_timeout`，都是上游抖动（近三轮这两家的响应时间在 18~38s 之间跳）。

### 3.3 第二样本门槛 A/B（12 条冒烟集，各两轮）

| 门槛 | 第1轮 alive/耗时 | 第2轮 alive/耗时 |
| --- | --- | --- |
| 13s | 5 / 101.7s | 5 / 116.3s |
| **10s** | **6 / 95.7s** | **6 / 96.9s** |

### 3.4 跨轮记忆机制验证

- 单元：`region_count=2` 的 host + 一条 `browser_no_media` → 输出 `region_blocked`、`parse_region_rounds=3`、状态保持 unverified；
- 单元：历史 2 轮 `gated_key` + 本轮 `blocked/server` → 回填 `gated/gated_key`、`parse_vote=carried`、置信度 70；无历史的新域名不受影响；
- 种子：`parse_stats_20261205_b27.json` + `_b28.json` 打底后 `region` 37 个 key（29 个 count=2）、`votes` 82 个 URL；
- 导出排序：`a, v, gl, u, rb, gk, b`（alive → verified → gated_login → unverified → region_blocked → gated_key → blocked）。

## 四、剩余问题与下一步

1. `region_blocked` 目前只统计官方平台样本。type1/2/3 用 CMS 页做样本的那批没有"地区"含义，仍归在 `browser_no_media`/`media_html` 里，暂无更好归因。
2. 全量耗时仍在 800s 上下：type0 里 5 条以上单条就要 17~40s（解析la 40s、芒果 33s、羽路均沾 23s），这些是"解析链本身慢"，只能靠降 `item_timeout` 或砍样本数换时间，会伤准确率，暂不动。
3. gated 投票只覆盖"gated → 瞬态失败"，没有覆盖"gated → 换成另一种 gated"（比如 gated_key 变 gated_login），因为那通常是上游真的改了规则。
4. 记忆文件会随订阅源换域名增长，已加 800 条上限；若要长期跑建议后面接个定期清理或按 TTL 删除。
5. 样本刷新（`refresh_parse_samples`）仍未纳入定时任务：`browser_no_media` 里有一部分其实是样本页失效，刷样本比调探测更有效。

## 五、回滚

- 本轮 4 个文件快照在 `backup/rollback-1205e/`（`parse_probe.py`、`parse_verdict_store.py`、`tvbox_exporter.py`、`seed_parse_verdicts.py`）。
- 只想去掉跨轮记忆：设 `TVBOX_PARSE_MEMORY=0`（或删 `output/cache/parse_verdicts.json`），其余逻辑照常。
- 只想回退第二样本门槛：设 `TVBOX_PARSE_SECOND_MIN=13`。
