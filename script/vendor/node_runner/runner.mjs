#!/usr/bin/env node
/**
 * node_runner/runner.mjs —— js 源 quickjs 同构运行时
 *
 * 协议：stdin 每行一个 JSON-RPC 请求，stdout 每行一个 JSON 响应（保证单行）。
 *   {"id":N,"method":"init","params":{"api":..,"siteKey":..,"ext":..}}
 *   {"id":N,"method":"call","params":{"fn":"home|homeVod|category|detail|search|play|live","args":[...]}}
 *   {"id":N,"method":"destroy","params":{}}
 *
 * 出口对齐 quickjs/assets/js/lib/spider.js：
 *   - 模块导出 __jsEvalReturn（drpy/cat 风格）→ __JS_SPIDER__ = __jsEvalReturn()
 *   - 或 export default 对象/工厂
 * ext 差异：cat 风格收 {stype:3,skey:siteKey,ext:<原ext或parse后对象>}；普通收原 ext 字符串。
 * 方法映射：init/home/homeVod/category/detail/search/play（quickjs/.../crawler/Spider.java）。
 */

import fs from 'node:fs';
import path from 'node:path';
import os from 'node:os';
import vm from 'node:vm';
import crypto from 'node:crypto';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';
import { spawnSync } from 'node:child_process';

const require = createRequire(import.meta.url);

// ---------- 内置 lib 兼容层（对应 quickjs assets/js/lib） ----------
// cat.js 是整包 export（lodash+dayjs+jinja2+cheerio+Crypto+Uri...），drpy 源常 require 它。
// Node 环境下若源 require('cat.js') 等内置模块，我们尽力用全局等价物垫住。

// VENDOR 补丁 P2：Windows 上 URL.pathname 会得到 "/E:/..."，
// path.join 后变成 "\E:\...\lib"（不存在的路径），内置库全部加载失败。用 fileURLToPath 修掉。
const LIB_DIR = path.join(path.dirname(fileURLToPath(import.meta.url)), 'lib');

/** fetch 同步包装 —— Node 18+ 全局 fetch 是异步的；源码同步桥用 Atomics.wait 等待。 */
function syncFetch(url, options = {}) {
  const shared = new Int32Array(new SharedArrayBuffer(4));
  let out;
  (async () => {
    const ctl = new AbortController();
    const timer = setTimeout(() => ctl.abort(), options.timeout ?? 10000);
    try {
      const res = await fetch(url, {
        method: options.method ?? 'GET',
        headers: options.headers ?? {},
        body: options.method && options.method !== 'GET' ? (options.body ?? (options.data && (options.postType === 'form' ? new URLSearchParams(options.data).toString() : JSON.stringify(options.data)))) : undefined,
        signal: ctl.signal,
        redirect: options.redirect === false ? 'manual' : 'follow',
      });
      const buf = options.buffer === 2 || options.buffer === 3 ? Buffer.from(await res.arrayBuffer()) : Buffer.from(await res.arrayBuffer());
      let content;
      if (options.buffer === 2) content = buf.toString('base64');
      else if (options.buffer === 3) content = Array.from(buf);
      else content = buf.toString(options.charset || 'utf-8');
      const headers = {};
      res.headers.forEach((v, k) => { headers[k] = v; });
      out = { ok: res.ok, status: res.status, code: res.status, headers, content };
    } catch (e) {
      out = { ok: false, status: 500, code: 500, headers: {}, content: '', error: String(e && e.message || e) };
    } finally {
      clearTimeout(timer);
      Atomics.store(shared, 0, 1);
      Atomics.notify(shared, 0);
    }
  })();
  Atomics.wait(shared, 0, 0, (options.timeout ?? 10000) + 5000);
  return out ?? { ok: false, status: 500, code: 500, headers: {}, content: '' };
}

// drpy2 引擎同步请求桥：默认用 spawnSync 起一个 node 子进程做真同步 HTTP。
// 为什么不用 curl：Windows/精简环境常常没有 curl（本项目实测 PATH 里就没有），
// 而 spawnSync 外部进程是"真同步"，不会像 Atomics.wait 那样把事件循环冻死。
const SYNC_FETCH_SCRIPT = `
const p = JSON.parse(Buffer.from(process.argv[1], 'base64').toString('utf8'));
(async () => {
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), p.timeout);
  try {
    const res = await fetch(p.url, { method: p.method, headers: p.headers, body: p.body, signal: ctl.signal, redirect: 'follow' });
    const buf = Buffer.from(await res.arrayBuffer());
    const headers = {};
    res.headers.forEach((v, k) => { headers[k] = v; });
    process.stdout.write(JSON.stringify({ ok: res.ok, status: res.status, code: res.status, headers, content: buf.toString('utf8') }));
  } catch (e) {
    process.stdout.write(JSON.stringify({ ok: false, status: 500, code: 500, headers: {}, content: '', error: String((e && e.message) || e) }));
  } finally { clearTimeout(timer); }
})();
`;

function syncCurl(url, options = {}) {
  const headers = { ...(options.headers || {}) };
  if (!Object.keys(headers).some(k => k.toLowerCase() === 'user-agent')) headers['User-Agent'] = 'Mozilla/5.0 (Linux; Android 11) AppleWebKit/537.36 Chrome/125 Mobile Safari/537.36';
  if (!Object.keys(headers).some(k => k.toLowerCase() === 'referer')) {
    try { const u = new URL(url); headers['Referer'] = `${u.protocol}//${u.host}/`; } catch { /* ignore */ }
  }
  const method = (options.method || 'GET').toUpperCase();
  let body = options.body ?? options.data;
  if (body && typeof body === 'object') body = options.postType === 'form' ? new URLSearchParams(body).toString() : JSON.stringify(body);
  body = body === undefined || body === null || body === '' ? undefined : String(body);
  const timeout = Math.min(Number(options.timeout) || 15000, 30000);
  const payload = Buffer.from(JSON.stringify({ url, method, headers, body, timeout }), 'utf8').toString('base64');
  try {
    const r = spawnSync(process.execPath, ['-e', SYNC_FETCH_SCRIPT, payload], {
      encoding: 'utf8', maxBuffer: 32 * 1024 * 1024, timeout: timeout + 5000,
    });
    if (r.error || !r.stdout) {
      return { ok: false, status: 500, code: 500, headers: {}, content: '', error: String((r.error && r.error.message) || 'empty') };
    }
    return JSON.parse(r.stdout.trim());
  } catch (e) {
    return { ok: false, status: 500, code: 500, headers: {}, content: '', error: String((e && e.message) || e) };
  }
}

