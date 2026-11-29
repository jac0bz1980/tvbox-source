# js.json 站点准确率分析（只分析，暂不改代码）

分析对象：`output/tvbox/js.json`、`config/export.json`、`config/template.json`、`output/cache/probe_cache.json`、`script/service/export/tvbox_exporter.py`、`script/service/export/exporter_helper.py`、`script/service/probe/*`、`script/vendor/spider_doctor/*`。

## 一、当前 js.json 的真实构成

`js.json` 共 13 个站点，不是 13 个 JS 源：

- **10 个真 JS 源**：极影、兔小贝、apple、聚合短剧、Emby4K、百度短剧、金牌影院、剧和短剧、qqjs、网易公版影像
- **3 个模板默认站点**：py_douban11（首页）、spider（盘搜）、影探（CMS/T4）
- **1 个明显类型错误**：py_douban11 是 `type=3`，但 `api` 指向 `.py` 文件，放在 JS 配置里客户端无法执行

## 二、为什么这些站会被写进 js.json

### 1. js 任务只按 probe_level 筛，没有按视频质量筛

`config/export.json` 的 js 任务当前是：

```json
"SiteType": ["js"],
"probe_level": 700,
"sites_csp_num": 50,
"parses_num": 50
```

`probe_level` 只由 `home/category/detail/play/search` 五步决定，**不包含真实媒体质量**。`play` 步骤返回“可播放地址”就算通过，不要求后续视频真正可播。

`js.json` 没有配置 `speed_min_kbps`，所以 `filter_by_video_quality` 在导出时直接 `return items`，VideoProbe 写入的 `speed_status`、`video_ok`、`speed_kbps` 完全不参与入选。

结果：10 个 JS 源全部达到 700+ 被保留，其中 5 个缓存标记为 `speed_status=failed`：

- apple
- Emby4K
- 百度短剧
- 金牌影院
- 网易公版影像

### 2. 模板默认站点在过滤之后才合并，绕过了所有筛选

`tbox_exporter.py` 的顺序是：

1. `SiteType` 过滤
2. `SiteClass` 过滤
3. demo 关键词过滤
4. `probe_level` 过滤
5. `speed/4K` 过滤
6. **最后 `tpl["sites"] = merge_template_array(tpl.get("sites", []), site_objs)`**

`template.json` 里写死的 3 个站点（py_douban11、spider、影探）在最后一步合并，**第 1~5 步都管不到它们**。因此：

- `py_douban11` 的 `probe_level=30`，仍被写入
- `影探` 的 `probe_level=530`，仍被写入
- `spider` 没有缓存、没有 `probe_level`，`filter_by_probe_level` 对缺失 level 的规则是“放行”，也仍被写入

这不是 js 任务独有的问题，所有使用同一模板的导出任务都会带这 3 个默认站点。

### 3. ScriptProbe 的 play 步骤对 401/403 过于宽松

`spider_doctor/core/pipeline.py` 的 `_media_reachable` 把 `401/403/405/501` 放进 `_PASS_UNVERIFIED`，认为“可能是防盗链，不能判死”。而 `_verify_play` 对直链只做一次 Range 请求，遇到 403 仍可能返回“直链可达（防盗链未校验正文）”。

结果是：一个实际返回 403 的播放地址，可能把 `play` 步骤记为 ok，从而把 `probe_level` 推到 730。真正到客户端播放时才会暴露 403/HTML。

### 4. VideoProbe 的请求头与脚本真实播放头不一致，产生假失败

`VideoProbe._ff_headers` 默认把 **站点 API 的域名** 当成 `Referer`：

```python
api = str(getattr(item, "api", "") or page)
referer = f"{parsed.scheme}://{parsed.netloc}/"
```

但脚本 `play()` 返回的 header 才是客户端真正会用的 header。对 CDN 直链，错误 Referer 会直接 403：

