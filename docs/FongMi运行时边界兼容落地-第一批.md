# FongMi 运行时边界兼容落地（第一批）

> 对应分析文档：`docs/FongMi运行时边界契合度与改进分析.md`
>
> 本轮落地范围：P0 语义 Bug + 部分低风险 P1（Python 按需 import / `loadModule` 远程引用 / 远程源刷新 / JS `htmlQuery` / destroy 超时 / 错误归一化）。

## 1. 改动清单

| 文件 | 改动 |
|---|---|
| `script/vendor/spider_doctor/runtimes/py_base.py` | `cached` 对齐 NetCache：`ttl=0` 绕过缓存；`stale` 默认 `True`；`persist` 仅 `ttl>0` 才落盘；新增 `_persist_keys`，`clearCache` 同步清理；`cachedText`；`redirect` 只有 `==1` 才跟随；`HEADER -> HEAD`；`body` 支持 `list[int]` 字节数组 |
| `script/vendor/node_runner/runner.mjs` | session cache 改纯内存；关闭/未知 session 抛错；`redirect` 只有 `==1` 才跟随；`local` 区分缺失与空串；`cache` 对齐 `ttl=0`/`stale` 默认/过期后台刷新；`htmlQuery` 接 `parseByRule`；`destroy` 5 秒超时；网络错误归一化 |
| `script/vendor/spider_doctor/runtimes/py_runtime.py` | 缺失模块按需下载（`ModuleNotFoundError -> ensure -> retry`）；新增 `load_reference` 支持 URL/相对路径/模块名；远程源码缓存加 TTL（默认 900 秒，`SPIDER_DOCTOR_PY_SOURCE_TTL` 可覆盖）；`_remove_meta` 清理整个命名空间 |
| `script/vendor/base/spider.py` | `loadModule` 优先 `runtime.load_reference`，保留旧的 `load_module` / `SourceFileLoader` 兜底 |

## 2. 关键语义对齐

### Python `cached`

现在等价于：

```python
ttl = max(0, options.get("ttl", 0) / 1000)
if ttl == 0:
    return loader()          # 不读缓存、不写缓存
hit = cache.get(key) if ttl > 0 else None
if hit and fresh: return hit.value
if hit and options.get("stale", True):   # 默认 true
    refresh_in_background()
    return hit.value
value = loader()
if ttl > 0: cache[key] = value
if persist and ttl > 0: write_store()
```

`persist` 不再把 `ttl=0` 的临时值写进 `net_cache.json`；`clearCache` 只清理真正持久化的 key。

### JS session

- 根 cache 仍落盘 `net_cache.json`。
- session cache 改为 `PersistentCache(null)`，只在当前进程内存中。
- `closeSession` 同时删除 session cache。
- 使用已关闭/未知 `netId` 请求或 `peek/clearCache` 时抛 `Network session is closed`，不再静默回退根 Cookie。

### `loadModule` / 依赖

- `import util` 找不到本地文件时，先走标准 import；仍 `ModuleNotFoundError` 则从源 base URL 下载 `util.py` / `util/__init__.py`，再映射到 `<namespace>.util`。
- `loadModule("https://.../helper.py")` 下载到当前源目录并作为 namespace 子模块加载。
- `loadModule("./helper.py")` 支持相对当前源目录解析。

### 远程 py 源刷新

- 默认缓存 900 秒；超过 TTL 重新请求，失败时回退旧缓存。
- 设 `SPIDER_DOCTOR_PY_SOURCE_TTL=0` 可每次加载都刷新。

## 3. 本轮验证

已执行：

```powershell
python -m compileall -q E:\Download\Project\tvbox-source\script
node --check E:\Download\Project\tvbox-source\script\vendor\node_runner\runner.mjs
```

均通过。

已做的定向测试：

- Python `cached(ttl=0)` 连续两次调用 loader 执行 2 次，且不生成 `net_cache.json`。
- Python `cached` 过期条目在 `stale` 缺省时立即返回旧值，并后台刷新为新值。
- Python `cached(persist=true, ttl>0)` 只把持久 key 写入 `net_cache.json`，`ttl=0` 的 key 不写入。
- JS `local.set("empty","")` 后 `local.get("empty","fallback")` 返回 `""`，不再返回 fallback。
- JS `net.cached(...,{ttl:0})` 连续两次返回不同值，未命中缓存。
- JS session 关闭后 `s.cached` 抛 `Network session is closed`。
- Python 远程 `main.py` 中 `import util`，本地无 `util.py` 时自动从 HTTP 源下载并成功执行。
- `PyRuntime.load_reference()` 远程 URL 与 `./helper.py` 均成功加载。

## 4. 本轮未覆盖

以下仍属于分析文档中的 P1/P2，尚未改：

- JS 真 ESM 加载器 + 官方 `spider.js` 包装（当前仍是 `esmToCjs` + CJS）。
- JS 根 Cookie 跨进程持久化（session Cookie 仍是内存）。
- `postType=form-data`、raw body 的完整 FongMi 规则。
- `buffer=1/3` 的 `ByteArray/Binary` 类型身份（当前 JS 仍是普通数组）。
- `proxy` 真实端点、`stream/openStream`、`ws/connect`、`danmaku`、`dialog/openWeb/wasm/rsaX` 完整实现。
- 155 条真实源全量回归与真实站点 `--mode once` 回归。

## 5. 风险提示

- Python `cached` 的 `stale` 默认改为 `True` 后，过期缓存会先返回旧值再后台刷新；如果某个调用方依赖“过期必须同步阻塞”，需要显式传 `stale: false`。
- JS `local` 现在按“键是否存在”判断 found；旧 `local.json` 中已有的空串会按 `found=true` 返回，符合 FongMi `Local.get` 语义。
- 远程 py 源 TTL 默认 900 秒；如果源更新频繁且要求立即生效，设 `SPIDER_DOCTOR_PY_SOURCE_TTL=0`。
- `load_reference` 远程下载目前按 basename 写入源目录；同名远程 helper 会覆盖同目录旧文件，但不会跨站点串用。
