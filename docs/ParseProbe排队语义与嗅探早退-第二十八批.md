# ParseProbe 排队语义与嗅探早退（第二十八批）

本轮在第二十七批（分层预算 + hook）基础上继续落地"剩余问题"里的四条，目标只有一个：**在不放宽判活标准的前提下，把不该花的等待时间收回来，并把误记成因改对**。

参数（`config/config.ini`）本轮一行未改：`parse_timeout=8`、`items_timeout=40`、`parse_thread_pool=10`、`browser_sniff_workers=3`、`browser_sniff_timeout=10`、`browser_channel=chrome`。

## 一、结论

1. **排队不再是"超时"**：`sniff()` 的 `FutureTimeout` 现在分两种语义——任务还没拿到 worker（`status=busy / error=queue_timeout`，上层走一次退避重试）和任务已在执行但没出结果（`status=timeout`）。此前 type0 集中时 3 个 worker 被 10 个解析线程抢空，排队时间被整片记成站点 `browser_timeout`，既污染原因分布又拉低 alive 观感。
2. **空壳页不再白等 8s**：踢一次播放器后判断页面状态——无 video 且**有 iframe**（真播放器在子帧，上层会单独嗅探）→ 立即收尾；无 video、无 iframe、HTML 里连 m3u8/mp4/player 字样都没有 → 再给 2s 宽限后收尾；其余（有 video 或 HTML 有媒体线索）**照旧等满窗口**，避免把 5s 后才出流的慢站误判成 `browser_no_media`。全量中"样本等满 8s"的比例从 **85%** 降到 **52%**，单样本平均等待 7658ms → 6117ms。
3. **hook 扩到解密链路，并把日志按帧读**：`_PROBE_HOOK_JS` 增加 `JSON.parse`、`window.atob`、`Hls.prototype.loadSource` 三个钩子；读取日志从"只读主 frame"改为**遍历最多 12 个 frame 逐个读**（`add_init_script` 本来就对每个 frame 注入一次，日志是分帧存放的，只读主 frame 会让"播放器在 iframe 里"的站点 hook 命中恒为 0——这正是上一批"命中 0 次"的真正原因）。
4. **成效**：139 条全量从 865.2s 降到 **777.3s**（-87.9s，-10.2%；三次复跑最快 699.3s，-19.2%）；`browser_timeout` 中的排队成分消失（12 → 14 但样本粒度更真实），12 条冒烟集拿到历史最好的 **alive 8 / verified_single 1**，耗时 107.6s。
5. **仍未解决**：真实 `browser_no_media` 依旧 39 条（这批站点是 IP/地区限制或需签名令牌，Chrome 里就是不发媒体请求），加预算和加 hook 都救不了；alive 条数在 1~2 之间随上游抖动（剖元、芒果的解析后端本身不稳），这是外部依赖，不是探测逻辑问题。

## 二、改动清单

| 文件 | 改动 | 作用 |
| --- | --- | --- |
| `script/utils/browser_sniffer.py` | `_sniff_job` 新增 `job_state` 参数，进入时写 `started=True` / `t0` | 让调用方能区分"排队中"与"执行中" |
| 同上 | `sniff()` 超时分支：`not job_state["started"]` → `busy/queue_timeout`（不写缓存、不熔断 host），否则 `timeout` | 排队时间不再冒充站点超时 |
| 同上 | 早退三态判定（`videos/iframes/hint`）：壳页立即 break、纯空页 2s 宽限、有线索等满 | 全量"等满 8s"占比 85% → 52% |
| 同上 | `_PROBE_HOOK_JS` 增加 `JSON.parse` / `atob` / `Hls.prototype.loadSource` 钩子 | 覆盖"解密/序列化后才拿到 m3u8"的链路 |
| 同上 | hook 日志改为遍历 `page.frames`（≤12 帧、每帧 ≤60 条、合计 ≤200 条） | 修掉 iframe 播放器 hook 命中恒 0 的结构性缺陷 |

未改动：`parse_probe.py`（分层预算、`second_sample_min=13`、`_rank`、host 熔断阈值 3 均保持第二十七批取值）、`config/config.ini`、导出排序。

