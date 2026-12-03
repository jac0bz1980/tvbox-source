# FongMi 运行时边界兼容落地（第十六批）：测活准确度落地

本轮按《对齐度与测活准确度分析》把 P0/P1/P2 项全部落到代码，重点不是继续改运行时协议，而是修正判定层、采样层和解析器回退。

## 1. P0：评分三态与 partial 导出

`script/service/probe/score.py::compute()` 在原有 `level` 公式不变的前提下新增：

- `verified = usable`：detail/play/search 三步全 ok；
- `partial = detail ok && play ok && search == nt`：播放已实测，搜索明确未测；
- `unverified = detail ok && 非 verified/partial && play/search 都在 ok/nt`；
- `tier = verified | partial | unverified | failed`。

`partial` 只收“播放已确认”的源，避免把 parse/jx 未验证播放混进可用池。

导出侧：

- `ExportTaskItem` 新增 `allow_partial: bool = False`；
- `exporter_helper.load_export_tasks()` 读取 `allow_partial`；
- `tvbox_exporter.filter_by_probe_level(..., allow_partial=False)` 在任务显式开启且 `probe_tier=partial` 时允许越过 `probe_level`；
- `config/export.json` 新增 `partial.json`（`probe_level=700, allow_partial=true`），严格档任务行为不变。

## 2. P0：整源超时保留部分结果

`pipeline.py`：

- 新增 `_ProgressSteps(list)`，每次 `append` 自动把当前 `SiteReport` 回传；
- `probe_site(..., progress_cb=None)` 把 `rep.steps` 替换为带回调的列表；
- py home 在 `homeContent` 已返回 class/list 时跳过 `homeVideoContent`，避免低配源把 15~20s 耗在首页推荐位；
- py 单步预算 `step_timeout=max(12, min(30, timeout*0.6))`，并受整源 `deadline` 约束；
- 单步超时重启运行时只重试当前步骤；剩余预算不足 `1.3*step_timeout` 时不再重启，直接保留超时结果；
- 分类最多试前 3 个 `type_id`，首个有条目即停；某次 `RuntimeTimeout` 后不再换分类（运行时已 broken，换分类只会立即失败）。

`script_probe.py`：

- `_site_worker` 每完成一步向父 Pipe 发 `("partial", 快照)`；
- `_run_one` 改为循环收消息，超时且有 partial 时回传 partial，并标记 `partial_timeout/partial_msg`；
- 子进程异常但已有 partial 时同样保留，标记 `partial_error`；
- `_mark` 写 `probe_verified/probe_partial/probe_tier`，`probe_status` 为 `ok/partial/grade`，超时 partial 为 `timeout_partial`；
- `probe_cache._BAD_PROBE_STATUS` 加入 `timeout_partial`，避免超时部分结果被当可复用缓存。

## 3. P1：parse/jx 通用解析器回退

`official_parser.py` 新增：

- `_generic_candidates(limit=2)`：不再要求 platform flag 匹配，按解析器状态排序取前 N 个 type=1/2/3 解析器；
- `resolve_generic()`：非官方页/官方页无专用 parser/官方 parser 全失败时，逐个试通用 parser，结果按 `generic|page` 独立缓存；
- `resolve_any()`：官方平台优先，失败后走通用回退；页面非法/私网直接返回。

接入点：`pipeline._verify_play()`、`script_probe` 父进程补解析、`video_probe`、`t4_probe`、`fourk_probe` 的 fresh resolve。

## 4. P1：解析器 H.264/HLS 验证

`browser_sniffer.py`：

- 优先 `channel="chrome"` 启动系统 Chrome（带 H.264/AAC），失败回退 Playwright Chromium；
- 页面内用 `video.canPlayType()` 检测 `codec_h264/codec_hls`；
- 有 video 元素但两种编码都不支持时，`status=codec_unsupported`，不再笼统记 `no_media`。

`parse_probe.py`：

- type=0 的 tried 记录 `codec_h264/codec_hls`；
- `codec_unsupported` 返回 `unverified: browser_codec_unsupported`，不判死；
- `parse_browser_codec_h264/parse_browser_codec_hls` 落盘到 `parse_additional`。

## 5. P2：分类与搜索采样

- `pipeline` 的 py/js 分类都改为最多试 3 个 `type_id`，避免首个空壳分类误判；
- `SiteDef` 新增 `searchable`，`_to_site_dict` 透传；
- `searchable=0` 时 `do_search=False`，显式补 `search: skipped("searchable=0，未测搜索")`，让 detail/play 已验证的源进入 `partial` 而不是被 search 失败压死；
- `check_search` 的 sample 增加 `search_outcome=ok|empty|bad_items`；
- 新增 `[spider_probe] search_words=电影,剧`：仅当首个搜索词返回空列表且 detail/play 已实测通过时按序回退，避免对所有死源多花搜索预算。

## 6. P2：4K 状态与并发