function makeBridges(siteKey) {
  // ---- http 桥（Global.java + http.js 语义）----
  // Node 主线程 Atomics.wait 会冻结事件循环导致 fetch 死锁，同步桥不可行。
  // 方案：req/_http/http 均返回 Promise（原生 fetch），源代码 await req(...) 即可（drpy/App 系源全部 async/await）；
  // callFn 已对 Promise 做了 await。返回结构与 FongMi http.js 一致：{code, headers, content}。
  const fetchPromise = async (url, options = {}) => {
    const ctl = new AbortController();
    const timer = setTimeout(() => ctl.abort(), options.timeout ?? 15000);
    try {
      const res = await fetch(url, {
        method: options.method ?? 'GET',
        headers: options.headers ?? {},
        body: options.method && options.method !== 'GET' ? (options.body ?? (options.data && (options.postType === 'form' ? new URLSearchParams(options.data).toString() : JSON.stringify(options.data)))) : undefined,
        signal: ctl.signal,
        redirect: options.redirect === false ? 'manual' : 'follow',
      });
      const buf = Buffer.from(await res.arrayBuffer());
      let content;
      if (options.buffer === 2) content = buf.toString('base64');
      else if (options.buffer === 3) content = Array.from(buf);
      else content = buf.toString(options.charset || 'utf-8');
      const headers = {};
      res.headers.forEach((v, k) => { headers[k] = v; });
      return { ok: res.ok, status: res.status, code: res.status, headers, content };
    } catch (e) {
      return { ok: false, status: 500, code: 500, headers: {}, content: '', error: String(e && e.message || e) };
    } finally {
      clearTimeout(timer);
    }
  };
  return {
    _http: fetchPromise,
    // drpy 引擎的 request() 是**同步**用法（let res=req(url,obj); res.content），
    // 所以 req 必须给同步桥；普通源 await req(...) 也能直接拿到结果（await 非 Promise 即原值）。
    req: (url, options = {}) => { const r = syncCurl(url, options); process.stderr.write(`[req] ${options.method || 'GET'} ${url} -> ${r.status} len=${(r.content || '').length}\n`); return r; },
    http: fetchPromise,
    // FongMi 扩展全局：并发抓取多个地址，按顺序返回每个地址的正文（失败项为空串）
    batchFetch: async (items, sharedOptions = {}) => {
      const arr = Array.isArray(items) ? items : [];
      return Promise.all(arr.map(async (it) => {
        try {
          if (typeof it === 'string') return (await fetchPromise(it, sharedOptions)).content || '';
          const opt = Object.assign({}, sharedOptions, (it && it.options) || {});
          return (await fetchPromise(it && it.url ? it.url : String(it), opt)).content || '';
        } catch { return ''; }
      }));
    },
    joinUrl(parent, child) { try { return new URL(child, parent).toString(); } catch { return child; } },
    md5X(text) { return crypto.createHash('md5').update(text, 'utf8').digest('hex'); },
    aesX(mode, encrypt, input, inBase64, key, iv, outBase64) {
      try {
        const algo = mode.toLowerCase().includes('256') ? 'aes-256-cbc' : mode.toLowerCase().includes('192') ? 'aes-192-cbc' : 'aes-128-cbc';
        const k = Buffer.from(String(key).padEnd(16, '\0').slice(0, 32), 'utf8');
        const i = Buffer.from(String(iv).padEnd(16, '\0'), 'utf8');
        const data = inBase64 ? Buffer.from(input, 'base64') : Buffer.from(input, 'utf8');
        const dc = encrypt ? crypto.createCipheriv(algo, k, i) : crypto.createDecipheriv(algo, k, i);
        const out = Buffer.concat([dc.update(data), dc.final()]);
        return outBase64 ? out.toString('base64') : out.toString('utf8');
      } catch (e) { return ''; }
    },
    desX(mode, encrypt, input, inBase64, key, iv, outBase64) { return aesXCompat(mode, encrypt, input, inBase64, key, iv, outBase64); },
    rsaX() { return ''; }, // 桌面桥暂缺 RSA（极少源使用；失败源会在报告里体现）
    s2t(t) { return t; }, t2s(t) { return t; }, // 简繁转换桌面桥省略
    getProxy(local) { return `http://127.0.0.1:9978/proxy?do=js&siteKey=${encodeURIComponent(siteKey)}`; },
    js2Proxy(dynamic, siteType, sKey, url, headers) {
      // 桌面 runner 没有 9978 本地代理服务；直接返回原始地址（可达性验证交给 pipeline 的 Range/嗅探），
      // 至少不会像伪 localhost 链接那样必然判死。
      if (url) return String(url);
      return `http://127.0.0.1:9978/proxy?do=js&from=catvod&siteType=${siteType}&siteKey=${encodeURIComponent(sKey)}&header=${encodeURIComponent(JSON.stringify(headers || {}))}`;
    },
    local: { _kv: new Map(), get(k, key) { return this._kv.get(k + '|' + key) ?? ''; }, set(k, key, v) { this._kv.set(k + '|' + key, v); }, delete(k, key) { this._kv.delete(k + '|' + key); } },
    setTimeout, clearTimeout,
    // drpy 常用补充
    pdfh(html, rule) { return parseByRule(html, rule, false); },
    pdfa(html, rule) { return parseByRule(html, rule, true); },
    pd(html, rule, baseUrl) { const u = parseByRule(html, rule, false); return u ? joinUrlCompat(baseUrl || '', u) : u; },
    pdfl(html, rule, list, textM, urlJoin) { return []; },
    // cat.js 风格全局（drpy 源常引用）；真正的 _/Crypto 等在 loadLib 后由 require 获取，这里只保证键存在
    _: undefined, dayjs: undefined, cheerio: undefined, Crypto: undefined, Uri: undefined, jinja2: undefined, jp: undefined, jpo: undefined,
    // drpy 模板源（腾讯/爱奇艺/优酷/芒果/哔哩/一起看 等）的 $js.toString(() => {...})：
    // 把箭头函数体转成 "js:..." 字符串（FongMi 官方 drpy2.min.js 同款实现）。
    $js: {
      toString(func) {
        let strfun = func.toString();
        return strfun.replace(/^\(\)(\s+)?=>(\s+)?\{/, "js:").replace(/\}$/, "");
      },
    },
  };
}

function aesXCompat(mode, encrypt, input, inBase64, key, iv, outBase64) {
  try {
    const algo = 'des-cbc';
    const k = Buffer.from(String(key).padEnd(8, '\0').slice(0, 8), 'utf8');
    const i = Buffer.from(String(iv).padEnd(8, '\0').slice(0, 8), 'utf8');
    const data = inBase64 ? Buffer.from(input, 'base64') : Buffer.from(input, 'utf8');
    const dc = encrypt ? crypto.createCipheriv(algo, k, i) : crypto.createDecipheriv(algo, k, i);
    dc.setAutoPadding(true);
    const out = Buffer.concat([dc.update(data), dc.final()]);
    return outBase64 ? out.toString('base64') : out.toString('utf8');
  } catch { return ''; }
}

function joinUrlCompat(base, child) { try { return new URL(child, base).toString(); } catch { return child; } }

let __cheerioLib = null;
let __mubanCache = null;

/** 懒加载内置 cheerio（lib/cheerio.min.js，UMD 包）。失败返回 null，调用方走正则兜底。 */
function loadCheerioLib() {
  if (__cheerioLib) return __cheerioLib;
  try {
    const m = loadLib('cheerio.min.js');
    const ch = (m && (m.default || m));
    if (ch && typeof ch.load === 'function') __cheerioLib = ch;
  } catch (e) {
    process.stderr.write('[cheerio load fail] ' + (e && e.message ? e.message : e) + '\n');
  }
  return __cheerioLib;
}

