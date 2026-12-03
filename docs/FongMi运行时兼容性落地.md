# FongMi 运行时兼容性落地说明

本轮按《FongMi运行时兼容性分析.md》的 P0 方案改动桌面端运行时，目标是让 `NetOptions`、Cookie/session、持久化 `local/cache`、Python `self.js.eval` 和 Python 模块隔离在 `runner.mjs` / `PyRuntime` 里真正生效。

## 一、改动文件

| 文件 | 改动 |
| --- | --- |
| `script/vendor/node_runner/runner.mjs` | `NetOptions` 语义、session/cookie、持久化 local/cache、`proxyUrl`、eval RPC |
| `script/vendor/spider_doctor/runtimes/js_runtime.py` | 新增 `JsRuntime.eval()`，Python 侧可走 Node eval worker |
| `script/vendor/spider_doctor/runtimes/py_base.py` | `PyLocal`/`PyNet`/`PyJs` 的桌面实现补齐 |
| `script/vendor/spider_doctor/runtimes/py_runtime.py` | 唯一模块命名空间、包/相对导入、依赖预取、绑定 eval worker |
| `script/vendor/base/spider.py` | `loadModule()` 优先走 `runtime.load_module()` |
| `script/service/probe/script_probe.py` | 清理运行时缓存时保留 `sites/` 持久化目录 |

## 二、JS 侧落地内容

- `buffer`：`0` 文本、`1` 字节数组、`2` base64、`3` 字节数组；`params` 拼接查询参数；`callTimeout` 单独中止计时；`redirect` 支持布尔/数字。
- Cookie：默认根请求不带 Cookie；`cookie:true` 或 session 请求才收/发 Cookie；session 有独立 Cookie jar。
- `local`：按 `siteKey` 落到 `output/cache/spider_node_work/<siteHash>/local.json`，跨进程可读。
- `cached`：按 `siteKey` 落到 `net_cache.json`，只有 `persist:true` 的条目写盘；session 缓存留在内存。
- `proxyUrl`：不再把带 `url` 的参数直接返回原始地址，统一返回 `127.0.0.1:9978/proxy?...` 形态。
- `eval`：新增 `{"method":"eval"}` RPC，在独立 `vm` 上下文执行；Python `self.js.eval` 通过它取回 JSON 结果。

## 三、Python 侧落地内容

- `PyLocal`：按 `siteKey` 持久化到 `output/cache/spider_py_work/sites/<siteHash>/local.json`。
- `PyNet`：根实例按站点写 `net_cache.json`；`session()` 返回带独立 Cookie jar 的 `PyNet`，session 自动带 Cookie；`params`、`buffer=1/2/3`、`callTimeout`、`redirect` 均已实现；HTTP 错误保留真实 code/body；`cached` 支持 `ttl/stale/persist`，`stale` 命中会后台 `refresh`；`batch/map` 并发且保序。
- `PyJs.eval`：绑定 `JsRuntime`，懒启动 Node；`PyRuntime.destroy()` 关闭该 worker。
- 模块隔离：远程源按 API 哈希单独落目录；源模块使用唯一 `sd_<hash>_<uuid>` 包命名空间；顶层 `import util` 通过自定义 `__builtins__.__import__` 改写到该命名空间；`from pkg import sub`、包内相对导入、`loadModule()` 都走同一命名空间；销毁时清理 `sys.modules` 和 finder。
- 依赖：`getDependence()` 用 AST 优先解析，`.py` 后缀不再被错误替换成 `util/py`；支持 depth=2 的嵌套声明预取。

## 四、已验证

以下测试均为桌面端本地回归，未跑真实 155 条源全量。

- `python -m compileall -q script`：通过。
- `node --check script/vendor/node_runner/runner.mjs`：通过。
- JS 现代源 `init/home`：通过；旧式 `__jsEvalReturn` 源 `init/home`：通过。
- JS `net.session()` 两个独立 session + `cookie:true` 根请求：各 session 的 Cookie 不串。
- JS `local.set/get` + `net.cached({ttl,persist:true})`：连续两个独立进程都返回同一缓存值。
- Python `PyRuntime`：`homeContent`、`self.js.eval`、`PyLocal` 跨进程持久化、`PyNet.cached` 跨进程持久化均通过。
- Python `import util`、`from pkg import sub`、`loadModule("pkg.sub")`：通过；销毁后 `sys.modules` 无 `sd_*`/`pkg` 残留。
- 两个远程源各自带同名 `util.py`：分别返回 `remote-util` 和 `remote-util-2`，不串用。
- Python session Cookie 隔离：session1 第二次请求带上 session1 的 Cookie，session2 和根请求不带。
- `clean_spider_runtime_cache()`：保留 `sites/`，只清临时文件。

## 五、已知边界

- 桌面端没有真实 `9978` proxy 服务，`proxyUrl` 只做到语义对齐，播放地址仍不能直接走本地代理。
- JS `buffer=1` 和 `buffer=3` 当前都返回普通数组，没有进一步模拟 `ByteArray`/`Binary` 类型差异。
- Python `getDependence()` 只预取声明依赖；依赖文件内部的未声明 `import` 不会自动猜 URL。
- 未跑真实 155 条解析器全量复跑；上线前建议用当前 `config/config.ini` 做一轮 `--mode once` 回归。
