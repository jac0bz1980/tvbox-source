# drpy2 探测准确率与爬虫类型分级（第三十五批）

> 日期：2026-12-06　备份点：`backup/rollback-20261206-160925-第三十五批-drpy2探测与导出分级`
>
> **⚠️ 口径已修正（第三十六批）**：本文第三节的"drpy2 只有 TVBox 系能跑 / 导出按 `crawler` 三档"是错的。FongMi 旧版**支持** drpy2，只是不支持现代 ESM 语法。现行口径见 `docs/CatVodJsSpider分级-第三十六批.md`：判据改为"驱动里有没有 `import ... from` 这类 ESM 模块语句"，导出开关改为布尔字段 `CatVodJsSpider`。本文其余内容（依赖三层兜底、A/B 数据）仍然有效。

## 一、结论

1. **drpy2 ESM 驱动的兄弟依赖缺口已补上。** 3.9.52beta3(20250801) 之后的驱动首行是 `import { cheerio, 模板 } from "./drpy-core-lite.min.js"`，订阅只给驱动 URL，探针此前只能靠"远程预取 + 按符号猜本地库"，预取被限流就整驱动 init 崩掉，站点被判 D（源其实没坏）。现在三层保障：① 按驱动里的相对 import 把兄弟文件下到**同一缓存目录**（版本天然匹配）；② 缺失时 runner 回退内置 `lib/drpy-core-lite.min.js`（真实上游文件 708KB，导出 cheerio/模板/CryptoJS/pako/gbkTool 等 13 个符号）；③ 真实文件不可用时还有只含 `cheerio + 模板` 的 `lib/drpy-core-lite.compat.js` 兼容层。
2. **js 源现在带爬虫类型标记。** `probe_js_flavor`（`drpy2` / `catvod` / `unknown`）、`probe_js_variant`（`esm-lite` / `esm` / `classic` / `spider`）、`probe_client_compat`（`tvbox` / `dual` / `unknown`）、`probe_flavor_evidence`。判定只读驱动源码本体，不拿 ext 规则当依据（ext 是规则不是驱动）。
3. **导出按爬虫类型分级。** `export.json` 任务新增 `crawler`：`dual`（默认，只导两个系列客户端都支持的 js）、`tvbox`（只导 drpy2）、`all`（不过滤）。`full.json` 显式设为 `all` 保留全量排障档，其余任务默认 `dual`。

## 二、改动清单

| 文件 | 改动 |
|---|---|
| `script/vendor/node_runner/runner.mjs` | 新增 `RELATIVE_LIB_FALLBACK` 白名单；`resolveSpec()` 在相对 import 目标不存在时按 basename 回退内置 `lib/`（`drpy-core-lite.min.js`、`模板.js`、`cheerio.min.js`、`gbk.js`、`crypto-js.js`、`catvod.js` 等），其余相对路径行为不变 |
| `script/vendor/node_runner/lib/drpy-core-lite.min.js` | 内置真实上游 `drpy-core-lite.min.js`（708,488B，导出 `cheerio / 模板 / CryptoJS / JSEncrypt / JSON5 / JSONPath / NODERSA / TextDecoder / TextEncoder / WebAssembly / gbkTool / jinja / pako`），作为相对 import 缺失时的第一兜底 |
| `script/vendor/node_runner/lib/drpy-core-lite.compat.js` | 极简兼容层（1,298B）：`import cheerio + 模板`，只导出 `{cheerio, 模板}`。真实文件在受限环境（vm/WebAssembly 不可用）加载失败时手工改成 `drpy-core-lite.min.js` 即可 |
| `script/service/probe/asset_store.py` | 新增 `fetch_sibling_js(driver_path, api_url)`：扫描驱动前 20KB 的相对 import，把同目录兄弟文件下到驱动所在缓存目录（≤4 个，失败只记日志，走镜像） |
| `script/service/probe/script_probe.py` | js 分支下载/复用后调用 `fetch_sibling_js`，结果写 `probe_js_siblings`；探测完成时调用爬虫类型打标并写 `js_cache` |
| `script/service/probe/js_flavor.py` | 新增：`classify_js_text` / `classify_js_file` / `classify_site` / `apply_marks`。判定顺序 drpy2 → catvod → unknown，drpy2 优先（drpy2 也实现 `homeVod`/`spider` 同名符号，顺序反了会误判） |
| `script/service/export/tvbox_exporter.py` | 新增 `filter_by_crawler(csp, mode)` 与 `_flavor_of()`（按驱动路径缓存判定结果）；导出流程在 probe_level 之后插入 crawler 过滤；任务级非法值回落 `dual` 并告警 |
| `script/service/export/exporter_helper.py` | `load_export_tasks` 解析 `crawler`（小写归一，空值 → None → 运行时按 dual） |
| `script/model/export_task_model.py` | `ExportTaskItem` 新增 `crawler: Optional[str]` |
| `config/export.json` | 每个任务加 `crawler`：`full.json=all`，其余 `dual` |
| `README.md` | 字段表新增 `crawler`；故障排查新增两条（drpy2 `{"class":[]}`/`getMubans`、怎么判断某 js 源 FongMi 能不能用） |

