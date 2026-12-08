# CatVodJsSpider 分级（第三十六批）

> 日期：2026-12-06　备份点：`backup/rollback-20261206-173532-第三十六批-catvod-js-spider分级`
> 快照命令：`python -m script.tools.backup_snapshot --tag "第三十六批-catvod-js-spider分级"`
>
> **⚠️ 口径已再迭代（第三十七批）**：打标改为两类 `catvod_abi` / `drpy`；`CatVodJsSpider=true` 只导出 catvod ABI 类型（drpy 经典版、ESM 版一并剔除），`false` 导出全部 js。ESM 只作排障信息，不再决定导出。见 `docs/CatVodJsSpider两类打标-第三十七批.md`；本文的"按 ESM 语法过滤"结论已失效，其余数据（路径还原、`export default` 误判修复）仍成立。

## 一、结论

1. **上一批的兼容模型是错的，本批按用户口径重做。** 正确认知是：**FongMi 旧版支持 drpy2，只是不支持现代 ESM 语法**。所以"能不能跑"的判据不是"drpy2 vs catvod"，而是驱动里**有没有 `import ... from '...'` 这类 ESM 模块语句**——有就要求 ESM 加载器（drpy2 3.9.52+ 的 core-lite 版），没有就是 CatVod ABI 可执行（含 FongMi 旧版自带 drpy 引擎跑的经典 drpy2）。
2. **`export.json` 任务级开关换成布尔 `CatVodJsSpider`（默认 `true`）。** `true` = 只导出 CatVod ABI 可执行的 js 源；`false` = 导出全部 js 源。旧的字符串三档 `crawler`（`dual`/`tvbox`/`all`）已删除，配置、模型、解析、导出调用点全部替换，无残留引用。
3. **判定口径比上一批更准，两类误判都修掉了。**
   - 反向漏判：只有 `export default spider;` 结尾的单文件爬虫（如 `IPTV直播.js`、`QQTV.js`、`金牌影视.js`、`Emby-Easy.js`、`live2vod.js`）上一批被判成 ESM 剔除，实际 TVBox QuickJS 与 FongMi 的 JsLoader 都自己处理尾部导出，**旧内核能跑**。现在只认 `import ... from`，这类改判为兼容。
   - 家族漏识别：`export default { init, home, ... }` 函数对象形态（含 jsjiami 混淆版）上一批判成 `unknown`，现在能识别为 catvod。
4. **修掉一个会让过滤整体失效的隐患。** 缓存里的 `js_path` 是 WSL/Docker 形态（`/mnt/e/Download/...`），在 Windows 下读不到 → 上一批导出时 268 个 js 站点全部按"未知放行"，等于 ESM 过滤没生效。现在路径会还原成本机盘符，再退到"按文件名在 `output/spider/js/cache` 查唯一命中"，缓存站点**读失败 268 → 0**。
5. **全流程回归通过**：1741.0 秒（上一批 1835.4 秒），导出各档条数与"剔除 ESM"日志逐档对齐，无运行时报错。

## 二、改动清单

| 文件 | 改动 |
|---|---|
| `script/service/probe/js_flavor.py` | 语法判据拆成 `_ESM_IMPORT`（仅 `import ... from`，算不可兼容）与 `_EXPORT_STMT`（只作 `export-default` 证据，不算不可兼容）。新增两条 catvod 识别正则：`export default { ... init/home }`、`homeVod/homeContent` 键。新增 `_local_path()`（`/mnt/e/...` → `E:\...`）、`_read_driver()`（原路径 → 本机路径 → 缓存目录同名兜底）、`_is_lib_file()`（`cheerio.min.js`/`gbk.js`/`mod.js`/`sortName.js`/`catvod.js` 判为工具库，返回 unknown 不参与过滤）。`classify_site()` 只认带 `probe_js_syntax` 的新标记，老缓存（只有 `flavor`）强制重读驱动 |
| `script/service/export/tvbox_exporter.py` | 删除 `filter_by_crawler(csp, mode)`，新增 `filter_by_catvod_js_spider(csp, only_compat=True)`：js 源里 `catvod_js_spider is False` 剔除、`True` 保留、`None` 放行并计数；导出流程 ④″ 改为读 `task.CatVodJsSpider`（`None` 按 `True`），日志 `CatVodJsSpider=true 过滤：剔除 ESM N，保留兼容 N，类型未知放行 N`。`_flavor_of()` 同步返回 `syntax`/`catvod_js_spider`，且只信带 `syntax` 的缓存标记 |
| `script/model/export_task_model.py` | `crawler: Optional[str]` → `CatVodJsSpider: Optional[bool] = True`，注释写明"仅剔除 ESM、非 ESM 的 catvod 与 drpy2 经典版都放行" |
| `script/service/export/exporter_helper.py` | `load_export_tasks()` 解析 `CatVodJsSpider`（缺省 `None` → 导出侧按 `True`） |
| `config/export.json` | 8 个任务 `crawler` 全部替换为 `CatVodJsSpider`：`full.json=false`（全量排障档保留全部 js），其余 7 个任务 `true` |
| `README.md` | 任务字段表改为 `CatVodJsSpider`；补充标记字段清单（`probe_js_syntax` / `probe_catvod_js_spider`）与"只看 `import`"的判据说明；故障排查里"drpy2 只有 TVBox 系能跑"改为按 `probe_catvod_js_spider` 判断 |
| `docs/drpy2探测与爬虫分级-第三十五批.md` | 顶部加口径修正提示，正文保留（依赖兜底与 A/B 数据仍有效） |

