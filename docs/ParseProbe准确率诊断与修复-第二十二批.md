# ParseProbe 准确率诊断与修复（第二十二批）

## 目标

落地第二十一批复盘中遗留的四项：

1. type0 与 HTTP 类解析器争抢浏览器池，type0 集中时出现 `browser_busy`。
2. 官方测活样本是固定旧播放页，样本失效后解析器只能停在 `unverified`。
3. type0 的 Chromium 不能原生播放 HLS/H.264，页面不发媒体请求时缺少兜底证据。
4. `alive` 判定不能放宽到“单样本成功”，但需要把“部分成功”显式标记出来。

## 落地内容

### 1. type0 独立并发

- `AppSettings` 新增 `parse_type0_workers`，默认 `2`。
- `config_loader` 读取 `[probe] parse_type0_workers`。
- `ParseProbe.__init__` 新增 `type0_workers`，`run()` 拆成两个阶段：
  - 先跑 type1/2/3（HTTP/JS 类，使用 `workers`）；
  - 再跑 type0（浏览器类，使用 `min(type0_workers, workers)`）。
- `main_workflow` 将配置传入 ParseProbe。
- 配置：
  - `config.ini`：`parse_thread_pool=10`、`parse_type0_workers=2`、`browser_sniff_workers=3`；
  - `config.limit.ini`：`parse_thread_pool=2`、`parse_type0_workers=1`、`browser_sniff_workers=1`。

效果：type0 最多 2 个解析线程同时向 3 个浏览器 worker 发起请求，`browser_busy` 不再进入失败原因 TOP。

### 2. 官方样本刷新

- `parse_samples.py`
  - 读取 `_updated_at`，超过 30 天输出告警；
  - 读取 `_validated`，平台 `valid=0` 时告警“仍沿用旧链接”。
- 新增 `script/tools/refresh_parse_samples.py`
  - 来源：当前样本、`output/cache/probe_cache.jsonl` 的 `play_page_url/sniff_url/play_url`、可选候选 JSON；
  - 用 `BrowserSniffer` 找媒体候选，再用 `ParseProbe._check_media()` 做真实媒体校验；
  - 默认 dry-run，`--write` 原子写回；
  - 某平台找不到有效替代时保留旧链接，并写入 `_validated`。
- `config/parse_samples.json` 已刷新，5 个平台各 2 条，全部 `checked=2 valid=2`：

| 平台 | 样本 1 | 样本 2 |
| --- | --- | --- |
| qq | `v.qq.com/x/page/d4101mqtx51.html` | `v.qq.com/x/cover/mzc002006266llu/k4102kvn1m7.html` |
| qiyi | `iqiyi.com/v_1fl5vbynu54.html` | `iqiyi.com/v_1mzk5rt0raw.html` |
| youku | `v.youku.com/v_show/id_XNjU4MjI5MDIxMg==.html` | `v.youku.com/v_show/id_XNTIwNTM3MjUzNg==.html` |
| mgtv | `mgtv.com/b/492693/18377343.html` | `w.mgtv.com/b/492693/18377343.html` |
| bilibili | `bilibili.com/bangumi/play/ss317366?theme=movie` | `bilibili.com/bangumi/play/ep5580221` |

元信息：`_updated_at=2026-12-03T18:54:55+08:00`、`_source=cache+official_samples`。

刷新命令：

```powershell
python -m script.tools.refresh_parse_samples
python -m script.tools.refresh_parse_samples --write
```

支持 `--limit-per-platform`、`--candidates`、`--samples`、`--cache`。

注意事项：给 BrowserSniffer 传 `Referer=页面自身` 会让优酷返回 `no_media`，刷新工具已改为浏览器自然 Referer；BrowserSniffer 默认行为未改。

### 3. Chromium 的 HLS/H.264 证据补强

- `BrowserSniffer.__init__` 新增 `channel`，支持 `auto/chrome/msedge/chromium`；`auto` 按系统 Chrome → Edge → 内置 Chromium 回退。
- `get_browser_sniffer` 新增 `channel` 参数，并把 channel 纳入单例重建条件；`main_workflow` 传入 `app_settings.browser_channel`。
- 新增 XHR/JSON 响应正文扫描：
  - 收集 `xhr/fetch/document/script` 的 JSON/text 响应对象；
  - 页面稳定后读取正文，最多 40 个对象、单个正文 256KB；
  - 从 JSON 文本提取媒体地址，处理 `https:\/\/...` 转义；
  - 结果增加 `json_scanned`。
- 修复 performance resource 兜底：只有 `_media_score>0` 才加入候选，CSS/JS 不再污染候选池。
- 仍不把 `video_ok` 当 type0 硬门槛，最终以 `_check_media()/ffprobe` 能否证明媒体为准。

定向验证：`https://www.4kvms.net/play/ch11nho9n` 返回 `status=ok`、`video_ok=true`、`json_scanned=19`。

### 4. alive 严格判定 + 部分证据标记

- `alive` 仍要求 2 个不同媒体地址且都通过 `_check_media()`。
- `_probe_single_parse` 新增：
  - `parse_verified_count`：已验证输出数量；
  - `parse_partial=true`：只有 1 条已验证输出、最终 `unverified` 时标记。
- `parse_partial` 只写入 `additional`，不改变导出层 `alive/unverified` 语义，也不把单样本成功升级为 `alive`。

## r16 全量回归

- 命令：`python -u -m script.main --mode once`
- 退出码：`0`
- ParseProbe：输入 `155`，保留 `67`，`alive=2`、`unverified=62`、`blocked=3`、`dead=88`，耗时 `434.5s`
- ParseProbe 失败原因 TOP：`dns(35); browser_no_media(34); timeout(27); other(8); refused(8); no_url(6)`
- 全流程总耗时：`1235.5s`（20 分 35 秒）

对比：

| 版本 | 保留 | alive | unverified | blocked | dead | ParseProbe | 总耗时 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| r14 | 69 | 2 | 64 | 3 | 86 | 149.5s | 902.0s |
| r16 | 67 | 2 | 62 | 3 | 88 | 434.5s | 1235.5s |

结论与代价：

- `browser_busy` 已从 TOP 消失，type0 资源争抢问题解决。
- 官方样本 10/10 通过真实媒体校验，样本失效告警已具备。
- r16 保留数比 r14 少 2、dead 多 2，当前不能认定为本轮净收益；差异来自样本刷新、type0 串行化和浏览器波动三者叠加，需要后续逐项对比。
- ParseProbe 从 149.5s 增至 434.5s，主要是 type0 约 61 条、每条最多 2 次浏览器页面，2 个 worker 串行放大。该耗时是“隔离资源、消除 busy”的代价。
- 若需压缩长尾，可在高配机器把 `parse_type0_workers` 提到 3（与 `browser_sniff_workers=3` 对齐），低配/J1900 保持 1。

## 后续建议

1. 对 r16 与 r14 的差异逐条对比，先确认 2 条 `dead` 增量来自哪个平台/解析器，再决定是否调整样本或限流。
2. 高配环境做一次 `parse_type0_workers=3` 的定向 ParseProbe 计时，确认收益后再改默认。
3. 将 `python -m script.tools.refresh_parse_samples --write` 接入现有定时调度，建议每周一次，失败时保留旧样本并告警。
4. 观察 `parse_partial` 在导出层的消费需求；当前只做诊断标记，不改 TVBox 输出语义。