- 百度短剧：脚本返回 `Referer: https://mbd.baidu.com`；VideoProbe 却用 raw.githubusercontent.com 当 Referer，结果 403
- 金牌影院：脚本返回 `Referer: https://www.x8kb9k8.com/`；VideoProbe 用了 API 源站，结果 403
- 网易公版：脚本/规则应使用 `https://www.163.com/`；VideoProbe 用了 GitHub 源，结果 403

`VideoProbe` 的 ffprobe 超时默认只有 6 秒（缓存里的 `speed_msg` 可以看到 `ffprobe_timeout 6s`），对慢 CDN / 大 MKV 太短：

- apple 的 HLS 首字节约 6.0 秒，缓存判失败；用 20 秒 ffprobe 复核为 720p H.264，时长约 195 秒
- Emby4K 的 MKV 首字节能返回，但 6 秒内 ffprobe 没完成；用 20 秒复核为 1080p H.264/E-AC3/多字幕，时长约 6395 秒

### 5. 播放地址是快照，令牌会过期

VideoProbe 测的是探测时刻的 `play_url`，很多地址带 `auth_key` / 签名：

- 金牌影院缓存地址的 `auth_key` 时间戳是 `2026-11-29 00:18:19`，而缓存探测时间是 `00:46:31`
- 即使站点脚本下次会生成新地址，旧快照的失败也会被写进 `speed_status`

所以 `speed_status=failed` **不能直接等价于站点不可用**；它只说明“这个探测时刻的快照没测过”。

### 6. 缓存 24 小时复用，旧结果会继续被导出

`config.ini`：

```ini
enable_probe_cache = true
cache_ttl_hours = 24
cache_max_age_hours = 168
```

`ProbeCache.split` 对未过期站点直接复用旧结果。`js.json` 里：

- 网易公版：`probe_cached=True`，`last_probe=2026-11-28 09:30:20`，缓存年龄约 14.6 小时
- py_douban11：`probe_cached=True`，约 5.7 小时

其余 JS 源是 0 小时新探测。网易这类站点如果期间接口/密钥变化，旧结果仍会被当成有效。

### 7. Node 探针的兼容范围比客户端 QuickJS 宽

`node_runner/runner.mjs` 的出口判定支持 5 种：

```text
__jsEvalReturn() → export default → exports.* → globalThis.* → var rule + drpy2
```

并且会把 `assets://js/lib/...` 映射到本地 `lib`，还会远程加载 `import "https://down.nigx.cn/qu.ax/*.js"`。这意味着：

- `export default` 的脚本（apple、Emby4K、金牌影院、qqjs）在 Node 探针里能跑
- 远程 `import` 的 drpy2 脚本（兔小贝、网易）在 Node 探针里也能跑
- 相对 `import './lib/crypto-js.js'` 的聚合短剧也能靠 Node 模块解析跑起来

但 TVBox / QuickJS 客户端不一定支持同样的模块路径、远程 import、`assets://` 资源。探针通过 ≠ 客户端能加载，这是“探针 A、客户端不能用”的结构性盲区。

### 8. 其他会放大问题的点

- `js.json` 的 `parses` 只有一条 `测试解析00`，且没有 `ext.flag`；当前 `template.json` 已恢复 4 条解析器，但 `js.json` 没有重新生成。依赖 `parse:1` / `jx:1` 的站点可能因此拿不到合适解析器。
- `聚合短剧` 和 `剧和短剧` 实际是同一套短剧源/同一播放地址，属于重复源；不影响“能不能用”，但会虚增站点数。
- `极影` 的 `ext` 是 `http://cmsyun2.qijiyun.vip/api.php/app/`，直接请求 404，但探针仍给 730；说明 `probe_ext_status` 失败没有进入评分。
- 网易的 `api`/`ext` 是 `https://gh-proxy.com/https:/raw.githubusercontent.com/...`，少了一个 `/`；当前主机能访问，但客户端 URL 解析/代理行为不一定一致。

## 三、13 个站点逐条核对

缓存状态 + 当前主机复核结果：

