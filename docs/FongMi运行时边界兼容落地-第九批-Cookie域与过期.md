# FongMi 运行时边界兼容落地：第九批（Cookie Domain 与过期删除）

## 背景

之前的 Cookie 只按请求 hostname 精确匹配，且只取 `Set-Cookie` 的 `name=value`：

- `Domain=.example.com` 的登录 Cookie 不会带到 `m.example.com`，多子域站点会表现为“登录后仍匿名”；
- `Max-Age=0` / `Expires` 过期的注销 Cookie 不会删除，旧登录态会跨轮、跨进程残留，测活可能拿到“伪登录”结果；
- 持久化 `cookies.json` 只按精确 host 存，和浏览器/FongMi 的 Domain 语义不一致。

本批只做 Domain 匹配和过期删除，不实现 Path 隔离和 Secure/HttpOnly 策略。

## 本批改动

### 1. Python `PyNet`

`py_base.py`：

- `_cookie_domains(host)` 生成父域到当前域的查找链；
- `_cookie_header(url)` 按父域 → 当前域合并，同名 Cookie 由更具体的域覆盖；
- `_absorb_cookies()` 解析 `Domain` 属性，合法时把 Cookie 存到父域；`Domain` 不属于当前 host 时回退到当前 host；
- `Max-Age<=0` 或 `Expires` 已过期时删除对应 Cookie，并立即落盘；
- 持久化格式仍是 `{domain: {name: value}}`，旧 `cookies.json` 可直接读取。

### 2. JS runner

`runner.mjs`：

- 新增 `cookieDomains()`、`cookieDomainFor()`、`cookieExpired()`；
- `cookieHeader()` 从父域到当前域合并，当前域同名值优先；
- `absorbCookies()` 解析完整 `Set-Cookie` 属性，支持 `Domain`、`Max-Age`、`Expires`；
- 过期 Cookie 从 jar 删除，空 jar 一并移除；根 Cookie 变化后写回 `cookies.json`；
- session jar 仍是独立 Map，不继承根 Cookie，和 `Net.session()` 一致。

## 验证

- Python：
  - `sid=abc; Domain=.example.com; Max-Age=3600` 在 `www.example.com` 和 `m.example.com` 都能取到；
  - host-only Cookie 只出现在原 host；
  - `Max-Age=0` 后 `sid` 从 header 消失，host-only Cookie 保留。
- JS：
  - 预置 `example.com` 与 `www.example.com` 的 `cookies.json`，`getCookie('https://www.example.com')` 返回 `sid=parent; host=child`，`m.example.com` 只返回父域 Cookie，其它域为空；
  - 本地 HTTP 服务先下发 `sid=abc; Max-Age=3600`，再下发 `sid=abc; Max-Age=0`，`getCookie` 从 `sid=abc` 变为空。
- `python -m compileall -q script`、`node --check runner.mjs` 通过。

## 限制

- 没有实现 `Path` 隔离：同一域下不同路径的 Cookie 仍会一起发送，可能多带但不会漏带。
- 没有实现 `Secure`/`HttpOnly`/`SameSite` 策略；探针只按 HTTP 可达性测活，不做浏览器安全模型。
- 过期时间不持久化，重启后只保留未删除的 Cookie；长期过期判断依赖下次收到 `Set-Cookie`。
- 未跑 155 条真实源全量回归。
