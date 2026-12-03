# FongMi 运行时边界兼容落地（第十七批）：搜索空结果与 partial 收敛

日期：2026-12-03

本轮目标：复核与 FongMi/TV 的运行时边界，并继续降低“源实际能看能播、但被搜索弱项压死”的 false negative；同时确保不会把搜索坏但能播的源升级成 730 全通。

## 1. 边界复核结论

对照 FongMi `chaquo/src/main/python/app.py` 的桥接层：

- `homeContent / homeVideoContent / categoryContent / detailContent / searchContent / playerContent / action` 都走 `encode_json()`，只接受 `dict/list`；`liveContent` 额外允许 `str`；`isVideoFormat / manualVideoCheck` 只接受 `bool`。
- `categoryContent(tid, pg, filter, extend)` 的 `filter` 是布尔值，`extend` 是 JSON 对象；本项目的 `PyRuntime.category_content()` 已经固定传 `True` 和原生 `dict`。
- `searchContent(key, quick, pg="1")` 始终带第三参；本项目的 Python/JS 调用都已补齐。
- `playerContent(flag, id, vipFlags)` 的 `vipFlags` 是 JSON 数组；本项目传 `[]`。
- `action(action)` 同样要求 `dict/list`；本项目 `_OBJECT_RESULT_LABELS` 已包含 `action`。
- `init()` 的返回值被 FongMi 忽略；本项目也不把 init 返回值当成步骤结果。

结论：**本次测活误差不在运行时桥的返回值契约上**。仍然未做的运行时边界是：真实 9978 proxy 服务、`openStream` 真流式、JS/Python `ws/connect`、JS `buffer=1` 的 Uint8Array、Cookie 的 Path/Secure/HttpOnly/SameSite、`play_headers` 缓存迁移。这些是后续兼容项，不是本轮测活准确度的主因。

## 2. 本轮改动

### 2.1 搜索空列表不再按 fail 处理

`script/vendor/spider_doctor/core/checker.py::check_search()`

- 合法空结果（`{"list":[]}` 或裸 `[]`）→ `skipped`，`search` 归一为 `nt`，并保留 `search_outcome=empty`。
- 裸 JSON 数组现在是合法返回；非空数组按条目校验 `vod_id/vod_name`。
- 非法 JSON、空白响应、条目缺字段仍然 `fail`，不会把坏搜索放成 partial。
- 这样区分了“接口成功但默认词没有样本”和“搜索代码/接口真的坏了”。

### 2.2 partial 接受 search=nt/fail

`script/service/probe/score.py::compute()`

- `partial = detail_ok and play_ok and search_state in (STATE_NT, STATE_FAIL)`。
- 新增 `partial_reason`：`search_not_tested`（searchable=0、关闭搜索、空列表）或 `search_failed`（搜索接口报错/超时）。
- `verified` 条件完全不变；`probe_level` 公式不变；`usable` 不变。
- 只有 `allow_partial=true` 的 `partial.json` 会收录这些源；`clean/tvbox/py/js/cms/4k/tiny` 等严格任务仍要求 700，不会把 630 的 partial 混进严格档。

`script/service/probe/script_probe.py::_mark()`

- 写入 `probe_partial_reason`，便于后续按“搜索未测/搜索失败”分别统计，不再只看一个 partial 布尔值。

## 3. 最终回归（r8）

- 命令：`python -u -m script.main --mode once`
- 日志：`output/regression-20261203-155-r8.log`
- 总耗时：977.9 秒；退出码 0。

### 3.1 输入与探测

- Filter 后：`cms=72, csp=978, lives=161, parses=155`。
- ScriptProbe：输入 743，输出 743；合计 `A=382 B=53 C=82 D=225`，可用 382。
- ScriptProbe 本轮真测活 379（A=47），缓存/透传/跳过 364（A=335）。r7 与 r8 的源列表和网络状态不同，不能把 A 数变化当成严格 A/B。
- ParseProbe：155 → 62；`alive=2, unverified=57, blocked=3, dead=93`。
- LiveProbe：输入 161，保留 133；可用 118，本地代理 15，失效 25，非法 3。
- VideoProbe：输入 782，测速 22，流畅 1；`ok=1, failed=13, below_threshold=8`，嗅探命中 8/8。
- FourKProbe：探测 30，确认 4K=3；`ok=3, insufficient_sample=18, label_only=1, none=8`。

### 3.2 导出

- `full.json`：csp=2540 cms=78 parses=62 lives=133。
- `tvbox.json`：342/42/50/0。
- `clean.json`：263/60/50/0。
- `partial.json`：307/60/50/0。
- `4k.json`：25/0/50/0。
- `js.json`：10/0/50/0。
- `py.json`：253/0/50/0。
- `cms.json`：0/15/50/0。
- `tiny.json`：34/1/50/0。

`partial.json` 比 `clean.json` 多 44 个 csp，cms 数量相同。多出的条目都是 `DPS:110 HC:11 level=630`：详情与播放已通过，搜索未证实或搜索失败。严格档 `clean` 的 263 没有被这批 partial 抬高；`verified/730` 也没有增加。

### 3.3 错误

- serialization=0
- AttributeError=0
- RuntimeUnsupported=0
- RuntimeContractError=0
- RuntimeTimeout=5
- timeout>50s=3
- SyntaxError=1
- KeyError=2
- Traceback=0
- 写锁失败=0

## 4. 结论与剩余空间

1. 本轮把“搜索空列表/搜索接口失败但详情播放可用”的源从 failed 移到 partial，且没有动 verified 判定；这是目前减少 false negative 最安全的一刀。
2. 严格导出不变，partial 是独立档；不会出现“搜索坏但 730 全通”的回归。
3. 下一批若要继续提高测活准确度，优先级建议：
   - `parse_probe` 的单样本已校验媒体是否要单独标 `single_sample`，而不是继续叫 insufficient_samples；这只影响解析器档，不影响 730。
   - `check_home` 的 class 空但 list 非空是否放宽为“可浏览但不可分类”；只影响 B 层。
   - `check_detail` 的 `vod_name` 空是否放宽；需要先统计真实 false negative，避免放行坏源。
   - 4K 的 `insufficient_sample` 仍主要是样本/片名命中率问题，不宜直接放大 `sample_limit`。
4. 运行时边界仍建议按原路线补齐 9978 proxy、openStream 真流式、ws/connect、JS buffer=1、Cookie 属性和 play_headers 缓存；它们不参与本轮的搜索/partial 判定，但会影响“真播放”覆盖度。
