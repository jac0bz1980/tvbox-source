# FongMi 运行时边界兼容落地：第十五批（加载期名称容错与 init 返回值）

日期：2026-12-03

## 1. 问题与根因

第二轮 155 条真实源全量回归留下两个运行时侧问题：

### 1.1 init 返回值被 JSON 序列化

12 条源报：

```text
init 失败: PyRuntimeError: init 失败:
TypeError: Object of type Spider is not JSON serializable
```

根因是 `PyRuntime._call()` 对所有非字符串返回值统一执行 `json.dumps`。`init` 本来只负责初始化，但部分源写成 `return self`、`return True` 或返回 Spider 对象，序列化时失败。

### 1.2 init 前调用 getName()

5 条源报：

```text
AttributeError: 'Spider' object has no attribute 'cfg'
AttributeError: 'Spider' object has no attribute 'name'
```

不是 Python 基类缺少字段。实际调用链是 `load_spider()` 在构造完 Spider 后、执行 `init` 前，为 `meta["name"]` 调用了 `inst.getName()`。部分源把 `cfg` / `name` 初始化放在 `init` 里，此时属性还不存在；异常直接让整个源加载失败。

涉及：`drAPP`、`py_河豚4Kpy`、`py_起点有声`、`1`、`2`。

### 1.3 带原始中文的远程源 URL

定向复测时还发现 `_fetch()` 直接把原始中文 URL 交给 `urllib.request`，在 Windows 下触发：

```text
UnicodeEncodeError: 'ascii' codec can't encode characters
```

回归主链路因为 ScriptProbe 先下载、再传本地路径，未暴露该问题；直接 `PyRuntime(url, ...)` 时会触发。

## 2. 代码改动

文件：`script/vendor/spider_doctor/runtimes/py_runtime.py`

1. `init()` 的 `_do_init()` 不再返回 `self.spider.init(...)` 的返回值，统一 `return None`。`init` 只保留异常结果，返回值不参与契约和序列化。
2. `load_spider()` 的 `meta["name"]` 获取改为容错：
   - 先尝试 `inst.getName()`；
   - 失败时退回实例 `name` 属性；
   - 再退回 `site_key`；
   - 最后退回源文件名。
3. `init()` 成功后重新调用一次 `getName()`，只更新 `meta["name"]`，失败静默忽略。这样 `init` 里才设置 `cfg/name` 的源也能在日志里显示正确名称。
4. `_fetch()` 用 `urllib.parse.quote()` 转义 URL，保留 `:/?#[]@!$&'()*+,;=%`，既支持原始中文路径，也不会二次编码已有 `%XX`。

没有给 Python 基类强加 `cfg/name` 默认字段：FongMi 的 `base/spider.py` 本身没有这些字段，问题在于桌面端提前调用 `getName()`，补默认字段会掩盖源侧初始化时序。

## 3. 定向验证

### 3.1 原 12 条 init 序列化失败源

逐条 `PyRuntime(url, key, ext, timeout=8/15)` 加载并 `init`，全部不再报 `Spider is not JSON serializable`：

```text
茶杯狐 OK
短剧巴士 OK
py_wuwuduanju2 OK
py_sm OK
py_动漫巴士 OK
py_pynew019xiongmaozhib OK
py_duanjubashi OK
动漫巴士 OK
py_dongmanbashi OK
py_首映网 OK
py_短剧巴士 OK
wzxxcz_f897755e5f3c OK（init 约 20.7s，默认 30s 内完成）
```

### 3.2 原 5 条 cfg/name 失败源

```text
drAPP OK meta=河豚
py_河豚4Kpy OK meta=河豚
py_起点有声 OK meta=起点有声网
1 OK meta=豆瓣
2 OK meta=哔哩哔哩
```

### 3.3 init 返回 self 的合成源

临时源 `init()` 返回 `self`，`homeContent()` 返回 `{"class": []}`：

```text
init=ok
homeContent 正常返回
meta=dummy（加载期回退），init 后无异常
```

### 3.4 编译

```text
python -m compileall -q script
通过
```

## 4. 修复后全量回归

命令：

```powershell
cd E:\Download\Project\tvbox-source
python -u -m script.main --mode once
```

日志：`output/regression-20261203-155-r3.log`

- 总耗时：1220.4 秒（20 分 20 秒）
- 退出码：0
- Filter 后：`cms=71, csp=1028, lives=161, parses=155`
- CSP：1028→776，剔除 252，ext 降级 39
- CMS：71→34
- 解析器 155 条：保留 63，`alive=1 unverified=59 blocked=3 dead=92`
- 直播 161 条：保留 136，可用 121、本地代理 15、失效 22、非法 3
- 脚本探针：输入 776、输出 776；A=397、B=55、C=71、D=252，可用 397
- 视频测速：输入 811、测速 20、流畅 2
- 4K：探测 30、确认 6

错误计数：

| 错误 | 第二轮 | 第三轮 |
|---|---:|---:|
| `Spider is not JSON serializable` | 12 | 0 |
| `AttributeError: 'Spider' object has no attribute` | 5 | 0 |
| `RuntimeUnsupported` | 0 | 0 |
| `RuntimeContractError` | 0 | 0 |
| `RuntimeTimeout` | 10 | 4（均在 4K） |
| `timeout>50s` | 36 | 36 |

修复源在第三轮的状态：

- `drAPP`、`茶杯狐`、`py_wuwuduanju2`、`py_河豚4Kpy`、`py_首映网`：A 级可用
- `py_起点有声`、`py_短剧巴士`、`py_动漫巴士`、`动漫巴士`、`py_dongmanbashi`：B 级
- `py_sm`、`py_pynew019xiongmaozhib`、`短剧巴士`、`wzxxcz_f897755e5f3c`：B 级
- `1`、`2`：C 级，属于源侧只支持部分步骤，不再是加载失败

## 5. 结论与剩余问题

本轮两个运行时缺陷已消除，且没有引入新的 `RuntimeUnsupported` / `RuntimeContractError`。`init` 返回值语义现在与“初始化只产生副作用”一致；名称获取也不再阻断源加载。

剩余失败主要是源侧或外网：

- 36 条 `timeout>50s`
- 3 条 py 源 `SyntaxError`
- 2 条 `KeyError: 'content'`
- 4 条 `RuntimeTimeout`，均在 4K 探测的短超时调用
- CMS/直播/CSP 的 DNS、403、连接拒绝

下一批可继续处理跨进程缓存文件锁、`openStream` 真流式、`ws/connect` 桌面实现，或把 `RuntimeTimeout` 的 4K 调用超时与步骤预算再拆细。
