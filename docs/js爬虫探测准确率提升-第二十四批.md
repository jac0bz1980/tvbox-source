# js 爬虫探测准确率提升-第二十四批

承接第二十三批之后的 js 侧遗留问题。本批不改判定口径（不加分、不放宽 usable 条件），
只解决「探测自身开销与诊断不足导致误判」的部分。

## 一、同步 req 改成常驻 worker（P0）

**问题**：drpy 的 `req()` 是同步语义，旧 `syncCurl` 每请求 `spawnSync(node -e ...)`，
每次都要起一个 node 进程 + 新建 TLS。实测单次 ≈ 0.45s，一个站点的
home(1) + category(1~3) + detail(1) + play(1~2) + search(1) 就是 5~8 次请求，
纯开销 2~3.5s，慢站直接撞 30s 预算变成 `timeout_partial`。

**实现**（`script/vendor/node_runner/`）：

- 新增 `sync_http_worker.mjs`：worker_threads 里跑 `fetch`（undici 连接池，天然 keep-alive）。
- `runner.mjs` 的 `syncCurl` 改为优先走常驻 worker：
  主线程 `Atomics.wait` 阻塞 → worker 读 `SharedArrayBuffer` 里的请求 → fetch → 写回响应。
  主线程阻塞不影响 worker 的事件循环，所以同步语义成立。
- 状态机 `ctrl[0]`：0=空闲 / 1=请求就绪 / 2=响应就绪，避免双方睡在同一个值上。
- **失败即回退**：worker 启动失败、超时（timeout+3s）、payload 超限、JSON 解析异常，
  一律返回 null 并回落原来的 `spawnSync` 路径，`SYNC_HTTP_WORKER.restart()` 重建 worker。
  即新路径坏掉时行为等于改动前，不会让整体探测挂掉。

**实测**（`bench_req.py`，同一台机器）：

| | 单次 req | 连续 3 次 |
|---|---|---|
| 改前（spawnSync） | 0.44 / 0.43 / 0.46s | 1.43s |
| 改后（常驻 worker） | 0.36 / 0.20 / 0.19s | 0.61s |

健康站点回归：`[少儿]兔小贝` 的 category 从原本 1.4s 量级降到 412ms，
home/detail 保持在 1~3ms，行为与改前一致。

## 二、detail 直链兜底（P0）

**问题**：部分 drpy/cat 源把 m3u8 直链直接写在 detailContent 的 `vod_play_url` 里，
而 `play()` 只是把集数 id 转交给官方解析器。旧逻辑只看 `play()` 返回值，
这类站会停在 `play_parser: parser_no_url` → play=nt → 低于 700 阈值。

**实现**：`pipeline._detail_direct_play()`。play 循环全部失败（或 detail 里没有可调 play
的集数引用）后，回读 detail 原始 JSON，正则捞 `m3u8/mp4/flv` 直链（去重取前 3），
用 `_media_reachable(validate_body=True)` 实测：必须 2xx/3xx 且 m3u8 首块是 `#EXTM3U`、
不能是 JSON/HTML。命中即记 `play_mode=detail_direct`，并在 `play_tried` 留档。

**实测覆盖情况**：当前 34 个「detail ok + play nt」的 js 站里，detail 带直链的是 0 个
（全部是爱奇艺/优酷/芒果/360 这类 jx 官方源，detail 只有页面 URL，必须靠解析器）。
所以这条兜底在本轮语料上没有加分，它的价值是**语义正确**：以后遇到真带直链的源不会再被误判，
且因为严格校验正文，不会把解析器页面误当直链放行。

## 三、home 诊断字段（P1）

**问题**：`probe_errors.home` 只有一句「class 为空」，109 个站点全是同一句话，
无法区分「站点已死/域名停放」「规则 class_parse 过期」「驱动依赖缺失」。

**实现**：`pipeline._home_diag()`。home 未出 class 时，从驱动 stderr 里筛特征行
（`pdfa解析...=>0`、`Error`、`403`、`undefined` 等，最多 4 条）+ home 原始返回前 160 字，
写入 `SiteReport.home_diag`，再由 `script_probe._mark` 落到 `probe_errors.home_diag`。

典型产出：139影视 会同时留下 `class_parse` 选择器命中 0 与 `{"class":[]}` 原文，
一眼能看出是模板改版而不是站点死。

## 四、下载内容形态校验（P1）

**问题**：`asset_store.download_file` 只看 HTTP 200 + 大小。线上有 3 个站点
`api` 指向的 `.js` 实际返回的是订阅 JSON（`"spider": "./jar/spider.jar"`），
node 执行报 `Unexpected token ':'`，最后被记成源不可用。

**实现**：`download_file(..., validator=...)` 新增可选内容校验；
`asset_store.looks_like_js()` 判断：不能是 `<!DOCTYPE/<html/<?xml`，
不能是带 `sites/spider/lives` 键的 JSON 对象。js 驱动下载处已接入，
不通过时删除坏文件并返回 `bad_content` 说明，不再污染 cache 与后续执行。

## 五、规则自身 bug 归类（P2）

`burl is not defined` 这类 `ReferenceError` 是规则写错（本意应为 `purl`），
在任何客户端都会同样报错。`_mark` 现在会把含 `ReferenceError / is not defined`
的错误汇总成 `probe_errors.rule_bug` 并置 `probe_rule_bug=True`，
避免被当成「探针不支持」而反复重试。

## 六、结论与下一步

- 本轮改动**不会**让 drpy 站的 A 级数量明显上升：290 个 drpy 里 225 个
  （域名不可达 175 + 规则 404 约 50）是真死，剩下的主要是 jx 官方源，
  能不能判活取决于解析器是否可用，不在 js runner 的能力范围内。
- 真正的增量在**稳定性**：同步请求开销降到原来的 40%，慢站点不再因为
  探针自身的每次 0.45s 开销被推进 `timeout_partial`；诊断字段让下一轮
  的降级判断有据可依。
- 若还要继续提 alive，方向应是**换源**（引入仍在维护的 drpy 规则库，如 gao 库活跃规则），
  而不是继续在已死源上优化判定。
