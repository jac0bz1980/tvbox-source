/**
 * drpy-core-lite 兼容层（本地内置，非官方原文件）。
 *
 * drpy2 3.9.52beta3(20250801) 之后的 ESM 版驱动，第一行统一是：
 *   import { cheerio, 模板 } from "./drpy-core-lite.min.js";
 * 该文件是驱动的“兄弟依赖”，订阅里只给 api 不给它，桌面探针此前必然缺依赖 →
 * 命名导入绑定成 undefined → init 里 `模板.getMubans()` 报
 * "Cannot read properties of undefined (reading 'getMubans')"。
 *
 * 实测驱动只从 core-lite 取两个符号：cheerio（用到 .jinja2 / .jp）和
 * 模板（只调用 .getMubans()）。这两个能力内置 lib 里都有，这里按同名导出重组，
 * 语义与官方 core-lite 对齐，供 runner 的“相对依赖缺失回退”使用。
 */
import cheerio模块 from "./cheerio.min.js";
import 模板模块 from "./模板.js";

const cheerio = (() => {
  const m = cheerio模块 && (cheerio模块.default !== undefined ? cheerio模块.default : cheerio模块);
  return m || cheerio模块;
})();

const 模板 = (() => {
  const m = 模板模块 && (模板模块.default !== undefined ? 模板模块.default : 模板模块);
  if (m && typeof m.getMubans === 'function') return m;
  return m || {};
})();

export { cheerio, 模板 };
export default { cheerio, 模板 };