`fourk_probe.py` 新增 `additional["4k_verdict"]`：

- `confirmed`：实测 `is_4k=true`；
- `absent`：采样足够且 `4k_status=none/label_only`；
- `unconfirmed`：`no_media/insufficient_sample/resolver_error/unsupported_encoding/ffprobe_missing/phase_timeout`；
- `skipped`：主动跳过（CMS/网盘/jar/线路过滤/sample_limit）。

这样报告和导出可以区分“没有 4K”和“这次没测到 4K”，不再把采样不足当成 absent。

## 6.1 回归中补的序列化修复

r4 全量回归在脚本探针收尾阶段出现 20+ 条 `TypeError: cannot pickle 'generator' object`：部分源把生成器放进 play/detail 返回，沿用到 `play_candidates_all` 或 `StepResult.sample`，父进程 `conn.send(asdict(rep))` 时失败，整条结果被丢弃。`script_probe.py` 新增 `_plain_snapshot()`：dataclass 按字段递归，list/tuple/set 递归，生成器物化（上限 2000 项），未知对象转字符串；`_site_worker` 的 partial/ok 回传和 inline 退化路径全部改用它。r6 中该错误为 0。

## 6.2 跨进程写锁

`runner.mjs::writeJsonAtomic` 与 `py_base._write_json_atomic` 都加了同目录 `<file>.lock` 排他锁（O_EXCL / `wx`），锁内完成 tmp 写入和 rename；锁超过 10s 视为陈旧并清理，8s 超时放弃本次写入。它保证 `cookies.json`、`net_cache.json`、`local.json` 不会出现半截文件，但仍是各进程整体快照覆盖，不是按键合并。

## 7. 验证

- `python -m compileall -q script` 通过；
- `node --check script/vendor/node_runner/runner.mjs` 通过；
- 定向验证：
  - `partial` 评分：home/category nt + detail/play ok + search nt → `level=620, tier=partial`；
  - `filter_by_probe_level(..., allow_partial=True)` 对 620 放行，严格模式剔除；
  - 合成慢源 `home ok → category sleep 20s`，`ScriptProbe(timeout=6)` 返回 `partial_timeout=True` 且 steps 保留 home；
  - 通用解析器：非官方页在无 platform flag 时返回 `platform=generic`；
  - 配置加载 `search_words=['电影','剧']` 正常；
  - `_plain_snapshot`：dataclass 内嵌生成器、list 内嵌生成器均可序列化，`pickle.dumps` 通过；
  - 跨进程 JSON 写锁：8 个进程各写 20 次同一文件，最终 JSON 可解析，`.lock` 不残留。
- 全量回归：`output/regression-20261203-155-r6.log`（最终轮，920.3s，退出码 0；r4 因 `cannot pickle 'generator'` 中止，r5 为中间轮）。

## 8. 全量回归结果（r6）

- Filter 后：`cms=72, csp=1008, lives=161, parses=155`。
- CMS 72→36；等级分布 `{710:22, 10:5, 0:9}`。
- 解析器 155→64：`alive=2 unverified=59 blocked=3 dead=91`；`browser_no_video` 仍是主要失败项。
- 直播 161→135：可用 120、本地代理 15、失效 23、非法 3。
- 脚本探针 794→794：A=432、B=52、C=79、D=230，可用 432；本轮真测活 380，缓存/透传/跳过 414。
- 视频测速 830 输入、22 测速、1 流畅；4K 探测 30、确认 4K=3，`insufficient_sample=18`。
- 4K `verdict`：confirmed=3、absent=8、unconfirmed=19、skipped=430；早退路径（CMS/网盘/jar/sample_limit）均已写入 `skipped`。
- 导出：`full.json` 2648/67/136；`tvbox.json` 390/53/1；`clean.json` 331/53/1；`partial.json` 334/53/1；`cms.json` 19/53/1；`py.json` 258/53/1；`js.json` 14/53/1；`4k.json` 27/53/1；`tiny.json` 37/53/1；`xo.json` 18/3/1。`partial.json` 比 `clean.json` 多 3 个站点，均来自 `probe_tier=partial` 放行。
- 错误统计：serialization=0；`AttributeError`=0；`RuntimeUnsupported`=0；`RuntimeContractError`=0；`RuntimeTimeout`=5；`timeout>50s`=3；`SyntaxError`=3；`KeyError:'content'`=1；`Traceback`=0；写锁超时/写入失败=0。

## 9. 仍未做（不计入本轮测活主误差）

- 真实 9978 proxy 服务未实现；
- `openStream` 仍是整包缓冲后分块；
- JS/Python `ws/connect`、JS `buffer=1` 的 `Uint8Array`、Cookie Path/Secure/HttpOnly/SameSite 未做；
- 跨进程锁只保证写入原子性，cookies/net cache 仍是“各自状态整体覆盖”，不是按键合并。