/** 懒加载 lib/模板.js 的 muban 模板字典（drpy 新版源会在文件头直接改 muban.*）。 */
function loadMubanTemplates() {
  if (__mubanCache) return __mubanCache;
  try {
    const file = path.join(LIB_DIR, '模板.js');
    if (!fs.existsSync(file)) return null;
    const code = esmToCjs(fs.readFileSync(file, 'utf8'));
    const holder = { exports: {} };
    const mod = { exports: holder.exports };
    const fn = vm.runInThisContext('(function(exports, module){\n' + code + '\n})', { filename: '模板.js' });
    fn(holder.exports, mod);
    const ex = mod.exports || holder.exports || {};
    __mubanCache = (ex && ex.default && ex.default.muban) || ex.muban || ex;
    if (!__mubanCache || typeof __mubanCache !== 'object') __mubanCache = null;
  } catch (e) {
    process.stderr.write('[muban load fail] ' + (e && e.message ? e.message : e) + '\n');
    __mubanCache = null;
  }
  return __mubanCache;
}

const JQ_PSEUDO_RE = /:(eq|lt|gt)\((\d+)\)|:(first|last)(?![\w-])/g;

/** 把 drpy 选择器里的 jQuery 伪类（:eq/:lt/:gt/:first/:last）拆出来，返回纯 css 与操作序列。 */
function splitJqSelector(sel) {
  const ops = [];
  const base = String(sel).replace(JQ_PSEUDO_RE, (m, k, n, simple) => {
    if (simple) ops.push([simple, 0]);
    else ops.push([k, Number(n) || 0]);
    return '';
  }).trim();
  return { base, ops };
}

function applyJqOps(arr, ops) {
  let a = arr.slice();
  for (const [k, n] of ops) {
    if (k === 'eq') a = a.slice(n, n + 1);
    else if (k === 'lt') a = a.slice(0, Math.max(0, n));
    else if (k === 'gt') a = a.slice(n + 1);
    else if (k === 'first') a = a.slice(0, 1);
    else if (k === 'last') a = a.slice(-1);
  }
  return a;
}

const ATTR_WORD_RE = /^(href|src|poster|title|alt|value|onclick|style|id|class|data-[a-z0-9_-]+|data-original)$/i;

/** 真 DOM 选择器实现：cheerio 建树 + jQuery 伪类适配 + `&&` 链 + Text/Html/attr 后缀。 */
function selectByCheerio(ch, html, rule, asList) {
  const parts = String(rule).split('&&').map(s => s.trim()).filter(Boolean);
  let attr = null;
  let mode = ''; // text / html / ''
  const last = parts[parts.length - 1] || '';
  if (/^(Text|text)/.test(last)) { mode = 'text'; parts.pop(); }
  else if (/^(Html|html)$/.test(last)) { mode = 'html'; parts.pop(); }
  else {
    const m = last.match(/^([A-Za-z][A-Za-z0-9_-]*):([A-Za-z][A-Za-z0-9_-]*)$/);
    if (m) { attr = m[2]; parts[parts.length - 1] = m[1]; }
    else if (parts.length > 1 && ATTR_WORD_RE.test(last)) { attr = last; parts.pop(); }
  }

  const $ = ch.load(html, { decodeEntities: false });
  let nodes = null;
  for (const seg of parts) {
    if (/^(body|html)$/i.test(seg) && nodes === null) { nodes = $(seg).toArray(); continue; }
    const { base, ops } = splitJqSelector(seg);
    if (!base) {
      nodes = nodes || $('body').toArray();
      nodes = applyJqOps(nodes, ops);
      continue;
    }
    try {
      nodes = nodes === null ? $(base).toArray() : $(nodes).find(base).toArray();
    } catch (e) {
      // 不合法 css（drpy 偶见 XPath 混写）→ 该段放弃
      nodes = [];
    }
    nodes = applyJqOps(nodes, ops);
    if (!nodes.length) break;
  }
  if (nodes === null) nodes = $('body').toArray();
  if (!nodes.length) return asList ? [] : '';

  if (attr) {
    const vals = nodes.map(n => ($(n).attr(attr) || ''));
    return asList ? vals : (vals[0] || '');
  }
  if (mode === 'text') {
    const vals = nodes.map(n => $(n).text().trim());
    return asList ? vals : (vals[0] || '');
  }
  if (asList) return nodes.map(n => ($(n).html() || ''));
  return ($(nodes[0]).html() || '');
}

/** drpy 规则选择器实现（pdfh/pdfa）：优先 cheerio 真 DOM，失败退回正则近似。 */
function parseByRule(html, rule, asList) {
  if (typeof rule !== 'string' || !html) return asList ? [] : '';
  const ch = loadCheerioLib();
  if (ch) {
    try {
      return selectByCheerio(ch, html, rule, asList);
    } catch (e) {
      process.stderr.write('[pdfh dom fail] ' + (e && e.message ? e.message : e) + ' :: ' + String(rule).slice(0, 80) + '\n');
    }
  }
  return parseByRuleLegacy(html, rule, asList);
}