## 三、验收数据

### 3.1 依赖缺口

| 场景 | 旧 runner | 新 runner |
|---|---|---|
| 驱动从本地目录加载、同目录无 `drpy-core-lite.min.js`（本地 HTTP 假站点） | `home` 返回空、`err` 为空——init 的异常被驱动自己的 `try` 吞掉，探测层看不到"依赖缺失"，只会得到"首页为空"这一种结论 | 依赖补齐后 `home` 真正解析页面（stderr 有 `init_test_end` → `pdfa解析.nav li=>2`） |

同一批 ESM 驱动站点（12 站 / 4 个驱动 API）新旧 runner 受控 A/B：`home ok=11/12`、`grade={D:1,B:4,C:7}`，**完全一致**，耗时中位数 4.35s → 4.15s，无回归。

说明：远程预取正常时旧 runner 也能拿到兄弟文件，所以回退是"预取失败时的兜底"而不是唯一路径。真正命中兜底的站点（`js_KTV歌厅`、`py_茫茫`）旧 runner 是 `steps={}`（init 直接失败、连 home 都没跑），新 runner 变成 `home` 实际执行并给出 `class 为空`——判定从"没测成"变成"规则失效"，这是诊断准确率的提升；站点能不能升到 A/B，取决于上游 ext 规则是否还有效。

全库 js 站点缓存分类（560 站，导出 dry-run）：`drpy2` 273（其中 `esm-lite` 1、其余 `esm`/`classic`）、`catvod` 0、`unknown` 287。`crawler=dual` 过滤后 560 → 287（剔除 273 条 drpy2），`crawler=tvbox` 保留 560（drpy2 273 + 未知 287 放行）。

### 3.2 爬虫类型打标

单站实测（`ScriptProbe` 直跑）：

| 站点 | 驱动 | flavor / variant / compat |
|---|---|---|
| 88js | `raw.liucn.cc/box/libs/js/drpy2.min.js` | `drpy2` / `esm` / `tvbox`（ev `drpy:getMubans`） |
| B站.js | `drpy-core-lite` 版驱动 | `drpy2` / `esm-lite` / `tvbox` |
| csp_310直播、csp_qiumi | drpy2 ESM | `drpy2` / `esm` / `tvbox` |
| IPTV直播.js | catvod `extends Spider` | `catvod` / `spider` / `dual` |

### 3.3 全流程回归（`output/perf-b35-full.log`）

| 指标 | 第三十四批 | 第三十五批 | 变化 |
|---|---|---|---|
| 全流程耗时 | 1798.6s | 1835.4s | +2.0%（多出兄弟依赖下载） |
| ScriptProbe 输入 / 真测活 | 908 / 519 | 784 / 518 | — |
| 真测活等级 | — | A=54 B=77 C=93 D=294，可用 54 | — |
| 全库合计等级 | — | A=281 B=77 C=93 D=332 | — |
| 兄弟依赖命中站点 | 0（无此能力） | 33 | 新增 |
| 其中真实 `drpy-core-lite.min.js` | — | 6 站，708,488B，全部成功 | — |
| 其余兄弟文件 | — | `gbk.js` 25、`模板.js` 24、`cheerio.min.js` 16、`mod.js`/`sortName.js` 各 1，除 `template.js` 1 失败外全部成功 | — |

