# FongMi 运行时边界兼容落地（第十四批）：NetCache 并发与容量上限

## 1. 本批目标

继续收敛 JS/Python 运行时与 FongMi `NetCache` 的差异，重点解决两个会直接放大测活误判的问题：

1. **同一 cache key 并发 miss 时重复执行 loader**：多个请求同时未命中会各自发起网络请求，既浪费额度，也会让同一 key 的返回时间、Cookie/挑战状态互相覆盖。
2. **缓存无上限**：长跑进程或大量站点轮询时，`net_cache.json` 和内存会持续膨胀；旧条目也不会被淘汰。

本批只改缓存层，不触碰探针主链和播放判定阈值。

## 2. 实现内容

### 2.1 JS `runner.mjs`：`PersistentCache` 增加 LRU 与 64 条/16MB 上限

文件：

`script/vendor/node_runner/runner.mjs`

新增常量：

```js
const CACHE_MAX_ENTRIES = 64;
const CACHE_MAX_BYTES = 16 * 1024 * 1024;
```

`PersistentCache` 现在：

- 每个 entry 形状为 `{value, ts, bytes}`；启动加载旧 `net_cache.json` 时重新计算 `bytes`，不要求旧文件带字节字段。
- `get(key)` 命中后把该 entry 移到 `Map` 末尾，形成 LRU 顺序；`peek` 也会刷新顺序。
- `set(key, value, persist)`：
  - 先扣掉旧 entry 字节，再写入新值；
  - `persist=true` 才进入 `persisted` 集合，`persist=false` 会显式从持久化集合移除；
  - 写入后调用 `_evict()`，超过 64 条或 16MB 时从最旧 entry 开始淘汰；
  - 如果淘汰到了持久化 key，即使本次 `persist=false` 也会写回 `net_cache.json`，避免文件里留下已被内存淘汰的条目。
- `delete` / `clear` 同步扣减字节统计。
- 构造时加载旧文件后立即执行一次 `_evict()`，并在发生淘汰时写回，完成旧缓存迁移。

### 2.2 JS `createHost.cacheCall`：同 key single-flight

文件：

`script/vendor/node_runner/runner.mjs`

新增按 store 隔离的 in-flight 表：

```js
const inflightByStore = new WeakMap();
```

`cacheCall` 的流程变为：

- `ttl=0`：继续完全绕过缓存，不读不写。
- fresh hit：直接回调缓存值。
- stale hit：先回调旧值，再发起后台刷新；后台刷新同样走 single-flight，多个 stale 调用只启动一个 loader。
- 真正 miss：
  - 如果同 store + 同 key 已有 loader 在跑，只把 `{complete, background}` 追加到该 ticket 的 `waiters`，不重复加载；
  - 否则创建 ticket，登记 `waiters`，并写入 `inflightByStore`。
- `cacheResolve`：
  - 先删除 ticket 和对应 in-flight 记录；
  - 成功且 `ttl>0` 时写缓存；
  - 遍历 `waiters`，跳过 `background` 回调；单个 waiter 抛异常被吞掉，不影响其他等待者。

这样同一 key 的并发调用共享一次 loader，但每个调用仍按自己的 `background` 语义决定是否回调。

### 2.3 Python `py_base.PyNet`：等价 single-flight 与容量上限

文件：

`script/vendor/spider_doctor/runtimes/py_base.py`

新增：

- `_CACHE_MAX_ENTRIES = 64`、`_CACHE_MAX_BYTES = 16 * 1024 * 1024`；
- `_cache_bytes(value)`：bytes/str 按实际 UTF-8 字节，其他对象按 JSON 序列化字节估算；
- `_trim_cache()`：按 `ts` 找最旧条目淘汰，最多 64 条 / 16MB；淘汰持久化 key 时同步从 `_persist_keys` 移除并返回是否需要写盘；
- `_cache_put(key, value, persist)`：统一写入、扣减/重算、淘汰和按需 `_save_cache()`。

`cached()` 改为：

- `ttl=0` 完全绕过缓存；
- fresh hit 直接返回；
- stale hit 返回旧值，并调用 `refresh()` 后台刷新；
- miss 时在 `_inflight` 中登记 `{event, value, error}`：
  - 第一个调用是 loader；
  - 后续同 key 调用等待 `event`，被唤醒后返回 loader 的结果或抛出同一个异常；
  - loader 异常通过 `pending["error"]` 传给所有等待者，并清理 in-flight；等待者不会永久挂住；
- loader 完成后在同一把锁内先写缓存、再唤醒等待者；写盘异常也会在 `finally` 中唤醒等待者，避免等待者醒来后再次 miss 造成二次加载。

`refresh()` 增加 `_refresh_inflight` 去重：

- 同 key 已有刷新在跑或已有 loader 在 `_inflight` 中，直接返回；
- 后台线程执行 loader 和 `_cache_put`，最后清理刷新标记。

`__init__` 加载旧 `net_cache.json` 后调用 `_trim_cache()`；如果淘汰了持久化条目，立即 `_save_cache()`，避免旧文件继续超过上限。

## 3. 定向验证

### 3.1 语法检查

