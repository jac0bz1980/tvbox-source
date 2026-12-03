# FongMi 运行时边界兼容落地（第三批：真 ESM 现代源）

> 衔接：`docs/FongMi运行时边界兼容落地-第二批.md`
>
> 本批接入 FongMi quickjs 的现代源加载形态：`import {Spider} from 'catvod'` + `export default`，不再强制把所有现代源压成 `esmToCjs` + CJS。

## 1. 改动

`script/vendor/node_runner/runner.mjs` 新增真 ESM 路径：

- `ensureEsmCatvodPackage()`：在 `RUNTIME_CACHE_ROOT/esm/node_modules/catvod` 生成一份 `catvod` 包，复制 `node_runner/lib`，把 `catvod:host` 改写为本地 `./host.mjs`。
- `host.mjs` 从 `globalThis.__SD_HOST__` 取当前源的 host，保证 `catvod` 的 `net/local/dialog` 仍然走桌面桥。
- `copyEsmDeps()`：复制源文件同级的 `.js/.mjs`，支持 `./dep.js` 这类相对依赖；只复制直接文件，避免本地源位于 Temp 时递归复制整个目录。
- `tryLoadModernEsm()`：只处理包含 `import ... from 'catvod'` 且存在 `export default/class/function` 的源；在 `siteDir` 下生成独立 work 目录，写入 `entry.mjs` 和 `package.json`（`type: module`），用原生 `import()` 执行。
- 出口判定与旧路径保持一致：`__jsEvalReturn`、`__JS_SPIDER__`、`default` 类/对象、现代类 `new`。
- 失败自动回退旧 `vm` + `esmToCjs`；drpy、`__jsEvalReturn`、远程源中带相对 import 的情况不强行走 ESM。

## 2. 语义收益

- 现代源的模块语义从“ESM 语法转 CJS”变成真 ESM：`import` 绑定、顶层 `await`（若源使用）、模块缓存和 `export default class` 身份都更接近 FongMi。
- `catvod` 的 `Spider`、`net`、`local`、`dialog` 由官方同构包提供，不再依赖手写 `catvod` 垫层。
- 类源 `this.net.req()` 在 ESM 路径下仍走同一个 `createHost` 桥，已有 Cookie/session/cache 语义不丢失。

## 3. 验证

已通过：

```powershell
node --check E:\Download\Project\tvbox-source\script\vendor\node_runner\runner.mjs
```

定向测试：

- 现代 ESM 源：`import {Spider} from 'catvod'; export default class ...`，`init` 收到 `hello`，`homeContent` 返回 `esm-ok`。
- 相对依赖：`import {X} from './dep.js'`，`dep.js` 复制到 work 目录后返回 `rel-ok`。
- ESM + 网络：`await this.net.req('http://127.0.0.1:.../')` 返回 `hello`，说明 `catvod` 的 host 桥在原生 ESM 路径可用。
- 旧源回退：`__jsEvalReturn` 源仍返回原结果，未受 ESM 路径影响。

## 4. 限制与风险

- 只覆盖现代 `catvod` 源；drpy/旧 `__jsEvalReturn` 仍走 `vm`，因为它们在 `vm` 里有 `pdfh/pdfa/req` 同步桥和 drpy 引擎上下文。
- 远程源如果带相对 import，未做远程依赖复制，回退旧路径。
- `catvod` 包按 `catvod.js/net.js/dialog.js` 的 size+mtime 戳缓存；未变更时复用，升级 lib 后自动重建。
- 官方 `spider.js` 的 `attach`/dialog scope 细节仍未完整复刻；当前现代源主要依赖 `catvod` 基类，不依赖 `spider.js` 的全局 `__JS_SPIDER__` 包装。
- 155 条真实源全量回归仍未跑，真 ESM 路径需要重点观察 `import` 依赖缺失和现代类 `this` 绑定差异。