导出产物（`output/tvbox/`）：

| 文件 | 第三十四批 | 第三十五批 | 说明 |
|---|---|---|---|
| `tvbox.json` | 441 | 434 | probe_level=700 + crawler=dual |
| `clean.json` | 424 | 412 | 同上 |
| `js.json` | 36 | 34 | 同上，剔除 drpy2 2 条 |
| `4k.json` | 23 | 21 | 同上，剔除 drpy2 2 条 |
| `cms.json` | 16 | 12 | 网络波动 |
| `py.json` | 338 | 326 | 网络波动 |
| `full.json` | 2977 | 2959 | crawler=all，不过滤类型 |
| `tiny.json` | 28 | 29 | — |
| `xo.json` | 13 | 10 | — |

`crawler=dual` 每任务只剔除 2 条 drpy2：因为 `probe_level=700` 在它之前执行，绝大多数 drpy2 源（`home` 规则失效那批）已经被分数挡掉；类型过滤是最后一道，不是主力。

### 3.4 爬虫类型标记分布（新缓存）

- 已打标：`drpy2` 267、`unknown` 11；`catvod` 0（本轮真测活的 js 站点里没有原生 Spider）。
- 未打标 283 条：本轮未真测活、直接走缓存的 js 站点（旧缓存无该字段），导出时由 `_flavor_of()` 读 `js_path` 现判，不依赖缓存里有没有标记。
- 单站实测：`88js`/`dr_低端` → `drpy2`/`esm`/`tvbox`（ev `drpy:getMubans`）；`B站.js` → `drpy2`/`esm-lite`/`tvbox`；`IPTV直播.js` → `catvod`/`spider`/`dual`。

### 3.5 校验

- `python -m compileall -q script` 退出码 0；`script_probe / asset_store / js_flavor / tvbox_exporter` 导入通过。
- `load_export_tasks` 解析结果：`full.json=all`，其余 7 个任务 `dual`。
- 移除缓存里的 `drpy-core-lite.min.js` 后重跑 `B站.js`（esm-lite 驱动）仍 `home=ok`，说明内置真实 core-lite 能在 runner 里正常加载。
- `raw.liucn.cc` 这类驱动的同目录 `drpy-core-lite.min.js` 是 404，真实文件只在 gitee/bitbucket/cnb/github 二开仓库里存在——这也是必须有内置兜底的原因。

## 四、剩余问题

1. **225 条 drpy2 `probe_empty_home` 是源侧规则失效，不是探测问题。** 例：`88js` 规则 `class_parse=.nav-pills li`，站点已改版（`http://www.88kanqiu.win` 跳 `ww17.88kanqiu.win`，页面里 `nav-pills`、`group-game-item` 均为 0 个），驱动能跑、规则对不上。这类只能靠上游更新 ext 规则。
2. **`drpy-core-lite.min.js` 并非每个驱动目录都有**：`raw.liucn.cc`、gaotianliuyun/gao 等常见仓库路径都是 404，真实文件只出现在部分二开仓库，所以"内置真实版 + 兼容层"两档兜底必须保留；上游 core-lite 若再加新导出符号，需要重新拷一份真实文件覆盖 `lib/drpy-core-lite.min.js`。
3. **`unknown` 287 条按放行处理**：多为驱动下载失败/非 JS 后缀 api 的站点，判不出类型时宁可多留在 `dual`，避免误删；要更严格可改成"未知即剔除"，但那会连带删掉一批正常 catvod 源。
4. **`js.json` 现在是 `dual`**，drpy2 源不再进这个文件；需要给 TVBox 系单独出包时，把任务 `crawler` 改成 `tvbox` 即可（建议另开一个 `tvbox-ext.json` 任务，而不是改 `js.json` 语义）。

## 五、回滚

```powershell
robocopy "E:\Download\Project\tvbox-source\backup\rollback-20261206-160925-第三十五批-drpy2探测与导出分级" "E:\Download\Project\tvbox-source" /E /XD backup output __pycache__ /XF _MANIFEST.json
```

回滚后 `config/export.json` 的 `crawler` 字段一并失效（旧代码不认该字段，按原逻辑全量导出）。