## 三、验收数据

**驱动层（`output/spider/js/cache/*.js` 共 103 个驱动）**

| 分类 | 数量 | 说明 |
|---|---|---|
| drpy2 / esm / 不兼容 | 71 | 带 `import ... from './drpy-core-lite.min.js'`（含 `drpy2.min.js` 缓存名） |
| unknown / esm / 不兼容 | 7 | 路飞系列 `lf_*_min.js` 等 ESM 模块 |
| catvod / cjs / 兼容 | 15 | 含 `export default {init,home,...}`、jsjiami 混淆版、`var spider =` |
| drpy2 / cjs / 兼容 | 6 | 经典 drpy2（`__jsEvalReturn`），含 `drpy2.min.js` 引擎本体 |
| unknown / cjs / 未知 | 4 | `cheerio.min.js`、`gbk.js`、`mod.js`、`sortName.js` 等工具库 |

> `drpy2.min.js` / `drpy-core-lite.min.js` 不在"工具库"排除名单里：drpy2 源的 `api` 往往直接指向引擎本体，它是不是 ESM 正是要判的东西（这点踩过一次坑，已修）。

**站点层（`output/cache/probe_cache.jsonl`，557 个 js 站点，回归后实测）**

| 分类 | 数量 |
|---|---|
| ESM，不兼容（剔除） | 532 |
| 兼容（catvod 11 + drpy2 经典 3） | 14 |
| 未知（无驱动/判不出，放行） | 4 |
| **读失败（无法判定）** | **0**（路径还原前 268） |

**导出过滤 dry-run（全缓存 2536 站：cms 87 / t4 6 / py 636 / jar 1250 / js 557）**

| 开关 | csp 总数 | 其中 js |
|---|---|---|
| `CatVodJsSpider=true` | 2536 → 2004（剔除 532 ESM） | 25 |
| `CatVodJsSpider=false` | 2536（全放行） | 557 |

**全流程回归（`python -m script.main --mode once`，日志 `output/perf-b36-full.log`）**

| 档位 | 本站 | 上一批 | 差 | 过滤日志 |
|---|---|---|---|---|
| 总耗时 | 1741.0s | 1835.4s | −94.4s | — |
| full.json | 2956（js 587） | 2959 | −3 | `CatVodJsSpider=false`，无过滤 |
| tvbox.json | 429（js 6） | 434 | −5 | 剔除 ESM 2，保留兼容 6 |
| clean.json | 387（js 11） | 412 | −25 | 剔除 ESM 22，保留兼容 11 |
| js.json | 14（js 11） | 34 | −20 | 剔除 ESM 22，保留兼容 11 |
| 4k.json | 19 | 21 | −2 | 剔除 ESM 22，保留兼容 11 |
| py.json | 322 | 326 | −4 | 无 js 源，不触发 |
| cms.json | 11 | 12 | −1 | 无 js 源，不触发 |
| tiny.json | 27（js 2） | 29 | −2 | 剔除 ESM 1，保留兼容 2 |
| xo.json | 11 | 10 | +1 | 无 js 源 |

`compileall script config` 通过；`grep crawler` 只在 `backup/` 快照里命中，源码零残留。

> 回归跑在"工具库排除"那次微调之前，该微调只影响 4 个库文件驱动（判 `unknown` 放行），不影响上表任何一档的导出条数。

## 四、剩余问题

1. **ESM 是主流，默认档 js 只剩 25 站（兼容 14 + 未知 11）。** 这是真实分布：557 个 js 站点里 532 个是 ESM 驱动。`full.json` 保留 `false` 作为全量排障档；要更多 js 源只能等新版 ESM 内核。
2. **`probe_catvod_js_spider=None` 的 4 站是盲区**：`cheerio.min.js`、`gbk.js`、`mod.js`、`sortName.js` 这类工具库被当成驱动（订阅侧配置问题）。现在按放行处理，不误删。
3. **ESM 识别只看 `import`**：如果某驱动用 `import()` 动态导入（很少见）不会被识别；`export default` 结尾一律算兼容，若某内核连尾部 `export` 都不处理会漏判（TVBox QuickJS / FongMi JsLoader 实测都处理）。
4. **批次文档口径分裂**：第三十五批文档只在顶部加了修正提示，正文的 `crawler` 说明仍留在原处，读旧文档的人需注意。
5. 探测侧行为本批未动（`script_probe.py` 打标调用链不变，只是字段多了 `syntax`/`catvod_js_spider`），所以老缓存站点不需要重新探测，导出时按文件现判即可。

## 五、回滚

```powershell
cd E:\Download\Project\tvbox-source
robocopy "backup\rollback-20261206-173532-第三十六批-catvod-js-spider分级" "E:\Download\Project\tvbox-source" /E /XD backup output __pycache__ /XF _MANIFEST.json
```

回滚后需同步改回 `config/export.json`（该文件已在快照内，随快照恢复）。
