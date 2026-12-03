# FongMi 运行时边界兼容落地 — 第十三批：超时后的步骤级重启

上一批已把超时结果从 `false` 改成 `skipped`，但运行时一旦超时仍会被永久标记 broken，后续 category/detail/search 全部拿不到结果。本批补上“单步超时 → 重启运行时 → 只重试当前步骤”的恢复路径。

## 1. JS：重置 Node runner 并重放当前批次

`js_runtime.py` 新增 `JsRuntime.reset()`：

- 杀掉当前 Node 进程；
- 清掉 `_closed` / `_broken`；
- 重建 stdout 队列；
- 保留同一个 `JsRuntime` 对象和 `api/site_key/ext/timeout`，便于上层直接重新 `init`。

`pipeline.py::_probe_js.batch()` 现在会在 `JsRuntimeError` 时判断是否为传输层错误：

```text
包含“超时”“已退出”“broken”“stdin 不可用”
```

命中后：

1. 调 `rt.reset()`；
2. 若当前批次不是以 `init` 开头，自动在批次前面插入一次 `init`；
3. 用 `retry=False` 重放一次，避免无限重试；
4. 重放仍失败才生成失败占位，由 `check_*` 呈现。

这样 home 超时不会连带 category/detail/search 全部判死；play/search 合批超时也能从干净状态重新 init 后继续。

## 2. Python：单步超时换新运行时并重试

`pipeline.py::_probe_dynamic()` 新增 `py_new()` 和 `py_call()`：

- `py_new()` 用同一 `api/site_key/ext/timeout/base_root` 创建新的 `PyRuntime`；
- `py_call(method, *args)` 调用源码方法；如果返回错误文本包含 `RuntimeTimeout`：
  - `rt.destroy()` 丢弃旧实例（旧实例 broken 时不会调用源码 `destroy`，避免再次卡住）；
  - `rt = py_new()`；
  - `rt.init(site.ext)`；
  - 只重试当前这一步；
- 重启失败时保留原超时结果，由 `checker` 标记 `skipped`，不再继续误判后续步骤。

`home_content/home_video_content/category_content/detail_content/search_content/player_content` 已全部改走 `py_call()`；播放候选的 `_run_play_candidates` lambda 也改为 `py_call("player_content", ...)`。

## 3. init 自身超时也重试一次

`init` 阶段单独加了最多两次尝试：

- 第一次 `rt.init()` 抛出 `RuntimeTimeout` → 丢弃实例、`py_new()`、再 init；
- 第二次仍失败才写 `rep.load_error` 并返回；
- 非超时异常不重试，避免把源本身的 init 错误重复执行。

## 4. 验证

### Python 步骤超时恢复

临时源在第一次 `homeContent` 写标记文件后 `sleep(5)`，探针 `timeout=2`：

```text
RuntimeTimeout: homeContent 超过 2.0s
py 步骤 home_content 超时，重启运行时重试
home ok=True
category ok=True
detail ok=True
```

没有重启前，后续步骤会直接返回 `RuntimeTimeout: 运行已因上一调用超时被标记为 broken`；现在 home 之后仍能继续跑 category/detail。

### Python init 超时恢复

临时源第一次 `init` `sleep(5)`，探针 `timeout=2`：

```text
RuntimeTimeout: init 超过 2.0s
py init 超时，重启运行时重试
home ok=True
```

`rep.load_error=None`，说明 init 重试成功；category 失败来自测试源没有实现 `categoryContent`，不是运行时问题。

### JS runner 重置恢复

临时现代 ESM 源第一次 `homeContent` 用 `local` 标记后延迟 4 秒；`JsRuntime(timeout=1)`：

```text
第一次: runner 超时（>1.0s）
reset + init 后: homeContent 返回合法 class/list
```

`_probe_js` 批次级测试同样恢复：home 超时后重置，重放 `init + home`，`home ok=True`；后续 category 因测试源未实现而失败，不再出现“运行已 broken”的连锁失败。

### 语法检查

```text
python -m compileall -q script                                      # 通过
node --check script\vendor\node_runner\runner.mjs                   # 通过
```

## 5. 仍未做

- Python 超时线程无法强杀，旧源码线程可能继续在后台跑；当前只保证探针不再等它，并换新命名空间重新加载。
- JS `reset()` 会丢掉模块级状态，必须重新 `init`；依赖 init 内拉取的密钥/登录态的源会重新执行 init，这是预期代价。
- 真实 9978 proxy、缓存 single-flight/容量上限、跨进程文件锁、真正流式 `openStream` 仍未做。
