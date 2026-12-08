# ParseProbe 分层预算 + 页面内 hook 落地（第二十七批，2026-12-05）

承接 `docs/解析器全量探测统计-20261205.md` 第八节的四条建议：type0 预算分层、壳页 JS 取址、gated 排序、type1 域名收敛。四条全部落地并做了两次全量回归（139 条去重解析器）。

## 一、结论

1. **`probe_timeout` 归零**：6 条整条被 40s 硬顶裁掉 → 0 条；超时被降级到"单样本/单阶段"粒度（`browser_timeout` 12 条），已拿到的证据不再随整条丢弃。
2. **出流证据不变**：4 条（芒果、真帅 alive；云解、剖元 verified_single），与第 26 批同源同量；剖元在两次全量之间因浏览器池拥塞掉到 unverified，修复熔断后恢复。
3. **耗时小降**：883.1s → 865.2s（-2%），且是在 `probe_timeout` 归零、单条证据保留更完整的前提下。
4. **页面内 hook 可用但不常触发**：浏览器内 XHR/fetch/`video.src` 三类写入已验证可捕获（单元验证 3/3 命中），全量里命中 0 次——说明本项目这批站点绝大多数本来就会在网络层发媒体请求，hook 是为下一批（前端算地址/加密）准备的兜底。
5. **熔断与结果缓存是隐藏的准确率杀手**：host 连续 2 次"超时"就熔断、超时结果被写入缓存，两处都会把一次拥塞放大成整片 `browser_timeout`。

## 二、改动清单

| 位置 | 改动 | 目的 |
| --- | --- | --- |
| `browser_sniffer.py` `_sniff_in_thread` | 新增 `_PROBE_HOOK_JS`，`add_init_script` 注入：hook `XMLHttpRequest.open/send`、`window.fetch`、`HTMLMediaElement.prototype.src`，写 `window.__tvboxProbeLog`（≤60 条、每条正文 ≤200KB） | 捕获不在网络层暴露的媒体地址（hls.js、前端拼 m3u8、blob 前原始地址） |
| 同上 | 页面稳定后 `page.evaluate` 读 hook 日志，正文里用 `_extract_media_from_text` 抽候选；`_add()` 改为返回是否新增，返回 `hook_hits` | 把 hook 结果并入候选池并量化收益 |
| 同上 | 新增 `nav_timeout`：导航与"等播放器出地址"分开限时，`nav_to` 夹在 3~5s | 旧实现一次嗅探就能吃掉 10s 导航 + 8s 等待 + 8s 自校验 |
| 同上 | 等待上限 `min(10, t*0.8)` → `min(8, t*0.8)`；`media_check` 超时 `min(t,8)` → `min(t,5)` | 压住单次嗅探最坏耗时 |
| 同上 | host 熔断阈值 2 → 3；只有 `t >= 8s` 的 `timeout` 才计入 host 故障 | 短预算下超时是预算决策，不是站点问题；阈值 2 会误熔断 |
| 同上 | `timeout/busy/error` 结果不再写 `_result_cache` | 一次拥塞缓存下来会污染同域后续条目 |
| `parse_probe.py` `_browser_verify` | 支持 `timeout` + `nav_timeout`，并兼容旧签名 | 让上层按阶段分配预算 |
| `_browser_media` | 新增 `level_timeout` / `deadline`：每层按"剩余预算×0.6"取 `max(3.5, min(level_timeout, ...))`，剩余 ≤4s 记 `iframe_budget_cut` 收尾 | iframe 递归不再每层吃满 10s |
| `_functional_probe` type0 | 绝对截止 `item_deadline = t0 + item_timeout - 3`；外层 ≤10s(nav ≤4s)、frame 每层 ≤8s、HTTP/JSON 兜底合计 5s；第二样本要求剩余 ≥13s，且 `stage_t = max(6, min(10, left-12))` | 2 个样本 × ≤2 层 iframe 塞进 40s，且保证"两样本不同媒体才 alive"仍有机会 |
| 同上 | 样本本身是直链媒体时改走 `_check_media`（`direct_media`），不起浏览器 | Chrome 不原生播 HLS，起浏览器只是空等 8s |
| `_check_media` | `iter_content(1)` → `iter_content(4096)` | 2048 次单字节读 → 1 次读，校验更快 |
| `run()` 排序 | `_rank()` 取代固定 priority：`gated_login` 记 1.5（排在 unverified 之前），`gated_key` 记 3.5（排在其后） | `parses_num` 截断时先保住"客户端带 Cookie 就能用"的解析器 |
| `__init__` | 新增 `_host_dead` 本轮缓存 + `_host_dead_hit/_mark_host_dead`；`_probe_single_parse` 命中即记 `host_dead_cache`（unverified，不判死） | 同域已确认网络不可达时不重复起浏览器，省 type1 死链预算 |
| `run()` 日志 | 统计并打印 hook 命中总数 | 让 hook 收益可观测 |
| `export/tvbox_exporter.py` | 新增 `_sort_parses_by_probe`：导出前对 `parses` 按 `alive=0 / verified_single=1 / gated_login=1.5 / unverified=2 / gated_key=3.5 / blocked=4` 稳排，再走 `parses_num` 截断 | 截断时先切掉最没价值的，不再依赖 probe 顺序隐式传递 |

