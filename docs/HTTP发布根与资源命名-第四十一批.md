# HTTP 发布根与资源命名（第四十一批）

> 状态：本批的**资源命名**部分仍然有效；**发布目录 `publish_dir` / `--http` 根目录指向 publish / `--http-root`** 三块已在第四十二批撤销（HTTP 根目录固定为 `output`），见 `HTTP根固定output与去除发布目录-第四十二批.md`。

## 一、本次三件事

1. ~~`--http` 静态服务根目录从 `output_dir` 改为发布目录（`[other] publish_dir`；未配置时退回 `output_dir`），并新增 `--http-root` 覆盖入口。~~（已撤销）
2. 下载落盘的资源文件名统一为 `<url md5前8位>_<站名拼音或英文站名>.<ext>`，中文站名用 `pypinyin` 转拼音。（保留）
3. ~~Docker / GitHub Actions 同步：预建、清理、上传、提交 `output/publish`。~~（已撤销）；新增 `pypinyin` 依赖（保留）。

## 二、HTTP 根目录（已撤销）

现在的实现（第四十二批）是固定 `output_dir`：

```python
parser.add_argument("--http", action="store_true", help="开启静态HTTP文件服务，根目录固定为output目录")
run_static_http(args.http_host, args.http_port, output_root)
```

原因：`output` 本身就是 `tvbox/*.json` + `spider/{jar,js,py,ext}` 的同一棵树，正好和 JSON 里的
`../spider/...`（relative 档）/ `rewrite_base_url + /spider/...`（url 档）对齐，不需要再镜像一份发布目录：

- 订阅：`http://<host>:8000/tvbox/tvbox.json`
- 资源：`http://<host>:8000/spider/jar/<md5>_<拼音>.jar`

配合配置：

```ini
[other]
rewrite_local_path = url
rewrite_base_url = http://<host>:8000
```

静态服务保留原有的路径穿越防护（`translate_path` 只允许根目录内）。

## 三、资源文件名

`script/service/probe/asset_store.py` 新增：

| 函数 | 作用 |
| --- | --- |
| `_url_md5_8(url)` | URL（去 query/fragment）md5 前 8 位 |
| `station_slug(name, fallback)` | 站名 → ASCII slug：`pypinyin.lazy_pinyin` 拼接后只保留字母数字，最长 40 字符；无库/无中文时用 fallback（URL 主机名） |
| `asset_filename(url, site_name, ext_hint)` | 组装 `<md5>_<slug><ext>`，ext 取 URL 后缀，取不到用 ext_hint（jar/js/py） |

生效位置：

- jar：`jar_probe` 通过后 `copy_to_final(..., asset_filename(jar_url, item.name, ".jar"))`；
- js：`script_probe` 落盘 `output/spider/js/<md5>_<拼音>.js`；
- py：`script_probe` 落盘 `output/spider/py/<md5>_<拼音>.py`；
- ext：`download_ext_files(..., site_name=...)` 直接按同样规则命名，落在 `spider/js/ext`、`spider/jar/ext`。

缓存仍按 URL 指纹命名（`<hash>_<原名>`），不参与发布；改名只发生在"复制到正式目录"这一步，
所以不会破坏跨轮复用。

导出侧的 `_jar_fallback` 同步适配：先按 `<md5>_*.jar` 前缀在 `output/spider/jar` 里认领（目录只列一次并缓存），
再退回旧命名（URL basename），保证老缓存也能被认到。

示例：

```
23eb18a6_yingtanyingshi.jar     # 影探影视
4d4fccc8_cctv6dianying.js       # CCTV-6 电影
d910f05d_88kanqiu.json          # 88看球
```

## 四、Docker（发布目录部分已撤销）

- `Dockerfile`：现在只预建 `output/tvbox`、`output/moontv` 与 `output/spider/...`，不再建 `output/publish`。
- `docker/entrypoint.py`：`OUTPUT_DIRS` 不含 publish；`probe_settings` 只打印
  `other: rewrite_local_path / rewrite_base_url`。
- `script/requirements.txt` 新增 `pypinyin>=0.51.0`（Docker 构建会一并安装）。

## 五、GitHub Actions（run.yml，发布目录部分已撤销）

- `Clear previous exports`：只清 `output/tvbox`、`output/moontv`；
- `Upload output artifacts`：产物为 `output/tvbox`、`output/moontv`、`output/run-*.log`；
- 提交：`git add` 覆盖 `output/tvbox`、`output/moontv`、`output/spider/{py,js,jar}`（排除 `cache/`），
  commit message 回到 `chore: refresh tvbox/moontv/spider outputs [skip ci]`；
- 运行时缓存策略不变（`output/cache`、`output/spider/*/cache`）。

## 六、验证

- `compileall`（`script` + `docker`）全绿；
- 命名单测：中文站名 → `23eb18a6_yingtanyingshi.jar`；`CCTV-6 电影` → `4d4fccc8_cctv6dianying.js`；`88看球` → `d910f05d_88kanqiu.json`；
- `translate_path` 正常命中 `tvbox/tvbox.json`，路径穿越仍被拦回根目录；
- 导出 e2e（`url` 档 + `rewrite_base_url=http://127.0.0.1:8000`）：JSON 里得到
  `http://127.0.0.1:8000/spider/jar/23eb18a6_yingtanyingshi.jar`、`.../spider/js/1b095b2c_yingtanyingshi.js`；
- `_jar_fallback` 按 md5 前缀成功认领新命名 jar。

## 七、已知边界

- `pypinyin` 未安装时不报错，但中文站名会退回 URL 主机名（slug 可能不够直观）；Docker/CI 已在 requirements 里固定安装。
- 同一 URL 被多个站点引用时，会按各自站名生成多份文件（md5 相同、slug 不同），占用一点重复磁盘。
- 旧命名资源仍留在 `output/spider/*` 与仓库历史里，不自动删除；需要的话可以手动清一次。
- HTTP 服务仍是单线程 `HTTPServer`（内网/小规模够用），公网高并发建议前置 nginx/CDN。

## 八、回退

```
backup/rollback-20261209-182447-HTTP发布根与资源命名落地前
```

```
robocopy "E:\Download\Project\tvbox-source\backup\rollback-20261209-182447-HTTP发布根与资源命名落地前" "E:\Download\Project\tvbox-source" /E /XD backup output __pycache__ /XF _MANIFEST.json
```
