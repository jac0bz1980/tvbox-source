# HTTP 根固定 output 与去除发布目录（第四十二批）

## 一、需求

上一批（第四十一批）为了"公网客户端能命中资源"，做过一套"发布目录"方案：`--http` 根目录指向 `output/publish`，导出后把 JSON 和引用到的资源复制进 publish，再由 Docker/GitHub Actions 一起预建、清理、上传、提交。

实践下来这套是多余的：`output` 目录本身就是 `tvbox/*.json` + `spider/{jar,js,py,ext}` 的同一棵树，`relative` 档的 `../spider/...` 和 `url` 档的 `rewrite_base_url + /spider/...` 在 `output` 下同样成立。镜像一份 publish 只是多了一次全量复制（大 jar 尤其费时费盘），还带来"两份文件不同步"的隐患。

本次要做的是**只回退这一层**：

1. 删除 `[other] publish_dir` 设置项及其全部功能；
2. `--http` 静态服务根目录**固定为 `output`**，同时去掉 `--http-root`；
3. 同步清理 Docker / GitHub Actions / 配置注释 / 文档里的 publish 痕迹。

**保留**：三档 `rewrite_local_path`（`false`/`relative`/`url`）、`rewrite_base_url`、四道校验、`output/report/local_refs.md` 报告，以及第四十一批落地的资源命名 `<md5前8位>_<站名拼音或英文站名>.<ext>`。

## 二、代码改动

| 文件 | 改动 |
| --- | --- |
| `script/config/settings.py` | 删除 `publish_dir` 字段；保留 `rewrite_local_path`、`rewrite_base_url` |
| `script/config/config_loader.py` | 删除 `publish_dir` 读取与 `AppSettings` 传参 |
| `script/workflow/main_workflow.py` | 导出 setting 不再传 `publish_dir` |
| `script/service/export/tvbox_exporter.py` | 删除 `publish_dir` 变量、`json_files`/`ref_list` 收集、导出后发布同步块、`sync_publish_dir` import；报告调用回到两参 |
| `script/service/export/exporter_helper.py` | 删除 `sync_publish_dir()` 与 `_copy_if_changed()`；`rewrite_to_local_path()` 回到两返回值 `(csp, stat)`；报告表头去掉"资源数"列与发布汇总 |
| `script/main.py` | `--http` 直接 `run_static_http(host, port, output_root)`；删除 `--http-root` 与 publish 兜底 |
| `script/service/http/static_server.py` | docstring 改为"根目录固定为 output" |

改写逻辑本身没有变化：只在"本轮真下载到本地"的文件上改地址，依然走 存在性 / ASCII 文件名 / 路径安全 / base_url 四道闸。

## 三、配置

`config/config.ini`、`config/config.limit.ini` 的 `[other]`：

```ini
rewrite_local_path = url
rewrite_base_url  = https://sub.degeweb.top
```

- `publish_dir` 行与相关注释已删除；
- `rewrite_base_url` 的注释改为"应指向 output 目录对外暴露的地址；内置 HTTP 根目录固定为 output，可直接填 `http://<host>:8000`"。

外网部署建议：把 `output` 目录整体交给 Nginx/反向代理（或内置 `--http` + 端口映射），`rewrite_base_url` 填该站点的根地址，资源 URL 就是 `<根>/spider/jar/<md5>_<拼音>.jar`。

## 四、Docker / Actions

- `Dockerfile`：`mkdir` 去掉 `output/publish/*` 五项；顶部注释改为"`--http` 根目录固定为 `/app/output`"。
- `docker/entrypoint.py`：`OUTPUT_DIRS` 去掉 publish 五项；`probe_settings` 只打印 `rewrite_local_path` 与 `rewrite_base_url`。
- `docker-compose.yml`：`--http` 注释改为"根目录=output"。
- `.github/workflows/run.yml`：
  - `Clear previous exports` 只清 `output/tvbox`、`output/moontv`；
  - 上传产物去掉 `output/publish`；
  - `git add` 去掉 `output/publish`；
  - commit message 回到 `chore: refresh tvbox/moontv/spider outputs [skip ci]`。

## 五、验证清单

```bash
# 1. 编译
python3 -m compileall -q script docker

# 2. 配置解析：不应再有 publish_dir
TVBOX_CONFIG_INI=config/config.ini PYTHONPATH=. python3 -c "
from script.config.config_loader import load_app_settings as L
s = L(); print(s.rewrite_local_path, repr(s.rewrite_base_url), hasattr(s, 'publish_dir'))"
# 期望：url 'https://sub.degeweb.top' False

# 3. 代码里没有 publish 残留
grep -rn "publish_dir\|sync_publish_dir\|http-root" script docker config Dockerfile .github docker-compose.yml README.md DOCKER.md

# 4. YAML 合法
python3 -c "import yaml; yaml.safe_load(open('.github/workflows/run.yml', encoding='utf-8'))"
```

e2e 建议再跑一轮 `rewrite_local_path = url` 的导出，确认 JSON 里写的是
`<rewrite_base_url>/spider/jar/<md5>_<拼音>.jar`，且 `output/report/local_refs.md` 只有五列表头。

## 六、回退

```
backup/rollback-20261210-000348-去除publish_dir前
```

```
robocopy "E:\Download\Project\tvbox-source\backup\rollback-20261210-000348-去除publish_dir前" "E:\Download\Project\tvbox-source" /E /XD backup output __pycache__ /XF _MANIFEST.json
```

（`/E` 只覆盖同名文件，不会删除目标端新增的文件；如果需要清掉旧的 `output/publish`，手动删除即可。）

## 七、遗留说明

- 历史生成的 `output/publish/` 目录仍可能留在磁盘上，程序已不再读写它，可以直接删除。
- 之前那批文档（第四十批、第四十一批）里关于 publish 的描述已加"已撤销"标注，不再作为当前口径。