| 站点 | 类型 | probe_level | 缓存 speed | 当前复核 | 判断 |
|---|---|---:|---|---|---|
| py_douban11 | 模板默认 | 30 | no_url | 无播放地址 | 不是 JS 源，且是坏站 |
| spider | 模板默认 | 无 | 无 | API 可访问，未探测 | 绕过过滤，未验证 |
| 影探 | 模板默认 | 530 | failed | 无播放地址 | 不是 JS 源，播放未通过 |
| 极影 | JS | 730 | ok | mp4 206 | 正常 |
| 兔小贝 | JS/drpy | 730 | ok | mp4 206 | 直链正常，依赖远程 import |
| apple | JS | 730 | failed | HLS 206 + ffprobe 720p | 探针 6 秒超时误判 |
| 聚合短剧 | JS | 720 | ok | mp4 206 | 正常，相对 import 有客户端风险 |
| Emby4K | JS | 730 | failed | MKV 206 + ffprobe 1080p | 探针 6 秒超时误判 |
| 百度短剧 | JS | 730 | failed | 正确 Referer 下 mp4 200 | 探针 Referer 误判 |
| 金牌影院 | JS | 730 | failed | 正确 Referer 下 m3u8 200 | 探针 Referer 误判 + 令牌时效 |
| 剧和短剧 | JS | 720 | ok | mp4 206 | 正常，和聚合短剧重复 |
| qqjs | JS | 730 | ok | HLS 200 | 正常，`export default` 有客户端兼容风险 |
| 网易公版 | JS/drpy | 730 | failed | 正确 Referer 下 mp4 200 | 探针 Referer 误判 + 畸形 URL + 缓存旧 |

关键点：**10 个 JS 源的缓存播放地址在当前主机上都能取到媒体**，其中 5 个被缓存判 failed 的站点，问题在探测口径而不是直链本身。

## 四、建议方案（按优先级，暂不改代码）

### P0：先把“模板默认站点”从 js 输出中剥离

最省事、无需改代码的做法：

- 新建 `config/template-js.json`，复制 `template.json`，把 `"sites"` 改成 `[]`，保留 `parses/lives/flags` 等公共段
- `config/export.json` 的 `js.json` 任务指定 `TemplateFile: "template-js.json"`
- 这样 js.json 只会包含真正的 JS 源，3 个默认站点不再出现

如果暂时不改模板文件，至少在验收时把 `py_douban11/spider/影探` 从 js.json 结果中剔除，不要把它们计入 js 源可用率。

### P0：给 js 任务加媒体质量门槛，但必须先修探针误判

不能直接给 js 任务加 `speed_min_kbps`：当前 5 个 failed 里至少 5 个是误判，直接加阈值会把可用的 apple、Emby4K、百度短剧、金牌影院、网易公版一起误杀。

建议顺序：

1. VideoProbe 改为使用脚本 `play()` 返回的真实 header，而不是拿 API 域名拼 Referer
2. 对 403 做二次重试：脚本 header、无 Referer、常见站点 Referer 三种组合都试；只有全部失败才判 failed
3. ffprobe 超时从 6 秒提高到 15~20 秒；大 MKV / 慢 CDN 单独放宽
4. 对带 `auth_key/t=sign/expire` 的 URL，记录过期时间；探测时已过期的不判死，改用 fresh resolve
5. 以上修完，再在 js 任务加 `speed_min_kbps`（建议 300 KB/s）或 `video_ok` 门槛

验收标准：只剔除“多种 header 组合 + fresh resolve 后仍失败”的站，不能因为单次快照失败就删。

### P1：区分“未验证”和“已失败”

当前 `_PASS_UNVERIFIED` 把 401/403 当通过，`probe_level` 会虚高；但 VideoProbe 又把 403 当失败，两个口径互相矛盾。建议统一为三态：

- `ok`：真实媒体 200/206，正文是 m3u8/MP4/MKV/FLV，或 ffprobe 识别成功
- `unverified`：403/401/超时/需要客户端 header，不能判死，但也不能算 A
- `failed`：多组合重试 + fresh resolve 后仍 404/HTML/JSON/连接失败