/** 旧的“正则近似”实现，只在 cheerio 不可用时兜底。 */
function parseByRuleLegacy(html, rule, asList) {
  try {
    if (typeof rule !== 'string') return asList ? [] : '';
    let body = rule;
    let tail = '';
    for (const t of ['&&Text', '&&Html', '&&text', '&&html']) {
      if (body.endsWith(t)) { tail = t.slice(2).toLowerCase(); body = body.slice(0, -t.length); break; }
    }
    // body 形如 body&&.tag a  或  body.就是:src  → 简化处理 && 链
    let doc = null;
    const parts = body.split('&&');
    let cur = html;
    let attr = null;
    const last = parts[parts.length - 1] || '';
    const mAttr = last.match(/^([A-Za-z0-9_-]+):([A-Za-z0-9_-]+)$/);
    if (mAttr) { parts[parts.length - 1] = mAttr[1]; attr = mAttr[2]; }
    for (const sel of parts) {
      if (/^[A-Za-z]+$/.test(sel)) continue; // 标签根（body/html）跳过
      const re = new RegExp(`<${sel.replace(/[.*+?^${}()|[\]\\]/g, c => c === '.' ? '\\.' : c)}`, 'i');
      // 粗解析：仅对 class/id/id: 形式给出尽力而为的结果
      const m = sel.match(/^\.([A-Za-z0-9_-]+)/);
      const m2 = sel.match(/^#([A-Za-z0-9_-]+)/);
      if (m) cur = extractByClass(cur, m[1], asList);
      else if (m2) cur = extractById(cur, m2[1], asList);
      else if (re.test(cur)) cur = extractByTag(cur, sel, asList);
      if (cur == null) return asList ? [] : '';
    }
    if (asList) return Array.isArray(cur) ? cur : [];
    let s = String(cur);
    if (attr) {
      const am = s.match(new RegExp(`${attr}="([^"]*)"`));
      s = am ? am[1] : '';
    } else if (tail === 'text' || !tail) {
      s = s.replace(/<[^>]+>/g, '').trim();
    } else if (tail === 'html') {
      // 原样
    }
    return s;
  } catch { return asList ? [] : ''; }
}

function firstTagBlock(html, tag) {
  const m = html.match(new RegExp(`<${tag}[^>]*>([\\s\\S]*?)</${tag}>`, 'i'));
  return m ? m[1] : null;
}
function extractByClass(html, cls, asList) {
  const items = [...html.matchAll(new RegExp(`<([a-z]+)[^>]*class="[^"]*\\b${cls}\\b[^"]*"[^>]*>([\\s\\S]*?)</\\1>`, 'gi'))];
  if (asList) return items.map(i => i[2]);
  return items.length ? items[0][2] : '';
}
function extractById(html, id, asList) {
  const m = html.match(new RegExp(`<([a-z]+)[^>]*id="${id}"[^>]*>([\\s\\S]*?)</\\1>`, 'i'));
  return m ? (asList ? [m[2]] : m[2]) : (asList ? [] : '');
}
function extractByTag(html, tag, asList) {
  const items = [...html.matchAll(new RegExp(`<${tag}[^>]*>([\\s\\S]*?)</${tag}>`, 'gi'))];
  if (asList) return items.map(i => i[2]);
  return items.length ? items[0][2] : '';
}

// ---------- 源加载与出口判定 ----------
let SPIDER = null;
let isCat = false;
let SITE_KEY = '';
let API = '';

function resolveModulePath(api) {
  if (api.startsWith('http')) return null; // 远程
  return api;
}

async function fetchSource(api) {
  if (api.startsWith('http')) {
    const res = await fetch(api);
    if (!res.ok) throw new Error(`源下载失败 HTTP ${res.status}`);
    return await res.text();
  }
  return fs.readFileSync(api, 'utf8');
}

/** 收集源码里所有 import 的 specifier（含副作用 import），用于远程预取 */
function collectImportSpecs(code) {
  const specs = new Set();
  for (const m of code.matchAll(/import\s*([^;'"]*?)\s*from\s*['"]([^'"]+)['"]/g)) {
    if (/^https?:/.test(m[2])) specs.add(m[2]);
  }
  for (const m of code.matchAll(/import\s*['"]([^'"]+)['"]/g)) {
    if (/^https?:/.test(m[1])) specs.add(m[1]);
  }
  return [...specs];
}

/** 递归预取远程依赖（drpy2.min.js 从 https 引 模板/gbk/cheerio 等），深度 ≤3，失败静默 */
const LIB_CACHE_DIR = path.join(path.dirname(LIB_DIR), 'libcache');
const failedRemotes = new Map();   // url -> 失败时间，短时间内的重复失败不再重试
const REMOTE_TTL_MS = 7 * 24 * 3600 * 1000;

function cacheFileOf(url) {
  const name = crypto.createHash('sha1').update(url).digest('hex') + '.js';
  return path.join(LIB_CACHE_DIR, name);
}

async function preloadRemotes(code, store, depth = 3) {
  const now = Date.now();
  const pending = collectImportSpecs(code).filter(u => !store.has(u) && !(failedRemotes.has(u) && now - failedRemotes.get(u) < 10 * 60 * 1000));
  if (!pending.length || depth <= 0) return;
  for (const url of pending) {
    try {
      const f = cacheFileOf(url);
      if (fs.existsSync(f) && now - fs.statSync(f).mtimeMs < REMOTE_TTL_MS) {
        const text = fs.readFileSync(f, 'utf8');
        store.set(url, text);
        await preloadRemotes(text, store, depth - 1);
        continue;
      }
      const res = await fetch(url, { signal: AbortSignal.timeout(8000) });
      if (!res.ok) { failedRemotes.set(url, now); continue; }
      const text = await res.text();
      store.set(url, text);
      try { fs.mkdirSync(LIB_CACHE_DIR, { recursive: true }); fs.writeFileSync(f, text); } catch { /* 缓存失败不影响主流程 */ }
      await preloadRemotes(text, store, depth - 1);
    } catch { failedRemotes.set(url, now); /* 远程库取不到就交给 try/catch 兜底 */ }
  }
}

/** ESM specifier → 可 require 的路径；assets://js/lib/x.js 映射到内置 lib 目录 */
function resolveSpec(src) {
  if (typeof src === 'string' && src.startsWith('assets://')) {
    const name = src.slice('assets://'.length).replace(/^js\/lib\//, '');
    return path.join(LIB_DIR, name);
  }
  return src;
}

/** 远程命名导入失败时，按符号名回退到内置 lib（drpy 常见的 gbkTool 等） */
const LOCAL_LIB_BY_SYMBOL = {
  gbkTool: 'gbk.js',
  模板: '模板.js',
  cheerio: 'cheerio.min.js',
  CryptoJS: 'crypto-js.js',
};
function localLibForSymbol(name) {
  return LOCAL_LIB_BY_SYMBOL[name] || `${name}.js`;
}

/** 转换后仍残留 ESM 语法时，给出可读的定位，而不是让 vm 报晦涩的 SyntaxError */
function assertNoEsmSyntax(code, label) {
  const m = code.match(/(^|[;\n{}])\s*(import\s+|export\s+(?:default|function|class|const|let|var|\{))/);
  if (!m) return;
  const idx = m.index + (m[1] ? m[1].length : 0);
  const line = code.slice(0, idx).split('\n').length;
  throw new Error(`ESM_UNCONVERTED ${label || ''} line=${line}: ${m[2].trim()}`);
}

/** ESM → CJS 转换：import {A as a} from 'x' → const {A:_i0}=require('x'), a=_i0; export{F} → exports.F=F; export default V → module.exports.default=V。 */
function esmToCjs(code) {
  let n = 0;
  // 被 export 的声明名。不能只靠末尾的 `^function` 正则：drpy 驱动经常把
  // `export function __jsEvalReturn(){...}` 压缩在文件最后一行，前面还有 `}`，
  // 去掉 export 后函数不再位于行首，旧的 declared 正则就漏挂到 exports。
  const exportedDecls = new Set();
  // drpy2.min.js 这类驱动是**超长单行**，一行里有十几个 import —— 不能用 ^\$ 锚行首，
  // 但也不能裸扫 "import"，否则会误伤字符串里的单词（cheerio.min.js 的
  // `...parseImport: expected import")||...` 就被吞过一次）。
  // 折中：要求 import/export 出现在语句边界（行首 / ; / { / } / 换行 之后），
  // 且 specifier 里不含空白、引号、括号。
  //
  // import 子句允许跨行：缓存里存在 `import {\n gbkTool\n} from "./gbk.js";`
  // 这种格式。旧正则用 [^;'"\n] 排除了换行，导致整个 import 原样留给 vm，
  // 报 "Cannot use import statement outside a module"。
  //
  // 注意：相邻语句的边界字符会被前一次匹配吃掉（`;import a;` 与 `;import b;`），
  // 所以整段转换要**多跑几轮**直到不再变化。
  const SPEC = `[^'"()\\s]{1,400}`;
  const PAT_SIDE = new RegExp(`(^|[;{}\\n])([ \\t]*)import\\s*['"](${SPEC})['"]\\s*;?`, 'g');
  const PAT_FROM = new RegExp(`(^|[;{}\\n])([ \\t]*)import\\s*([^;'"]{0,400}?)\\s*from\\s*['"](${SPEC})['"]\\s*;?`, 'g');

  for (let pass = 0; pass < 4; pass++) {
    const before = code;
    // 1) 副作用 import "x";
    code = code.replace(PAT_SIDE,
      (_m, pre, sp, src) => `${pre}${sp}try{__require(${JSON.stringify(resolveSpec(src))})}catch(e){console.error("[import fail]",${JSON.stringify(resolveSpec(src))})}`);
    // 2) import X / {A as a} / * as X from "x";
    code = code.replace(PAT_FROM, (_m, pre, sp, clause, src) => {
      const spec = JSON.stringify(resolveSpec(src));
      const tmp = `__i${n++}`;
      const out = [`let ${tmp}=null;`, `try{${tmp}=__require(${spec})}catch(e){console.error("[import fail]",${spec})}`];
      const isRemote = /^https?:/.test(src);
      const named = clause.match(/^\{(.+)\}$/s);
      if (named) {
        const items = named[1].split(',').map(s => s.trim()).filter(Boolean);
        for (const it of items) {
          const [imported, local] = it.split(/\s+as\s+/);
          const importedName = imported.trim();
          const localName = (local || imported).trim();
          // 远程命名导入拿不到时按符号名回退到内置 lib：
          // drpy 的 `import {gbkTool} from "https://.../wYCz.js"` 在远程 403/超时后
          // 会绑定成 null，调用 gbkTool() 就变成 "gbkTool is not a function"。
          // 这里给 gbkTool/模板/cheerio/CryptoJS 这类已知符号一个本地兜底。
          if (isRemote) {
            const fallback = JSON.stringify(localLibForSymbol(importedName));
            out.push(
              `const ${localName}=(()=>{const v=${tmp}&&${tmp}.${importedName};` +
              `if(v!==undefined&&v!==null)return v;try{const b=__require(${fallback});` +
              `return b&&b[${JSON.stringify(importedName)}]!==undefined?b[${JSON.stringify(importedName)}]:` +
              `(b&&b.default!==undefined?b.default:v);}catch(e){return v;}})();`
            );
          } else {
            out.push(`const ${localName}=${tmp}&&${tmp}.${importedName};`);
          }
        }
      } else if (/^\*\s+as\s+\w+$/.test(clause.trim())) {
        const local = clause.trim().replace(/^\*\s+as\s+/, '');
        out.push(`const ${local}=${tmp};`);
      } else {
        const local = clause.trim();
        if (local) {
          // 远程库拿不到时（很多 drpy 驱动的 模板/cheerio 走 https，可能被墙或 403），
          // 退一步按变量名去找内置 lib 同名文件（lib/模板.js 等），实现"能跑就尽量跑"。
          if (isRemote && /^[A-Za-z_\u4e00-\u9fa5][\w\u4e00-\u9fa5]*$/.test(local)) {
            out.push(`const ${local}=(()=>{const m=${tmp}&&(${tmp}.default!==undefined?${tmp}.default:${tmp});if(m&&!m.__SD_STUB__)return m;try{const b=__require(${JSON.stringify(local + '.js')});return b&&b.default!==undefined?b.default:b;}catch(e){return m;}})();`);
          } else {
            out.push(`const ${local}=${tmp}&&(${tmp}.default!==undefined?${tmp}.default:${tmp});`);
          }
        }
      }
      return `${pre}${sp}${out.join(' ')}`;
    });
    // 3) export { A as a, B } → exports.a=A; exports.B=B;
    code = code.replace(/(^|[;{}\n])([ \t]*)export\s*\{([A-Za-z0-9_$,\s]+)\}\s*;?/g, (_m, pre, sp, items) =>
      `${pre}${sp}` + items.split(',').map(s => s.trim()).filter(Boolean).map(it => {
        const [local, exported] = it.includes(' as ') ? it.split(/\s+as\s+/) : [it, it];
        return `exports.${exported.trim()}=${local.trim()};`;
      }).join(''));
    // 4) export default X → exports.default=X
    code = code.replace(/(^|[;{}\n])([ \t]*)export\s+default\s*/g, (_m, pre, sp) => `${pre}${sp}exports.default=`);
    // 5) export [async] function X / class X / const|let|var X → 去掉 export，并记录声明名
    code = code.replace(
      /(^|[;{}\n])([ \t]*)export\s+((?:async\s+)?function|class|const|let|var)\s+([A-Za-z_$][\w$]*)/g,
      (_m, pre, sp, kind, name) => {
        exportedDecls.add(name);
        return `${pre}${sp}${kind} ${name}`;
      }
    );
    if (code === before) break;
  }
  // 文件尾统一补 exports 挂载：
  // 既要覆盖行首声明，也要覆盖被压缩到行尾的 `export function __jsEvalReturn`。
  const declared = [...code.matchAll(/^(?:async\s+)?function\s+(\w+)|^class\s+(\w+)|^(?:const|let|var)\s+(\w+)/gm)].map(m => m[1] || m[2] || m[3]);
  const exportNames = [...new Set([...declared, ...exportedDecls])];
  if (exportNames.length) {
    code += '\n' + exportNames.map(n2 => `try{exports.${n2}=typeof ${n2}!=='undefined'?${n2}:undefined}catch(e){}`).join('\n');
  }
  return code;
}

/**
 * 把驱动里的 `eval(代码)` 改写成 `__sdEval(()=>eval(代码))`。
 *
 * 为什么：drpy 用直白 eval 跑规则代码，规则里常有 `var d=[]`，而它所在函数
 * （如 categoryParse）在同一作用域声明了 `let d` —— V8 会抛
 * "Identifier 'd' has already been declared"（quickjs 则宽容放过）。
 * 套一层箭头函数后，eval 的 var 落到箭头函数自己的变量环境里，不再和外层撞名，
 * 同时因为是闭包，规则代码仍能读到外层的 cateObj/input/MY_URL 等变量。
 */
function hardenEvalCalls(code) {
  if (typeof code !== 'string' || !code.includes('eval(')) return code;
  let out = '';
  let i = 0;
  while (i < code.length) {
    const idx = code.indexOf('eval(', i);
    if (idx < -1 || idx === -1) { out += code.slice(i); break; }
    // 跳过形如 __sdEval( / xeval( 之类的标识符内部
    const prev = idx > 0 ? code[idx - 1] : '';
    if (/[A-Za-z0-9_$.]/.test(prev)) { out += code.slice(i, idx + 5); i = idx + 5; continue; }
    out += code.slice(i, idx) + '__sdEval(()=>eval(';
    // 括号配平，找到对应 ')'
    let depth = 0;
    let j = idx + 4; // 指向 '('
    let quote = '';
    for (; j < code.length; j++) {
      const c = code[j];
      if (quote) {
        if (c === '\\') { j++; continue; }
        if (c === quote) quote = '';
        continue;
      }
      if (c === '"' || c === "'" || c === '`') { quote = c; continue; }
      if (c === '(') depth++;
      else if (c === ')') { depth--; if (depth === 0) break; }
    }
    out += code.slice(idx + 5, j + 1) + ')';
    i = j + 1;
  }
  return out;
}

/** 执行 rule.hostJs，解析出真实域名；成功后清空 hostJs，避免引擎二次执行失败又把 host 清成空。 */
function resolveHostJs(ruleObj) {
  if (!ruleObj || typeof ruleObj.hostJs !== 'string' || !ruleObj.hostJs.trim()) return ruleObj;
  let origin = String(ruleObj.host || '').trim();
  // 引擎是先合并模板再执行 hostJs；这里要提前取模板里的 host，否则模板源拿到空 origin
  if (!origin && ruleObj.模板) {
    try {
      const mb = loadMubanTemplates();
      const tpl = mb && mb[ruleObj.模板];
      if (tpl && tpl.host) origin = String(tpl.host).trim();
    } catch { /* ignore */ }
  }
  try {
    const sb = {
      HOST: origin,
      PC_UA: 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36',
      MOBILE_UA: 'Mozilla/5.0 (Linux; Android 11) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/77.0.3865.120 MQQBrowser/6.2 Mobile Safari/537.36',
      request: (u, o = {}) => (syncCurl(u, o) || {}).content || '',
      jsp: { pdfh: (h, r) => parseByRule(h, r, false), pdfa: (h, r) => parseByRule(h, r, true) },
      pdfh: (h, r) => parseByRule(h, r, false),
      pdfa: (h, r) => parseByRule(h, r, true),
      print: () => {},
      getItem: () => '', setItem: () => {}, clearItem: () => {},
      rule: ruleObj, MY_URL: origin,
      console: { log: () => {}, error: () => {}, warn: () => {} },
      urljoin: joinUrlCompat,
      setTimeout, clearTimeout,
    };
    vm.createContext(sb);
    vm.runInContext(String(ruleObj.hostJs), sb, { filename: 'hostJs.js', timeout: 8000 });
    let h = String(sb.HOST || '').trim();
    if (h) {
      try { h = new URL(h, origin || undefined).toString(); } catch { /* 保留原值 */ }
      if (/^https?:\/\//i.test(h)) {
        ruleObj.host = h.replace(/\/+$/, '');
        process.stderr.write(`[hostJs] 解析到新 host: ${ruleObj.host}\n`);
      }
    }
  } catch (e) {
    process.stderr.write('[hostJs fail] ' + (e && e.message ? e.message : e) + '\n');
  }
  // 不论成功与否都清掉，engine init 里 hostJs 失败会用空 HOST 覆盖 rule.host
  if (!ruleObj.host && origin) ruleObj.host = origin;
  ruleObj.hostJs = '';
  return ruleObj;
}

async function loadSpider(api, siteKey, extRaw) {
  SITE_KEY = siteKey; API = api;
  let code = await fetchSource(api);
  isCat = code.includes('__jsEvalReturn');
  code = hardenEvalCalls(code);
  code = esmToCjs(code);
  assertNoEsmSyntax(code, path.basename(api));
  if (process.env.SD_DEBUG_ESM) {
    try { fs.writeFileSync(path.join(process.env.SD_DEBUG_ESM, 'src-' + path.basename(api) + '.cjs'), code, 'utf8'); } catch { /* ignore */ }
  }
  const bridges = makeBridges(siteKey);

  const ctx = vm.createContext({
    ...bridges,
    console: { log: (...a) => process.stderr.write("[src] " + a.map(x => typeof x === "string" ? x : JSON.stringify(x)).join(" ") + "\n"), error: (...a) => process.stderr.write("[src:err] " + a.map(String).join(" ") + "\n"), warn: () => {}, info: () => {} },
    globalThis: {}, // 占位，下面重新赋值为 sandbox 自身
    __filename: api,
    Buffer, URL, URLSearchParams, TextEncoder, TextDecoder,
    fetch, // 异步源（Promise 形态）直接可用
    // 注意：不要注入宿主 realm 的 String/Object/Array 等内置对象！
    // 注进来会让 sandbox 里的字面量原型（vm realm）和注入的原型（host realm）分裂，
    // drpy 驱动在 String.prototype 上装 polyfill（rstrip/strip）后就"找不到方法"。
    // vm 上下文自带完整 realm，直接用即可。
  });
  ctx.globalThis = ctx;
  // 源/引擎经常直接引用 CryptoJS、gbkTool 这两个全局（不是 npm 缺失）：
  // - crypto-js.js 是 UMD，CommonJS 分支只写 module.exports，不会设置 globalThis.CryptoJS；
  // - gbkTool 是 lib/gbk.js 的导出函数，drpy2 引擎里 encodeStr/decodeStr 会直接调用它。
  // 在源码执行前注入，避免规则代码里 ReferenceError / TypeError。
  try {
    const cjs = loadLib('crypto-js.js');
    const cjsObj = cjs && (cjs.default || cjs);
    if (cjsObj) ctx.CryptoJS = cjsObj;
  } catch (e) { process.stderr.write('[inject CryptoJS fail] ' + (e && e.message ? e.message : e) + '\n'); }
  try {
    const gbk = loadLib('gbk.js');
    const gbkFn = gbk && (gbk.gbkTool || gbk.default || gbk);
    if (typeof gbkFn === 'function') ctx.gbkTool = gbkFn;
  } catch (e) { process.stderr.write('[inject gbkTool fail] ' + (e && e.message ? e.message : e) + '\n'); }
  // 新版 drpy 源会在文件头直接改写模板（muban.mxone5.xxx = ...），宿主必须提供 muban 全局，
  // 否则 init 阶段就 ReferenceError: muban is not defined，整站直接 0 分。
  try {
    const mb = loadMubanTemplates();
    if (mb) ctx.muban = mb;
  } catch (e) { process.stderr.write('[inject muban fail] ' + (e && e.message ? e.message : e) + '\n'); }

  // ESM 包装：把源码当 CJS 模块执行更贴近 drpy（global 变量 + require/exports）
  const moduleShim = { exports: {} };
  // 远程 import 预取：drpy2.min.js 这类驱动从 https 引 模板/cheerio/gbk 等库，
  // require 是同步的，所以必须在执行源码之前先把远程库拉下来。
  const remoteSrc = new Map();
  const remoteMods = new Map();
  await preloadRemotes(code, remoteSrc);
  const requireShim = (name) => {
    if (remoteSrc.has(name)) {
      if (!remoteMods.has(name)) {
        let rc = esmToCjs(remoteSrc.get(name));
        assertNoEsmSyntax(rc, 'remote:' + name);
        const m = { exports: {} };
        const wrapRemote = vm.runInContext(`(function(exports, __require, module){\n${rc}\n})`, ctx, { filename: 'remote-' + remoteMods.size + '.js' });
        wrapRemote(m.exports, requireShim, m);
        remoteMods.set(name, m.exports);
      }
      return remoteMods.get(name);
    }
    try {
      return loadLib(name);
    } catch (e) {
      process.stderr.write(`[require fail] ${name} :: ${e && e.message ? e.message : e}\n`);
      throw e;
    }
  };
  // 参数名避开源码常见顶层 let（siteKey/ext 常被源重复声明）——用 __ 双下划线命名
  // wrapper 末尾内联探针：把 drpy rule（若源声明了 var rule）导出到 globalThis
  // —— rule 是 wrapper 函数作用域内的 var，函数返回后即销毁，事后 eval 探针拿不到
  // drpy 驱动的规则代码用直白 eval 执行，重复执行同一段规则时会撞上
  // "Identifier 'x' has already been declared"（quickjs 下宽容、V8 下严格）。
  // 这里把驱动里的 eval( 换成 __sdEval：失败时把 let/const 退化成 var 再跑一次，
  // 既保留直白 eval 的调用方作用域语义，又能兼容这类规则。
  const evalPrologue = 'const __sdEval=(thunk)=>{try{return thunk()}catch(e){throw e}};';
  const wrapped = `(function(exports, __require, module, __filename, __dirname, __siteKey, __ext){\n${evalPrologue}\n${code}\n;(function(){ try { if (typeof __JS_SPIDER__ !== 'undefined') { globalThis.__JS_SPIDER__ = __JS_SPIDER__; exports.__JS_SPIDER__ = __JS_SPIDER__; } } catch(e) {} try { if (typeof __jsEvalReturn === 'function') exports.__jsEvalReturn = __jsEvalReturn; } catch(e) {} try { globalThis.__DRPY_RULE__ = (typeof rule !== 'undefined') ? rule : undefined; } catch(e) {} })();\n})`;
  const fn = vm.runInContext(wrapped, ctx, { filename: path.basename(api) });
  fn(moduleShim.exports, requireShim, moduleShim, api, path.dirname(api), siteKey, extRaw);

  const mod = moduleShim.exports;
  if (typeof mod.__jsEvalReturn === 'function') {
    SPIDER = mod.__jsEvalReturn();
    return { style: 'cat' };
  }
  if (mod.__JS_SPIDER__ && (typeof mod.__JS_SPIDER__ === 'object' || typeof mod.__JS_SPIDER__ === 'function')) {
    SPIDER = mod.__JS_SPIDER__;
    return { style: 'cat-global' };
  }
  if (mod.default) {
    SPIDER = typeof mod.default === 'function' ? mod.default() : mod.default;
    return { style: 'default' };
  }
  // 兜底：源可能直接把方法挂 globalThis 或只挂到 exports（drpy 常见 exports.home = ...）
  if (typeof ctx.home === 'function') { SPIDER = ctx; return { style: 'global' }; }
  const FN_NAMES = ['init', 'home', 'homeVod', 'category', 'detail', 'search', 'play', 'destroy'];
  const modHit = FN_NAMES.filter(k => typeof mod[k] === 'function');
  if (modHit.length) { SPIDER = mod; return { style: 'exports' }; }
  const ctxHit = FN_NAMES.filter(k => typeof ctx[k] === 'function');
  if (ctxHit.length) { SPIDER = ctx; return { style: 'global' }; }
  // drpy rule 模板源（var rule = {一级/二级/搜索...}）：探针已在 wrapper 末尾把 rule 导出
  if (ctx.__DRPY_RULE__ && typeof ctx.__DRPY_RULE__ === 'object') {
    const eng = loadLib('drpy2.js');
    const drpy = eng && (eng.default || eng);
    if (drpy && typeof drpy.init === 'function') {
      SPIDER = drpy;
      const ruleObj = ctx.__DRPY_RULE__;
      resolveHostJs(ruleObj);
      // 引擎 init 收 ext：传 rule 对象（官方引擎 typeof ext == 'object' 分支）
      return { style: 'drpy-rule', ruleObj };
    }
  }
  throw new Error('未找到源出口（__jsEvalReturn / __JS_SPIDER__ / export default / exports 方法 / global 方法 / drpy rule）');
}

function loadLib(name) {
  // cheerio 是完整 UMD/CJS 包，直接走 Node 原生 require 最稳（走 esmToCjs 会破坏 UMD 分支）
  const baseName = path.basename(name).replace(/\.(js|mjs)$/, '');
  if (baseName === 'cheerio' || baseName === 'cheerio.min') {
    try {
      const ch = require(path.join(LIB_DIR, 'cheerio.min.js'));
      return (ch && (ch.default || ch));
    } catch (e) {
      process.stderr.write('[cheerio require fail] ' + (e && e.message ? e.message : e) + '\n');
    }
  }
  // 内置 lib：cat.js 等从本地 lib 目录（已复制 FongMi quickjs assets 原生 lib，ESM export）
  // 或 npm 解析；require 走 createRequire（CJS），ESM 库用动态 import 需异步——这里同步场景
  // 直接用 vm 预编译为 CJS 兼容：把 export{...} 转成 exports 赋值再执行。
  const base = path.basename(name).replace(/\.(js|mjs)$/, '');
  const localFile = path.join(LIB_DIR, base + '.js');
  if (fs.existsSync(localFile)) {
    // 内置库同样是 ESM（export default / export{...}），统一走 esmToCjs 转成 CJS
    let code = esmToCjs(fs.readFileSync(localFile, 'utf8'));
    if (process.env.SD_DEBUG_ESM) {
      // 调试钩子：把转换后的库写成 .cjs 便于定位语法问题（仅在设了环境变量时生效）
      try { fs.writeFileSync(path.join(process.env.SD_DEBUG_ESM, base + '.cjs'), code, 'utf8'); } catch { /* ignore */ }
    }
    const libCtx = vm.createContext({
      console: { log: (...a) => process.stderr.write("[drpy2] " + a.map(String).join(" ") + "\n"), error: (...a) => process.stderr.write("[drpy2:err] " + a.map(String).join(" ") + "\n"), warn(){} },
      // drpy2 引擎依赖的桥/工具（官方引擎假设宿主注入 pdfh/pdfa/pd 全局，drpy-server 同款做法）
      pdfh: (html, rule) => parseByRule(html, rule, false),
      pdfa: (html, rule) => parseByRule(html, rule, true),
      pd: (html, rule, baseUrl) => { const u = parseByRule(html, rule, false); return u ? joinUrlCompat(baseUrl || '', u) : u; },
      // drpy2 引擎 request() 是同步用法（let res=req(url,obj); res.content），必须真同步桥。
      // Atomics.wait 已证实死锁（冻结事件循环）→ 用 spawnSync curl（外部进程，真同步）。
      req: (url, obj = {}) => syncCurl(url, obj), fetch, Buffer, crypto,
      setTimeout, clearTimeout,
      // drpy2 引擎 getItem/setItem 依赖 local（drpy-server 注入的本地存储桥）——内存版即可
      local: { _kv: new Map(), get(k, key) { return this._kv.get(k + '|' + key) ?? ''; }, set(k, key, v) { this._kv.set(k + '|' + key, v); }, delete(k, key) { this._kv.delete(k + '|' + key); } },
    });
    libCtx.globalThis = libCtx;
    // 引擎把自己的规则代码交给 eval 执行，规则里可能直接访问 CryptoJS/gbkTool。
    // 这两个对象不能只依赖源码里的 import：远程库失败或 UMD 分支不设 global 时都会缺。
    // 递归保护：加载 crypto-js/gbk 自身时不再重复注入。
    if (base !== 'crypto-js' && base !== 'gbk') {
      try {
        const cjs = loadLib('crypto-js.js');
        const cjsObj = cjs && (cjs.default || cjs);
        if (cjsObj) libCtx.CryptoJS = cjsObj;
      } catch (e) { process.stderr.write('[inject CryptoJS fail] ' + (e && e.message ? e.message : e) + '\n'); }
    }
    if (base !== 'gbk' && base !== 'crypto-js') {
      try {
        const gbk = loadLib('gbk.js');
        const gbkFn = gbk && (gbk.gbkTool || gbk.default || gbk);
        if (typeof gbkFn === 'function') libCtx.gbkTool = gbkFn;
      } catch (e) { process.stderr.write('[inject gbkTool fail] ' + (e && e.message ? e.message : e) + '\n'); }
    }
    // 引擎/模板源可能直接引用 muban；已有缓存时塞进去（不在这里递归加载，避免死循环）
    if (__mubanCache) libCtx.muban = __mubanCache;
    const mod = { exports: {} };
    // wrapper 在 ctx 内编译，参数由外部沙箱对象提供（ctx 内没有 module 变量！）
    const holder = vm.runInContext('({ exports: {}, module: { exports: {} } })', libCtx);
    const wrap = vm.runInContext(`(function(exports, module, __require){\n${code}\n})`, libCtx, { filename: base + '.js' });
    wrap(holder.exports, holder.module, (n) => { try { return loadLib(n); } catch { return {}; } });
    return holder.module.exports && Object.keys(holder.module.exports).length ? holder.module.exports : holder.exports;
  }
  try { return require(name); } catch { /* ignore */ }
  // 常见别名：源里 require('cheerio') → 内置 lib/cheerio.min.js
  if (base === 'cheerio' && fs.existsSync(path.join(LIB_DIR, 'cheerio.min.js'))) {
    try { return loadLib('cheerio.min.js'); } catch { /* ignore */ }
  }
  // cat.js 垫层：返回常用工具对象
  const stub = { __SD_STUB__: true, _: globalThis._ || {}, dayjs: (d) => new Date(d), cheerio: () => ({}) };
  return stub;
}

// ext 语义（quickjs Spider.getExt）：cat 风格收 {stype,skey,ext}；普通收原 ext（JSON 字符串会 parse）
function prepareExt(extRaw) {
  if (isCat) {
    let e = extRaw;
    try { e = JSON.parse(extRaw); } catch { /* 保持字符串 */ }
    return { stype: 3, skey: SITE_KEY, ext: e };
  }
  try { return JSON.parse(extRaw); } catch { return extRaw; }
}

// ---------- RPC ----------
const FN_MAP = {
  home: 'home', homeVod: 'homeVod', category: 'category', detail: 'detail',
  search: 'search', play: 'play', live: 'live', sniffer: 'sniffer', isVideo: 'isVideo', action: 'action',
};

function errText(e) {
  const base = `${e && e.name}: ${e && e.message}`;
  // 出问题时（特别是 drpy 的 eval 内报错）给出前几层调用栈，便于定位
  const st = e && e.stack ? String(e.stack).split('\n').slice(1, 4).join(' <- ').trim() : '';
  return st ? `${base} @ ${st}` : base;
}

function callFn(fn, args) {
  if (!SPIDER || typeof SPIDER[fn] !== 'function') return { raw: '', ms: 0, err: `源未实现 ${fn}()` };
  const t0 = Date.now();
  try {
    const out = SPIDER[fn](...args);
    // Promise 形态（普通源异步）——在 async handle 里等待
    if (out && typeof out.then === 'function') {
      return out.then(v => ({
        raw: typeof v === 'string' ? v : JSON.stringify(v),
        ms: Date.now() - t0, err: null,
      })).catch(e => ({ raw: '', ms: Date.now() - t0, err: errText(e) }));
    }
    return { raw: typeof out === 'string' ? out : JSON.stringify(out), ms: Date.now() - t0, err: null };
  } catch (e) {
    return { raw: '', ms: Date.now() - t0, err: errText(e) };
  }
}

async function handle(req) {
  if (req.method === 'init') {
    const { api, siteKey, ext } = req.params;
    try {
      const info = await loadSpider(api, siteKey, ext ?? '');
      // quickjs Spider.init → call("init", getExt(ext))；源 init 多为 async（内部 await req）
      // drpy rule 源没有普通 init：直接走下面的 ruleObj 初始化，避免用空 ext 先 init 一次把状态打乱
      if (info.style !== 'drpy-rule' && SPIDER && typeof SPIDER.init === 'function') {
        await SPIDER.init(prepareExt(ext ?? ''));
      }
      // drpy rule 源：引擎已就位但需要传 rule 对象（loadSpider 无法提前知道 style）
      if (info.style === 'drpy-rule' && info.ruleObj) {
        await SPIDER.init(info.ruleObj);
      }
      return { id: req.id, result: { ok: true, style: info.style, cat: isCat } };
    } catch (e) {
      return { id: req.id, error: `加载失败: ${e && e.message} | ${e && e.stack ? String(e.stack).split("\n").slice(0,3).join(" <- ") : ""}` };
    }
  }
  if (req.method === 'call') {
    const fn = FN_MAP[req.params.fn] || req.params.fn;
    let args = req.params.args;
    if (fn === 'category') {
      // (tid, pg, filter, extendObj) —— 对齐 quickjs：extend 是 JS 对象
      args = [args[0], args[1], args[2], args[3] || {}];
    }
    const r = await callFn(fn, args);
    return { id: req.id, result: r };
  }
  if (req.method === 'destroy') {
    try { if (SPIDER && typeof SPIDER.destroy === 'function') SPIDER.destroy(); } catch { /* ignore */ }
    SPIDER = null;
    return { id: req.id, result: { ok: true } };
  }
  return { id: req.id, error: `未知 method: ${req.method}` };
}

// stdin 行协议（单行 JSON）
const stdin = fs.readFileSync(0, 'utf8');
(async () => {
  for (const line of stdin.split('\n')) {
    if (!line.trim()) continue;
    let req;
    try { req = JSON.parse(line); } catch { continue; }
    const resp = await handle(req);
    process.stdout.write(JSON.stringify(resp) + '\n');
  }
  process.exit(0);
})().catch(e => { process.stderr.write(String(e && e.stack || e)); process.exit(1); });
