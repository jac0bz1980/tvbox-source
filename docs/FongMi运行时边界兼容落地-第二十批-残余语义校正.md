# FongMi 运行时边界兼容落地（第二十批）：残余语义校正

## 1. 背景

第十九批已落地四项主能力：真实 9978 `/proxy`、JS/Python `openStream` 真流式、JS/Python WebSocket、带属性 Cookie。第二十批不再重复铺设这四条主链，而是按 FongMi 源的实际调用习惯复核运行时边界，修正此前“能跑但语义不完全一致”的残余点。

## 2. 本批修正

### 2.1 Python `openStream` 对非 2xx 返回可读流

`urllib.request.urlopen()` 在 4xx/5xx 时抛 `HTTPError`，旧实现直接转成 `RuntimeError`，和 JS `fetch`、FongMi 原生 `openStream` 的行为不一致：源通常需要拿到 `code/headers` 后再自己决定是否继续读错误体或做鉴权重试。

现在 `PyNet.openStream` 把 `HTTPError` 当作响应对象交给 `PyStream`，返回 `code=404/403/...`，`headers` 与 body 仍可按 `read(size)` 分块读取；Cookie 吸收也照常执行。

### 2.2 Python WebSocket 握手尾包与关闭码

`PySocket` 原实现有两个真实会丢数据的点：

1. 握手响应与第一帧可能在同一次 `recv` 到达，旧代码只解析 `\r\n\r\n` 之前的头，尾部第一帧被丢弃。现在保留到 `_rbuf`，`_recv_exact` 优先消费，保证“连接即推送”的源能收到第一条消息。
2. 对端 close 帧固定回报 `code=1000`，丢失真实关闭码和 reason。现在解析 close payload 前两字节，返回真实 `code` 与 reason；EOF 回报 `1006`。

同时 `send()` 在 socket 已关闭时返回 `False`，不再出现“发送被静默丢弃但返回 True”的假成功。

### 2.3 9978 直转发补齐播放器请求头

`/proxy?url=` 旧实现只转发 query 里的 `header/headers/cookie`，忽略播放器发到 9978 的请求头。播放器请求 ts/mp4 分段时会带 `Range`，不透传会让内层退化为整文件 `200`，既浪费带宽也可能导致播放器 seek 失败。

现在直转发额外透传 `Range`、`User-Agent`、`Accept`、`Accept-Language`、`Referer`；query 中显式给出的同名 header 优先，不会被覆盖。上游 `206 / Content-Range` 原样写回。

### 2.4 resolver 响应头大小写

`local_proxy` 解析源 `proxy(params)` 的 dict 结果时，旧代码只认 `content-type` 小写键；部分源返回 `Content-Type`。现在先做小写映射再取内容类型，同时保留原始响应头。

## 3. 定向验证

自检脚本覆盖以下链路，全部通过：

- `/proxy?url=` 直转发：`200`、`X-Upstream: yes`、body 一致；
- 播放器 `Range: bytes=5-` 经 9978 转发：上游收到 Range，返回 `206`、`Content-Range: bytes 5-9/10`、body `56789`；
- resolver 返回 `{"code":200,"headers":{"Content-Type":"video/mp4"},"content":...}`：9978 输出 `video/mp4`；
- `PyNet.openStream` 请求 404：返回 `code=404` 并可读出 `not-found`，不再抛异常；
- chunked 慢速流：`read(8)` 在流结束前返回，确认未整包缓冲；
- `PySocket` 握手与首帧同包：收到 `hello`；发送 `ping` 收到 `echo:ping`；close 帧返回 `code=4000 / reason=bye`。

## 4. 全量回归（r12）

命令：

```powershell
Set-Location 'E:\Download\Project\tvbox-source'
python -u -m script.main --mode once
```

日志：`output/regression-20261203-155-r12.log`，总耗时 **922.3s**，退出码 0。

- Filter 后：`cms=71, csp=979, lives=161, parses=155`。
- ScriptProbe：输入 756、输出 756；`A=389 B=60 C=74 D=232`，可用 389；fresh 真测活 392，`A=55`。
- Parse：155 输入，保留 62；`alive=2 unverified=57 blocked=3 dead=93`。
- Live：161 输入，保留 135；可用 120、本地代理 15、失效 23、非法 3。
- Video：809 输入，测速 33，流畅 2；`ok=2 below_threshold=7 failed=24`。
- 4K：探测 30，确认 5；`ok=5 insufficient_sample=22 resolver_error=1 label_only=2`。
- 导出：`full.json 2543/75/62/135`、`tvbox.json 341/41/50/0`、`clean.json 269/57/50/0`、`partial.json 315/57/50/0`、`cms.json 0/19/50/0`、`py.json 258/0/50/0`、`js.json 11/0/50/0`、`4k.json 27/0/50/0`、`tiny.json 34/0/50/0`。
- 错误：未出现 `RuntimeUnsupported`、`RuntimeContractError`、`serialization`、`AttributeError`、`Traceback`、9978 代理 request Exception、`ConnectionResetError`、写锁失败；源自身 `KeyError=2`、`SyntaxError=3`。

r12 与 r11 的 csp 输入、缓存状态和网络状态不同（975/979；fresh 392 vs 缓存复用 380），A/B/C/D 与导出数量只作方向性参考。

## 5. 仍保留的边界

- Python `openStream` 仍只发 GET；FongMi 是否允许 `openStream` 带 method/body 未核实，暂不扩。
- Cookie jar 仍按 `name` 单条存储，同名不同 `Path` 会互相覆盖；`__Host-` / `__Secure-` 前缀和 `SameSite=None` 未做浏览器级语义。
- `_verify_play` 对无内层 `url` 的本地代理仍只看状态码与 Content-Type，`302 Location`、`text/plain` 实为 m3u8 的响应可能被判 skipped。
- `streamBody` 仍为 `RuntimeUnsupported`；`stream` 已用 `openStream` 等价。
- 9978 resolver 没有独立超时/熔断，依赖运行时自身的 call timeout。