导出时：`ok` 必留；`unverified` 只在不要求“实测可播”的任务保留；`failed` 剔除。

### P1：客户端兼容性烟测，而不是只看 Node 探针

对每个 JS 源至少做一次真实客户端/QuickJS 烟测：

- 能否加载 `api` 和 `ext`
- 首页/分类是否有数据
- 搜索是否能返回
- 详情是否能出集
- 播放是否能出直链，且客户端播放器能起播

重点检查：

- `export default` 出口的 apple、Emby4K、金牌影院、qqjs
- 远程 `import` 的兔小贝、网易
- 相对 `import './lib/crypto-js.js'` 的聚合短剧
- `py_douban11` 这种 `.py` 文件绝不应进入 JS 任务
- `网易` 的 `https:/` 畸形 URL 必须归一化为 `https://`

### P1：把“源可达性”和“播放可达性”分开缓存

现在 `probe_cache` 24 小时复用，源健康和播放快照混在一起。建议拆成两层：

- 源/接口健康：24 小时可复用
- 播放快照：1~2 小时，或每次导出前 fresh resolve
- 导出只使用“本次运行”的播放结论，不拿 14 小时前的 `speed_status` 当依据

`网易` 当前 14.6 小时缓存就是典型风险。

### P2：API 托管与镜像策略

10 个 JS 源里至少有 6 个的 `api` 在 GitHub raw / gh-proxy 上：

- Emby4K、百度短剧、剧和短剧、qqjs：raw.githubusercontent.com
- 兔小贝、网易公版：gh-proxy.com

当前主机能访问，不代表电视端能访问。建议：

- 优先选择国内可稳定访问的镜像/对象存储
- 统一走 gh-proxy 并校验 `https:/` 与 `https://` 写法
- 对 `api`/`ext` 增加客户端网络可达性检查，而不是只在服务器侧 HEAD
- 对 raw GitHub 源，至少提供备用镜像或本地缓存

### P2：去重与解析器同步

- `聚合短剧` 与 `剧和短剧` 共用同一播放地址，按规范化播放地址/脚本内容 hash 去重
- `js.json` 重新生成，让当前 4 条 `parses` 进入输出；当前 js.json 只有一条旧解析器，VIP 线路会缺解析能力
- `极影` 的 ext 404 需要单独确认是“预期 CMS 根路径”还是“真的坏了”，不要把 `probe_ext_status=fail` 直接忽略

### P2：阈值文档对齐

`score.py` 文档写的是 `630 → js/tiny`，实际 `export.json` 的 js 任务用的是 `700`。两者不一致。

当前不建议为了数量把 js 降到 630：630 会放进“缺搜索/缺播放”的站，只会让准确率更差。建议把文档改成“js 默认 700，低质场景才用 630”，或者配置里显式注释。

## 五、预期效果

按上述顺序修完后，js.json 的构成应该从：

```text
13 = 10 JS + 3 模板默认
```

变成：

```text
约 10 个真 JS 源（默认站点为 0）
其中：ok/可用 = 5~10，unverified 单独标记，failed 才剔除
```

如果只做“加 speed 阈值”而不修 VideoProbe，预计会误删 apple、Emby4K、百度短剧、金牌影院、网易公版这 5 个当前直链可用的站，准确率反而下降。

## 六、最短验收清单

1. js.json 不再出现 py_douban11、spider、影探
2. 每个 JS 源都有 `api`、`ext` 可加载记录，且 URL 已归一化
3. 每个 JS 源有 fresh `speed_status`，缓存年龄不超过 2 小时
4. `failed` 只在“脚本 header / 无 Referer / 站点 Referer”三种组合都失败后出现
5. 真实客户端能完成：打开站点 → 分类/搜索 → 详情 → 播放起播
6. 当前 4 条 parses 已进入 js.json