```powershell
cd E:\Download\Project\tvbox-source
node --check script\vendor\node_runner\runner.mjs
python -m compileall -q script
```

结果：通过。

### 3.2 JS single-flight

临时源在 `homeContent` 中并发发起 6 次 `net.cached('same-key', {ttl:5000}, loader)`，loader 内计数并延迟 300ms。

结果：

```text
init: {'ok': True, 'style': 'esm-default', 'cat': False}
home: {"class":[{"type_id":"1","type_name":"test"}],"list":[{"vod_id":"1","vod_name":"test"}],"calls":1,"values":6}
err: None
```

`calls=1`，说明 6 个并发 miss 只执行一次 loader。

### 3.3 JS 64 条容量上限

同一源顺序写入 `k0..k69` 共 70 个 key，然后逐个 `net.peek` 统计仍存在的条目。

结果：

```json
{"class":[{"type_id":"1","type_name":"test"}],"list":[{"vod_id":"1","vod_name":"test"}],"found":64}
```

`found=64`，最旧的 6 条被 LRU 淘汰。

### 3.4 JS 旧 `net_cache.json` 迁移

手动构造旧格式：

```json
{"legacy-key": {"value": "old-value", "ts": 1000}}
```

在独立 `TVBOX_RUNTIME_CACHE_DIR` 下启动 runner，`homeContent` 调用 `net.peek('legacy-key')`。

结果：

```json
"legacy":"old-value"
```

旧条目在没有 `bytes` 字段的情况下被正常加载并可按 LRU 淘汰。

### 3.5 Python single-flight 与容量

8 个线程同时 `cached('same-key', {ttl:1000}, loader)`，loader 计数并 `sleep(0.3)`。

结果：

```text
single-flight calls= 1 outs= ['value', 'value'] count= 8
cache entries= 64 persist= 0
```

随后连续写 70 个 key，缓存稳定在 64 条。

### 3.6 Python 16MB 上限

写入一个 17MB 的字符串值后立即检查：

```text
entries after 17MB= 0 bytes= 0
```

单条超过 16MB 的 entry 不会留在缓存中。

### 3.7 Python stale 刷新与异常传播

- 5 个线程同时读取一个已过期 key，结果为 2 个旧值 + 3 个新值，loader 对 `new` 只执行一次；后台刷新完成后缓存更新为新值。
- 4 个线程同时触发 loader 抛 `RuntimeError('boom')`，4 个调用都收到同一异常，`_inflight` 清零；随后同 key 重试成功。

### 3.8 JS stale 刷新 single-flight

临时源先写入 `ttl=50` 的旧值，等待 120ms 过期后并发发起 6 次 `net.cached(..., {stale:true})`；loader 延迟 250ms 并计数。

结果：

```json
{"class":[{"type_id":"1","type_name":"test"}],"list":[{"vod_id":"1","vod_name":"test"}],"first":1,"refresh":1,"values":6,"now":"new"}
```

`refresh=1`，6 个 stale 调用只触发一次后台刷新；刷新完成后 `peek` 读到 `new`。

## 4. 未覆盖与风险

1. **跨进程仍无文件锁**：`net_cache.json`、`cookies.json`、`local.json` 仍是 `writeJsonAtomic` 的单进程原子写，多进程并发仍是 last-write-wins。本批只解决进程内并发。
2. **JS `peek` 会刷新 LRU**：这与“读取也算访问”的常见 LRU 语义一致，但如果站点把 `peek` 当纯检查使用，可能改变淘汰顺序；当前按 FongMi `NetCache` 的访问语义处理。
3. **Python 等待者使用无超时 `Event.wait()`**：依赖外层 `PyRuntime` 的调用超时来终止；如果 loader 自身永久阻塞，等待线程也会一直等待。当前探针调用有超时保护，但独立使用 `PyNet` 时需注意。
4. **容量常量按 64 条 / 16MB 落地**：这是本批对齐目标；若后续确认 FongMi 常量不同，只需调整两处常量，不影响算法。
5. **未做全量真实源回归**：验证仍以定向并发/容量/迁移测试为主，未跑 155 条真实源全量 `--mode once`。

## 5. 结论

本批已把 JS/Python 两侧的 `NetCache` 收敛到同一组关键语义：

- 同 key 并发 miss 只执行一次 loader；
- stale 后台刷新也去重；
- 64 条 / 16MB 上限与 LRU 淘汰；
- 旧 `net_cache.json` 无需迁移脚本即可加载；
- 淘汰持久化条目时同步写回，避免文件与内存状态分叉。

下一批可继续处理跨进程文件锁，或转向 `openStream` 真流式与 `ws/connect` 的桌面实现。

## 6. 回归状态更新（2026-12-03）

已完成全量 `python -m script.main --mode once` 回归，正式结果见 `docs/真实源全量回归报告-2026-12-03.md`。本轮缓存改动未引入新的 `RuntimeUnsupported` / `RuntimeContractError`；脚本探针失败主要是 36 条 `timeout>50s`。回归发现的 `init` 返回值序列化和加载期 `getName()` 两个运行时问题，已在第十五批修复并通过第三轮全量回归确认归零。
