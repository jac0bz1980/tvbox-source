# js 爬虫打标改为两类 + CatVodJsSpider 只留 catvod ABI（第三十七批）

> 日期：2026-12-06　备份点：`backup/rollback-20261206-183412-第三十七批-catvod-abi打标`

## 一、结论

1. **打标收敛成两类**：`catvod_abi`（CatVod ABI spider）与 `drpy`（drpy2 模板源），判不出才是 `unknown`。上一批的 `drpy2` / `catvod` 命名、以及"经典 vs ESM 决定兼容"的口径都退场——ESM 只作为排障信息（`probe_js_syntax`）保留，不再决定导出。
2. **`CatVodJsSpider` 语义改为类型开关**（布尔，默认 `true`）：`true` 只导出 catvod ABI 类型的 js 源（`class ... extends Spider` / `globalThis.spider` / `var spider =` / 函数对象 `export default { init, home, ... }`）；`false` 导出全部类型 js 爬虫源（含 drpy、含 ESM）。
3. **drpy 一律算"非 catvod ABI"**：经典版（`__jsEvalReturn` 等，cjs）与 core-lite 版（esm）都归 drpy，默认档一起剔除，`false` 档一起放行。
4. **老缓存标记自动收敛**：历史 `probe_js_flavor=drpy2/catvod` 通过 `normalize_flavor()` 映射成 `drpy/catvod_abi`；缺 `probe_catvod_js_spider` 的按类型反推，不需要重跑探测。
5. **全流程回归通过**：1683.1 秒（上一批 1741.0 秒），各任务过滤日志与产物条数一致。

## 二、改动清单

| 文件 | 改动 |
|---|---|
| `script/service/probe/js_flavor.py` | 模块文档重写为两类口径；`classify_js_text()` 输出 `flavor=catvod_abi/drpy/unknown`、`catvod_js_spider=True/False/None`（catvod ABI → True，drpy → False，不区分语法）；新增 `normalize_flavor()` 把历史 `drpy2/catvod` 收敛到新值；`classify_site()`、`apply_marks()` 同步（`apply_marks` 额外写 `probe_js_type` 同值字段，`probe_client_compat` 写类型值） |
| `script/service/export/tvbox_exporter.py` | `_flavor_of()` 走 `normalize_flavor()` 并缺失时按类型反推布尔；`filter_by_catvod_js_spider()` 语义改为"只留 catvod ABI"，日志 `剔除 drpy N，保留 catvod ABI N，类型未知放行 N`，剔除日志带 `variant/syntax` 便于排障；导出流程 ④″ 注释同步 |
| `script/model/export_task_model.py` | `CatVodJsSpider` 注释改写为类型开关口径（true 只导 catvod ABI；false 全部；未知放行） |
| `config/export.json` | `full.json=false`、`js.json=false`（两个全量 js 档，保留所有类型），其余 6 个任务 `true` |
| `README.md` | 任务字段表与故障排查改为 `probe_js_type`（`catvod_abi` / `drpy` / `unknown`），说明"两条类、syntax 只供排障" |
| `docs/CatVodJsSpider分级-第三十六批.md` | 顶部加口径迭代提示（第三十七批再改） |

## 三、验收数据

**驱动层（`output/spider/js/cache/*.js`，103 个）**

| 类型 | variant | syntax | 数量 |
|---|---|---|---|
| drpy | esm | esm | 61 |
| drpy | esm-lite | esm | 10 |
| drpy | classic | cjs | 6 |
| catvod_abi | spider | cjs | 15 |
| unknown | — | esm | 7（路飞 `lf_*_min.js`） |
| unknown | lib | — | 4（`cheerio.min.js` 等工具库） |

drpy 合计 77，catvod ABI 15。

**站点层（`output/cache/probe_cache.jsonl`，557 个 js 站点）**

| 类型 | 数量 |
|---|---|
| drpy（默认档剔除） | 535 |
| catvod_abi（默认档保留） | 11 |
| unknown（放行） | 11 |

**导出 dry-run（全缓存 2536 站）**

| 开关 | csp 总数 | 其中 js |
|---|---|---|
| `CatVodJsSpider=true` | 2536 → 2002（剔除 drpy 534，保留 catvod ABI 12，未知放行 11） | 23 |
| `CatVodJsSpider=false` | 2536（全放行） | 557 |

**全流程回归（`python -m script.main --mode once`，日志 `output/perf-b37-full.log`，1683.1s）**

| 档位 | 产物站点数 | 其中 js | 过滤日志 |
|---|---|---|---|
| full.json | 2964 | 588 | `false`，不过滤 |
| tvbox.json | 430 | 5 | 剔除 drpy 3，保留 catvod ABI 5 |
| clean.json | 389 | 9 | 剔除 drpy 24，保留 catvod ABI 9 |
| 4k.json | 19 | 0 | 剔除 drpy 24，保留 catvod ABI 9（4K 档后续再按 4K 筛） |
| js.json | 36 | 33 | `false`，不过滤（js 全量档） |
| py.json | 328 | 0 | 无 js 源，不触发 |
| cms.json | 14 | 0 | 无 js 源，不触发 |
| tiny.json | 25 | 1 | 剔除 drpy 2，保留 catvod ABI 1 |
| xo.json | 15 | 0 | 无 js 源 |

`compileall script config` 通过；源码无 `filter_by_crawler` 残留。

## 四、剩余问题

1. **默认档 catvod ABI 站点偏少（探活后 9~11 个）**。这是源的客观结构：现在流通的 js 源主要是 drpy 模板源，catvod ABI spider 本来就少。要 js 大包就用 `full.json` / `js.json`（`false` 档）。
2. **`unknown` 的 11 个站点**：4 个是把 `cheerio.min.js`、`gbk.js` 这类工具库当驱动（订阅配错），7 个是路飞系列 ESM 模块（无 spider 入口特征）。现在按放行处理，不误删也不冒充 catvod ABI。
3. **`drpy` 不再区分经典/ESM**：如果以后要单独给"只认经典 drpy 的旧内核"出一档，`probe_js_syntax` 与 `probe_js_variant` 已经落盘，加个二级过滤即可，不用重新探测。
4. **`js.json` 现在是 `false` 档**（全量 js）。若希望它也走 catvod ABI 默认档，改 `config/export.json` 里 js.json 的 `CatVodJsSpider` 为 `true` 即可，无需改码。

## 五、回滚

```powershell
cd E:\Download\Project\tvbox-source
robocopy "backup\rollback-20261206-183412-第三十七批-catvod-abi打标" "E:\Download\Project\tvbox-source" /E /XD backup output __pycache__ /XF _MANIFEST.json
```
