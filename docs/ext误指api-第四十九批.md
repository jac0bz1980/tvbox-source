# ext 误指向 api 文件（第四十九批）

## 现场

`output/tvbox/js.json` 里 29 个 drpy 站点有 11 个 `ext` 与 `api` 变成了同一个地址：

```
✡️六维磁力┃Js   api=https://sub.degeweb.top/spider/js/61765538_drpy2.js
                ext=https://sub.degeweb.top/spider/js/61765538_drpy2.js
```

正确形态应是 `ext=https://sub.degeweb.top/spider/js/ext/a2556bbd_6v.js`。

## 根因

在 `exporter_helper._resolve_local()` 里，非 jar 类型统一取 `additional["sha256"]` 做内容索引兜底：

```python
else:
    sha = str(site_additional.get("sha256") or "")
```

这个 `sha256` 是**探测阶段落盘 api 驱动时写进去的**（`store_asset(..., meta=site.additional)`）。drpy 站点的 api 是驱动（`drpy2.min.js`），ext 才是真正的规则脚本，两者是不同文件；用 api 的 sha 去查索引，必然命中 api 文件，于是 ext 被改写成和 api 同一个路径。

叠加第二个坑：`_name_matches("ext", url)` 用 URL 文件名做 slug，drpy 的 ext 和 api 常常都叫 `drpy2.min.js`，按文件名也能匹配到 api 副本。

第三处：ext 原有的记账路径（`probe_ext[].path` / `jar_ext[].path`）在调用 `_resolve_local()` 时被忽略，先用「错误的自愈结果」，只在为空时才回退到记账路径。

## 修复

1. `_resolve_local()` 对 `kind == "ext"` **不再借用** `additional["sha256"]`：只用 ext 自身 URL 到 `spider/{jar,js,py}/ext` 认领，且候选必须是发布树内、非 cache 的真实文件。
2. 新增 `_local_ok()`：存在性 + 非 cache + 必须落在 `output/spider` 内。
3. ext 改写顺序改为「先信探测记账的 ext 路径，失效再按 ext URL 认领」，避免自愈覆盖正确路径。
4. 结果由 `_ref_link()` 继续做发布树与 ASCII 校验。

## 验证

同一批缓存中 1413 个含 ext 的站点：

- `api == ext`（本地地址）数量：修复前 11（js.json 实测）→ 修复后 **0**；
- 11 个原先错误的 drpy 站点全部恢复成 `spider/js/ext/<sha8>_<规则名>.js`，且文件真实存在；
- `checked=2001 / rejected=0 / fallback=0`。

`js.json` 需要重跑一次导出（`python3 -m script.main --mode once --http`）才刷新；修复只影响导出阶段，不需要重新探测。

## 回退

完成后快照：`backup/rollback-20261211-072412-第四十九批-ext误指api-完成`；上一批完成快照 `第四十八批-相对地址统一-完成` 即为本批改动前状态。
