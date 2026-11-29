# VENDOR：spider-doctor

来源：`tvbox-spider-doctor-main/`（原仓库为独立工程，含 CLI / 报告 / 测试，本项目只取引擎部分）。

```
script/vendor/
├── base/              # FongMi Spider 基类（py 源 from base.spider import Spider）
├── spider_doctor/     # 引擎包（core + runtimes）
└── node_runner/       # js 运行时（必须与 spider_doctor 同级）
```

**同级布局不可改动**：`runtimes/js_runtime.py` 的 `RUNNER` 是从 `__file__` 向上推三层后拼 `node_runner/runner.mjs`；
若移动位置，用环境变量 `SD_NODE_RUNNER` 指定。

## 已打补丁（相对上游）

| # | 文件 | 改动 | 原因 |
|---|---|---|---|
| P1 | `runtimes/py_runtime.py`、`core/pipeline.py` | `use_project_base()`：把 `script/vendor/base/spider.py` 注册成 `base.spider`；`probe_site` 增加 `base_root` 参数 | 上游空桩没有 `fetch/post/html/getCache`，`self.fetch()` 直接 `AttributeError`，会让绝大多数 py 源误判为死 |
| P2 | `node_runner/runner.mjs` | `LIB_DIR` 改用 `fileURLToPath` | Windows 上 `URL.pathname` 得到 `/E:/...`，`path.join` 后路径不存在，内置 js 库全部加载失败 |
| P3 | `runtimes/js_runtime.py` | `RUNNER` 支持 `SD_NODE_RUNNER` 覆盖 | vendor 目录层级与上游不同，便于迁移 |
| P4 | `runtimes/py_runtime.py` | `init()` 兼容位置参数 / 关键字参数 | 部分源的 `init` 签名不同 |
| P5 | `runtimes/py_runtime.py` | 加载前把源所在目录加入 `sys.path` | 源同级 `import util`、`getDependence` 依赖同目录文件 |
| P6 | `node_runner/runner.mjs` | ESM 转换支持跨行 import；注入 `CryptoJS`/`gbkTool`；远程命名导入按符号回退内置 lib；识别 `__JS_SPIDER__` 和文件尾部 `export function` | 缓存中 44 个站点因多行 `import` 报 `Cannot use import statement outside a module`，10 个缺 `CryptoJS`，4 个缺 `gbkTool`，5 个出口识别失败 |

## 已裁掉的上游文件

`cli.py`、`report.py`（仅供命令行/HTML 报告使用，本项目不跑 CLI），以及 `tests/`、`docs/`。
需要复查上游原始实现时看 `../tvbox-spider-doctor-main/`。

## 依赖

- Python：`requests`、`lxml`、`beautifulsoup4`、`pyquery`、`pycryptodome`（2423 解密）
- Node：>= 18（仅 js 源需要，可用 `spider_probe.enable_js` 关闭）

## 不要在这里改业务

分级阈值、分数映射、落盘、并发、剔除策略全部在 `script/service/probe/script_probe.py`；
这里只做"按 FongMi 契约把源跑起来并判定每一级"。

站点附加信息字段以 `probe_*` 为准：`probe_grade` / `probe_steps` / `probe_ms` / `probe_report` /
`probe_level` / `probe_status` / `probe_msg` / `probe_traceback`。