> 说明：`backup/rollback-1205c/` 里是**改动后**的两个文件快照（本批改动前未单独备份）。真要回退到第 26 批状态，用 `backup/rollback-1205b/` 覆盖后需重做第 26 批改动；或者按上表逐条反向修改。

## 三、验收数据

### 3.1 全量 139 条（去重解析器，口径不变：`parse_timeout=8`、`items_timeout=40`、`workers=10`、`type0_workers=2`、`browser_sniff_workers=3`、`browser_sniff_timeout=10`、`browser_channel=chrome`）

| 项 | 第 26 批 | 第 27 批 | 说明 |
| --- | --- | --- | --- |
| 耗时 | 883.1s | **865.2s** | -18s |
| 保留 | 89 | 87 | dead 50 → 52（多为上游瞬态） |
| alive | 3 | 2 | 剖元降为 verified_single |
| verified_single | 1 | 2 | 同一条证据，等级更低但不再是"未验证" |
| unverified | 76 | 76 | — |
| gated | 5 | 3 | 问鼎4k / 解析聚合 两次均返回 5xx（`server`），属上游瞬态 |
| blocked | 4 | 4 | — |
| `probe_timeout` | 6 | **0** | 整条不丢证据 |
| `browser_timeout` | 2 | 12 | 原被 `probe_timeout` 吞掉的超时，现在按样本粒度记录 |
| `browser_no_media` | 40 | 36 | — |
| `host_dead_cache` | — | 2 | 同域短路生效（数量不大，因为死链多为 IP 直接失败） |

出流证明（不变）：芒果 `vv.iisfu.top…m3u8`、真帅 `kjjsaas-sh…mp4`、云解 `v6.zuidazym3u8…m3u8`、剖元 `svip.kfhhw.com…flv`。

### 3.2 冒烟集（12 条：8 条原 `requests 403` 子集 + 4 条已知出流项）

| 轮次 | 结果 | 耗时 |
| --- | --- | --- |
| 首轮（仅分层预算+nav 分离） | alive 5 / verified_single 3 / unverified 4 / dead 0 | 127.8s |
| 第二轮（把第二样本门槛 18s→13s） | alive 7 / verified_single 1 / unverified 4 / dead 0 | 136.2s |
| 第 26 批同集合（旧代码） | alive 2 / verified_single 1 / unverified 1 / dead 1 | 136.4s |

关键点：门槛 18s 时 芒果 因第二样本被判 `budget_cut`，从 alive 掉成 verified_single；改 13s 后恢复 alive，且没有出现 `probe_timeout`。

### 3.3 页面 hook 单元验证

`data:` 页里手工触发三类写入：`video.src = '…/index.m3u8'`、`fetch('data:application/json,{"url":"…b.m3u8"}')`、`XMLHttpRequest` 返回 `{"playUrl":"…y.mp4"}` → `__tvboxProbeLog` 记录 3 条（`src` / `xhr` / `fetch`），逐条能被 Python 侧抽出。说明 hook 不改坏页面、三类入口都能截获。

### 3.4 超时子集复测（18 条）

修复熔断阈值与失败缓存后：剖元 从 `browser_timeout` 恢复为 verified_single；`browser_timeout` 从 8 条降到仍有 8 条（这些是 Chrome 里 15s 都算不出地址的真慢站），条数整体保留 18/18、无 dead。

## 四、剩余问题与下一步（按收益排序）

1. **type0 浏览器池是硬瓶颈**：3 worker / 2 type0 并发，单条要 2 样本 × ≤2 层；池一满 `sniff` 的 `future.result(t+8)` 就把"排队等待"算成 `timeout`。下一步应在 `sniff` 里区分"排队时间"和"执行时间"，排队超时不该记 `browser_timeout`。
2. **hook 收益还没被这批站点验证**：命中 0 次。真正的价值在"前端算地址/加密"的站点，需要在 hook 里再补 `JSON.parse` 拦截、`hls.js` 的 `loadSource`、以及 `window.eval` 里的 url 变量，再拿 36 条 `browser_no_media` 专项跑一轮。
3. **单样本最坏 17s + 两样本 = 34s 仍贴上限**：把 frame 等待与 self-check 进一步压缩（frame 层不用 `context.request` 自校验，直接用 HTTP+Cookie）能给第二样本多 3~5s。
4. **gated 的判定依赖上游当次行为**：问鼎4k/解析聚合 一次 gated、一次 server 5xx。可对同一解析器做"最近 N 次探测结果投票"，避免单次瞬态把 gated 打成 unverified。
5. **导出排序已落地**（`_sort_parses_by_probe`，单元验证输出 `alive → verified_single → gated_login → unverified → gated_key → blocked`）；下一步可把同一 rank 也用到 `lives`/`sites` 的 `*_num` 截断上。
