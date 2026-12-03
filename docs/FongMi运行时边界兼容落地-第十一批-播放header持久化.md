# FongMi 运行时边界兼容落地：第十一批（播放 header 持久化到 VideoProbe）

## 背景

第十批让 play 返回的 `header` 参与了 pipeline 的直链复核和 4K 探测，但报告层没有保存它：

- `SiteReport` 只有 `play_url`，没有 `play_headers`；
- `script_probe` 写入 `additional` 时只写 `play_url`；
- VideoProbe/T4 的 ffprobe 请求仍按站点 api 推导 Referer，拿不到源声明的 Cookie/UA/Referer，防盗链站点会在测速层再次被判失败。

## 本批改动

### 1. `SiteReport.play_headers`

`checker.py` 新增字段：

```python
play_headers: dict = field(default_factory=dict)
```

`pipeline.py`：

- 新增 `_media_headers_for_play(play_raw)`，统一合并 proxy 头和 play 头；
- `_run_play_candidates()` 把 `media_headers` 写入 `StepResult.sample`；
- py 和 js 两条链路在写入 `rep.play_mode/play_parser` 后同步写 `rep.play_headers`。

### 2. `script_probe` 写入 additional

`script_probe.py` 在写 `play_url` 时同步写：

```python
site.additional["play_headers"] = {...}
```

只保留字符串/数字/布尔值，非 dict 或空 dict 不写。

### 3. VideoProbe 使用 play header

`video_probe.py` 的 `_ff_headers()`：

- 仍从站点 api 推导基础 Referer；
- 再合并 `additional["play_headers"]`，源声明的 Referer/Cookie/UA 覆盖默认值；
- ffprobe 测速请求因此能通过此前播放校验已通过的防盗链条件。

## 验证

- `SiteReport` `asdict` 输出包含 `play_headers`。
- `_run_play_candidates` 对带 `header` 的 play 返回，`sample["media_headers"]` 为 `{"Referer": "...", "Cookie": "..."}`。
- `VideoProbe._ff_headers` 对带 `additional["play_headers"]` 的 item 返回合并后的头，源 Referer 覆盖 api 默认 Referer。
- `python -m compileall -q script` 通过。

## 限制

- 只对 py/js 链路生效；CMS/T4 没有 playerContent header 概念，仍按原逻辑推导。
- 缓存恢复逻辑没有专门迁移 `play_headers`；旧缓存条目本身也没有这个字段，命中旧缓存时只能按 api 推导 Referer。
- 未跑 155 条真实源全量回归。