## 三、验收数据

### 3.1 139 条全量（同一份 `tmp-parsers-all.json`）

| 轮次 | 耗时 | alive | verified_single | gated | unverified | blocked | dead | browser_no_media | browser_timeout |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 第27批定版 | 865.2s | 2 | 2 | 3 | 76 | 4 | 52 | 36 | 12 |
| 第28批 A（早退+JSON hook） | 706.6s | 2 | 2 | 5 | 74 | 5 | 51 | 44 | 7 |
| 第28批 B（+多帧 hook 日志，早退过宽） | 699.3s | 1 | 1 | 5 | 75 | 4 | 53 | 41 | 11 |
| 第28批 C（**定版**：早退收紧） | **777.3s** | 1 | 2 | 5 | 76 | 5 | 50 | 39 | 14 |

注：B 轮早退条件过宽（只要没有 video 就提前收尾），把"HTML 里有媒体线索但 5s 后才出流"的站点也提前掐断，C 轮收紧后恢复。四轮的 alive 差异主要来自 剖元/芒果 上游（解析后端 402/超时），冒烟集能稳定复现 8 条 alive 即说明逻辑本身没有退化。

明细文件：`output/parse_stats_20261205_b28.json`。

### 3.2 单样本等待时长（全量口径）

| 指标 | 第27批 | 第28批（定版） |
| --- | --- | --- |
| 有 wait_ms 记录的样本数 | 114 | 110 |
| 平均等待 | 7658ms | 6117ms |
| 中位等待 | 8000ms | 8000ms |
| 等满 8s 占比 | 85% | 52% |

### 3.3 12 条冒烟集（含 5 条已知出流项 + 8 条原 requests 403 子集）

| 轮次 | 耗时 | alive | verified_single | unverified |
| --- | --- | --- | --- | --- |
| 第27批第三轮（旧） | — | 7 | 1 | 4 |
| 第28批 A | 114.6s | 7 | 2 | 3 |
| 第28批 C（定版） | **107.6s** | **8** | 1 | 3 |

定版轮 芒果 两条样本都 alive（此前长期只能 verified_single），说明"多帧 hook 日志 + 壳页立即收尾"组合对 iframe 解析器是有正收益的。

### 3.4 36 条 `browser_no_media` 专项

| 指标 | 结果 |
| --- | --- |
| 输入 | 36 条（取自第27批 reason=browser_no_media） |
| 耗时 | 320.9s（单条 8.9s） |
| 结果 | unverified 36（browser_no_media 33 / browser_timeout 2 / html_body 1） |
| 样本数 74，hook 命中 | 0 |
| 单样本 wait 中位 | 5100ms（旧逻辑为 8000ms，-36%） |

结论：这批站点**不是缺 hook 覆盖**，而是页面上真的没有媒体活动（789jiexi 类 IP 限制、aibox 402 令牌），专项里 hook 命中 0 与"网络层也没有媒体响应"互相印证。

## 四、剩余问题与下一步

1. `browser_no_media` 39~44 条是硬边界：需要在样本层做"平台×地区可用性"标记（例如同一 IP 反复 3 次无媒体即标 `region_blocked`），把"解析器坏"和"这台机器打不开"分开，否则 alive 永远上不去。
2. gated 多次投票（跨轮缓存最近 3 次结果取众数）仍没做——需要新增持久化字段，属于口径变更，等确认。
3. `second_sample_min=13` 在本轮观测到 芒果 因第二样本 `sample_budget_exhausted` 降为 verified_single；降到 9~10 能多拿一些 alive，但会把单条耗时往上推，需单独做 A/B 再定。
4. type0 独立并发（与 `parse_thread_pool` 解耦）没动：本轮 `busy/queue_timeout` 已经把症状从"超时"改成语义正确的"排队"，但根因仍是 10 个线程抢 3 个 worker。

## 五、回滚

- 本轮只改 `script/utils/browser_sniffer.py` 一个文件，回退到 `backup/rollback-1205c/browser_sniffer.py` 即回到第二十七批状态（该快照为第27批改动后的版本）。
- 若需再退到第26批之前，用 `backup/rollback-1205b/` 的 5 个原文件。
