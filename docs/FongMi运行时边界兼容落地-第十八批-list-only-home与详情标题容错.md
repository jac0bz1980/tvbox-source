# FongMi 运行时边界兼容落地（第十八批）：list-only home 与详情标题容错

日期：2026-12-03

本轮是第十七批“搜索空结果 → partial”之后的继续优化，目标不是放宽 verified/730，而是继续减少 B 层和详情层的 false negative。

## 1. 本轮改动

### 1.1 只有首页 list、没有 class 的 home 不再判死

`script/vendor/spider_doctor/core/checker.py::check_home()`

- 旧逻辑：`class` 为空就 fail，即使 `list` 非空。
- 新逻辑：
  - `class` 为空且 `list` 为空 → 仍 fail；
  - `class` 为空但 `list` 非空 → `home` 判 ok，`sample["home_list_only"]=True`，detail 标记“仅首页列表，无分类”；
  - `class` 非空但条目缺 `type_id/type_name` → 仍 fail。

`script/vendor/spider_doctor/core/pipeline.py` 的 py/js 两条路径移除“home 有 list 无 class 就强制 h.ok=False”。分类层本来就会因为 `classes` 为空而 `skipped`，不会伪造 category 通过。

效果边界：`home` 位变为 ok、`category` 仍为 nt，B 层从 `00` 变为 `10`；U=7 时 level 从 700 变 720，**不会变成 730**。严格导出阈值仍是 700，不改变收录范围，只修正等级含义。

### 1.2 detail 标题为空、播放信息完整时不再直接 fail

`script/vendor/spider_doctor/core/checker.py::check_detail()`

- 旧逻辑：`vod_name` 为空立即 fail。
- 新逻辑：
  - `vod_play_from` 或 `vod_play_url` 缺失 → 仍 fail；
  - 两者都有、线路可拆出有效集，即使 `vod_name` 为空 → detail ok，sample 标 `name_missing=True`，detail 文本标“标题为空”；
  - 播放仍然要走 `_verify_play`，没有因为放宽标题而跳过真实可达性复核。

这样不会把“没有标题也没有播放信息”的空壳详情放进来；只救“标题缺失但播放结构完整”的源。

## 2. 全量回归（r9）

- 命令：`python -u -m script.main --mode once`
- 日志：`output/regression-20261203-155-r9.log`
- 总耗时：981.9 秒；退出码 0。

### 2.1 探测

- Filter 后：`cms=70, csp=977, lives=161, parses=155`。
- ScriptProbe：输入 741，输出 741；`A=375 B=59 C=73 D=233`，可用 375。
- ScriptProbe 本轮真测活 384：`A=50 B=59 C=73 D=202`；缓存/透传 357：`A=325 D=31`。
- ParseProbe：155 → 64；`alive=1 unverified=60 blocked=3 dead=91`。
- LiveProbe：161 → 134；可用 118，本地代理 15，被拒 1，失效 24，非法 3。
- VideoProbe：777 输入 / 21 测速 / 1 流畅；`failed=11, ok=1, below_threshold=9`，嗅探命中 9/9。
- FourKProbe：30 探测 / 确认 2；`ok=2, insufficient_sample=18, label_only=2, none=7, unsupported_encoding=1`。

### 2.2 导出

- `full.json`：2633/70/64/134。
- `tvbox.json`：356/39/50/0。
- `clean.json`：261/53/50/0。
- `partial.json`：310/53/50/0。
- `4k.json`：24/0/50/0。
- `js.json`：11/0/50/0。
- `py.json`：250/0/50/0。
- `cms.json`：0/18/50/0。
- `tiny.json`：34/1/50/0。

`partial.json` 比 `clean.json` 多 49 个 csp，cms 相同；49 条全部是 `level=630` 的 partial，没有把 630 放进 `clean`，也没有产生新的 730。

### 2.3 缓存侧观察

按 r9 时间阈值读取 `probe_cache.jsonl`，本轮 fresh 结果中 `home=ok / category=nt` 有 10 条，就是本轮 list-only home 被修正为可浏览的源；它们没有 category 通过，因此不会成为 730。

### 2.4 错误

- serialization=0
- AttributeError=0
- RuntimeUnsupported=0
- RuntimeContractError=0
- RuntimeTimeout=4
- timeout>50s=3
- SyntaxError=4
- KeyError=2
- Traceback=0
- 写锁失败=0

r8 与 r9 的源列表、网络状态不同（csp 978→977、cms 72→70），fresh A 47→50、B 53→59、C 82→73 只能看方向，不能当严格 A/B。

## 3. 结论

1. 本轮只改 B 层和详情层的“可浏览/详情结构”判据，`verified` 与 730 条件未动。
2. list-only home 现在能正确进入 B 层 `home ok + category skipped`，不再被当成 home fail。
3. detail 标题缺失但播放信息完整的源不再被一票否决；实际能否播放仍由真实复核决定。
4. 仍不建议直接放大 4K `sample_limit`：r9 的 `insufficient_sample=18` 主要是单站打开样本不足，不是总目标数不足。
5. 下一批可继续评估 parse type=0 的 `browser_no_video` 媒体证据（目前仍保守归 unverified），以及详情缺少 `play_from` 的情况；两者都需要先统计真实样本再放宽。
