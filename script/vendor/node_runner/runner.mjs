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
import readline from 'node:readline';
import { createRequire } from 'node:module';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { spawnSync } from 'node:child_process';
import { Worker } from 'node:worker_threads';

const require = createRequire(import.meta.url);

/** 桌面探针明确不支持某能力；与真实源/网络错误区分，供探针标记 skipped。 */
class RuntimeUnsupportedError extends Error {
  constructor(message) {
    super(message);
    this.name = 'RuntimeUnsupportedError';
  }
}

// ---------- 内置 lib 兼容层（对应 quickjs assets/js/lib） ----------
// cat.js 是整包 export（lodash+dayjs+jinja2+cheerio+Crypto+Uri...），drpy 源常 require 它。
// Node 环境下若源 require('cat.js') 等内置模块，我们尽力用全局等价物垫住。

// VENDOR 补丁 P2：Windows 上 URL.pathname 会得到 "/E:/..."，
// path.join 后变成 "\E:\...\lib"（不存在的路径），内置库全部加载失败。用 fileURLToPath 修掉。
const LIB_DIR = path.join(path.dirname(fileURLToPath(import.meta.url)), 'lib');
const PROJECT_ROOT = path.resolve(LIB_DIR, '..', '..', '..', '..');
const RUNTIME_CACHE_ROOT = process.env.TVBOX_RUNTIME_CACHE_DIR
  || path.join(PROJECT_ROOT, 'output', 'cache', 'spider_node_work');
const DEFAULT_UA = 'Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 Chrome/125 Mobile Safari/537.36';
let PROXY_BASE = process.env.SD_PROXY_BASE || 'http://127.0.0.1:9978';

/** 把 FongMi NetOptions 的 params 拼到 URL 上；对象/数组/查询串都接受。 */
function withParams(url, params) {
  if (params == null || params === '') return url;
  try {
    const u = new URL(String(url));
    if (typeof params === 'string') {
      new URLSearchParams(params.replace(/^[?&]/, '')).forEach((v, k) => u.searchParams.set(k, v));
    } else if (Array.isArray(params)) {
      for (const item of params) {
        if (Array.isArray(item) && item.length >= 2) u.searchParams.append(String(item[0]), String(item[1]));
      }
    } else if (typeof params === 'object') {
      for (const [k, v] of Object.entries(params)) {
        if (v == null) continue;
        u.searchParams.set(k, String(v));
      }
    }
    return u.toString();
  } catch {
    return url;
  }
}

function normalizeHeaders(value) {
  if (!value) return {};
  if (typeof value === 'string') {
    try { value = JSON.parse(value); } catch { return {}; }
  }
  if (!value || typeof value !== 'object' || Array.isArray(value)) return {};
  return { ...value };
}

/** 对齐 NetOptions.body/data/postType 以及 NetRequest 的 body 校验。 */
function buildBody(options, sync = false, headers = {}) {
  const rawMethod = String(options.method || 'GET').toUpperCase();
  const method = rawMethod === 'HEADER' ? 'HEAD' : rawMethod;
  const hasRaw = options.body !== undefined && options.body !== null;
  const hasData = options.data !== undefined && options.data !== null;
  if (!['GET', 'HEAD', 'POST', 'PUT', 'PATCH', 'DELETE', 'OPTIONS'].includes(method)) {
    throw new Error(`Unsupported method: ${method}`);
  }
  if (hasRaw && hasData) throw new Error('data and body are mutually exclusive');
  if (!hasRaw && !hasData) return undefined;
  if (method === 'GET' || method === 'HEAD') throw new Error(`Method ${method} does not accept a body`);
  const postType = String(options.postType || 'json').toLowerCase();
  if (!['json', 'form', 'form-data'].includes(postType)) throw new Error(`Unsupported postType: ${postType}`);
  if (hasRaw) {
    const hasType = Object.keys(headers || {}).some((k) => k.toLowerCase() === 'content-type');
    if (!hasType) throw new Error('Raw body requires Content-Type');
    if (typeof options.body === 'string') return options.body;
    if (Array.isArray(options.body)) {
      const bytes = options.body.map((v) => {
        const n = Number(v);
        if (!Number.isInteger(n) || n < 0 || n > 255) throw new Error('Raw body bytes must be integers from 0 to 255');
        return n;
      });
      return new Uint8Array(bytes);
    }
    throw new Error('Raw body must be text or bytes');
  }
  const data = options.data;
  if (postType !== 'json' && (typeof data !== 'object' || data == null || Array.isArray(data))) {
    throw new Error('Form data must be an object');
  }
  if (postType === 'json') return JSON.stringify(data);
  if (postType === 'form') return new URLSearchParams(
    Object.entries(data).map(([k, v]) => [k, v == null ? '' : String(v)]),
  ).toString();
  if (sync) throw new Error('form-data requires async request');
  const form = new FormData();
  for (const [k, v] of Object.entries(data)) {
    if (v != null) form.append(k, String(v));
  }
  return form;
}

function netErrorText(e) {
  const name = (e && e.name) || 'Error';
  const message = String((e && e.message) || e || '');
  if (name === 'AbortError' || /abort/i.test(message)) {
    return message.includes('callTimeout') ? 'Canceled: call timeout' : 'Timed out: request timeout';
  }
  if (/certificate|tls|ssl/i.test(message)) return `${name}: TLS verification failed`;
  if (/dns|getaddrinfo|ENOTFOUND|EAI_AGAIN/i.test(message)) return `${name}: Host resolution failed`;
  return `${name}: ${message}`;
}

function responseContent(buf, options) {
  const buffer = Number(options.buffer ?? 0);
  if (!Number.isInteger(buffer) || buffer < 0 || buffer > 3) {
    throw new Error('Buffer must be an integer from 0 to 3');
  }
  if (buffer === 2) return buf.toString('base64');
  // FongMi buffer=1 是 ByteArray（可索引字节数组），buffer=3 是 ArrayBuffer。
  // buffer=3 必须保留 ArrayBuffer 身份，源会用 content.byteLength + new Uint8Array(content)。
  if (buffer === 1) return Array.from(buf);
  if (buffer === 3) return buf.buffer.slice(buf.byteOffset, buf.byteOffset + buf.byteLength);
  return buf.toString(options.charset || 'utf-8');
}

function safeSiteDir(siteKey) {
  const hash = crypto.createHash('sha1').update(String(siteKey || '')).digest('hex').slice(0, 16);
  return path.join(RUNTIME_CACHE_ROOT, hash);
}

function loadJsonFile(file, fallback) {
  try {
    if (!fs.existsSync(file)) return fallback;
    const value = JSON.parse(fs.readFileSync(file, 'utf8'));
    return value == null ? fallback : value;
  } catch { return fallback; }
}

function sleepSync(ms) {
  try { Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, ms); }
  catch { /* ignore */ }
}

/** 跨进程写锁：同一 runtime cache 目录会被多个 py/js 子进程同时写。
 *  仅锁住 write+rename，避免两个进程的 tmp/rename 交错导致 last-write-wins
 *  之外的半截文件；锁文件超过 10s 视为陈旧并清理。 */
function withFileLockSync(file, fn) {
  const lock = `${file}.lock`;
  const deadline = Date.now() + 8000;
  let fd = null;
  while (true) {
    try {
      fd = fs.openSync(lock, 'wx');
      fs.writeSync(fd, `${process.pid} ${Date.now()}`);
      break;
    } catch (e) {
      if (!e || e.code !== 'EEXIST') throw e;
      try {
        const st = fs.statSync(lock);
        if (Date.now() - st.mtimeMs > 10000) {
          fs.unlinkSync(lock);
          continue;
        }
      } catch { /* lock disappeared */ }
      if (Date.now() >= deadline) throw new Error(`lock timeout: ${lock}`);
      sleepSync(25);
    }
  }
  try {
    return fn();
  } finally {
    try { fs.closeSync(fd); } catch { /* ignore */ }
    try { fs.unlinkSync(lock); } catch { /* ignore */ }
  }
}

function writeJsonAtomic(file, value) {
  try {
    fs.mkdirSync(path.dirname(file), { recursive: true });
    withFileLockSync(file, () => {
      const tmp = `${file}.${process.pid}.${Date.now()}.tmp`;
      fs.writeFileSync(tmp, JSON.stringify(value), 'utf8');
      fs.renameSync(tmp, file);
    });
  } catch (e) {
    process.stderr.write(`[runtime-cache] 写入失败 ${file}: ${e && e.message ? e.message : e}\n`);
  }
}

function cookieJarFromObject(raw) {
  const out = new Map();
  if (!raw || typeof raw !== 'object') return out;
  for (const [host, jar] of Object.entries(raw)) {
    if (!jar || typeof jar !== 'object') continue;
    const values = new Map();
    for (const [k, v] of Object.entries(jar)) {
      // 兼容旧格式（name -> "value"）和新格式（name -> 属性对象）。
      if (v && typeof v === 'object' && 'value' in v) {
        values.set(String(k), {
          value: String(v.value ?? ''),
          path: String(v.path || '/'),
          secure: Boolean(v.secure),
          httpOnly: Boolean(v.httpOnly),
          sameSite: String(v.sameSite || ''),
          expires: Number(v.expires) || 0,
        });
      } else {
        values.set(String(k), { value: String(v), path: '/', secure: false, httpOnly: false, sameSite: '', expires: 0 });
      }
    }
    out.set(String(host), values);
  }
  return out;
}

function cookieJarToObject(jars) {
  const out = {};
  for (const [host, jar] of jars.entries()) {
    if (!jar || !jar.size) continue;
    const entries = {};
    for (const [name, entry] of jar.entries()) {
      entries[name] = entry && typeof entry === 'object'
        ? { value: String(entry.value ?? ''), path: entry.path || '/', secure: Boolean(entry.secure),
            httpOnly: Boolean(entry.httpOnly), sameSite: entry.sameSite || '', expires: Number(entry.expires) || 0 }
        : { value: String(entry ?? ''), path: '/', secure: false, httpOnly: false, sameSite: '', expires: 0 };
    }
    out[host] = entries;
  }
  return out;
}

/** 持久化 local：按 siteKey 分目录，key 里带命名空间，进程重启后仍然存在。 */
class PersistentLocal {  constructor(file) {
    this.file = file;
    this.data = loadJsonFile(file, {});
    if (!this.data || typeof this.data !== 'object') this.data = {};
  }
  get(ns, key) {
    const value = this.data?.[ns]?.[key];
    return value === undefined ? '' : String(value);
  }
  has(ns, key) {
    return Boolean(this.data?.[ns] && Object.prototype.hasOwnProperty.call(this.data[ns], key));
  }
  set(ns, key, value) {
    if (!this.data[ns] || typeof this.data[ns] !== 'object') this.data[ns] = {};
    this.data[ns][key] = String(value);
    writeJsonAtomic(this.file, this.data);
  }
  delete(ns, key) {
    if (this.data[ns]) {
      delete this.data[ns][key];
      writeJsonAtomic(this.file, this.data);
    }
  }
  clear() {
    this.data = {};
    writeJsonAtomic(this.file, this.data);
  }
}

/** 持久化 NetCache：只保存 persist=true 的条目；其余条目仅留在内存。
 *  容量对齐 FongMi NetCache：最多 64 条 / 16MB，超出按 LRU 淘汰。
 */
const CACHE_MAX_ENTRIES = 64;
const CACHE_MAX_BYTES = 16 * 1024 * 1024;

function cacheValueBytes(value) {
  try {
    return Buffer.byteLength(typeof value === 'string' ? value : JSON.stringify(value), 'utf8');
  } catch { return 0; }
}

class PersistentCache {
  constructor(file) {
    this.file = file || null;
    this.map = new Map();
    this.persisted = new Set();
    this.bytes = 0;
    if (!this.file) return;
    const raw = loadJsonFile(this.file, {});
    if (raw && typeof raw === 'object') {
      for (const [k, v] of Object.entries(raw)) {
        if (v && typeof v === 'object' && 'value' in v) {
          const entry = { value: v.value, ts: Number(v.ts) || 0 };
          entry.bytes = cacheValueBytes(entry.value);
          this.map.set(k, entry);
          this.persisted.add(k);
          this.bytes += entry.bytes;
        }
      }
    }
    if (this._evict()) this.save();
  }
  get(key) {
    const entry = this.map.get(key);
    if (entry) {
      // 命中即刷新 LRU 顺序。
      this.map.delete(key);
      this.map.set(key, entry);
    }
    return entry;
  }
  set(key, value, persist = false) {
    const old = this.map.get(key);
    if (old) this.bytes -= old.bytes || 0;
    else if (this.persisted.has(key)) this.persisted.delete(key);
    const entry = { value, ts: Date.now(), bytes: cacheValueBytes(value) };
    this.map.set(key, entry);
    this.bytes += entry.bytes;
    if (persist) this.persisted.add(key);
    else this.persisted.delete(key);
    const evictedPersisted = this._evict();
    if (persist || evictedPersisted) this.save();
  }
  delete(key, persist = false) {
    const old = this.map.get(key);
    if (old) this.bytes -= old.bytes || 0;
    this.map.delete(key);
    this.persisted.delete(key);
    if (persist) this.save();
  }
  clear(persist = false) {
    this.map.clear();
    this.persisted.clear();
    this.bytes = 0;
    if (persist) this.save();
  }
  _evict() {
    let removedPersisted = false;
    while ((this.map.size > CACHE_MAX_ENTRIES || this.bytes > CACHE_MAX_BYTES) && this.map.size) {
      const oldest = this.map.keys().next().value;
      const entry = this.map.get(oldest);
      this.map.delete(oldest);
      this.bytes -= entry ? (entry.bytes || 0) : 0;
      if (this.persisted.delete(oldest)) removedPersisted = true;
    }
    return removedPersisted;
  }
  save() {
    if (!this.file) return;
    const out = {};
    for (const [k, v] of this.map.entries()) {
      if (this.persisted.has(k)) out[k] = { value: v.value, ts: v.ts };
    }
    writeJsonAtomic(this.file, out);
  }
}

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
    const res = await fetch(p.url, { method: p.method, headers: p.headers, body: p.body, signal: ctl.signal, redirect: p.redirect ? 'follow' : 'manual' });
    const buf = Buffer.from(await res.arrayBuffer());
    const headers = {};
    res.headers.forEach((v, k) => { headers[k] = v; });
    let content;
    if (p.buffer === 2) content = buf.toString('base64');
    else if (p.buffer === 1 || p.buffer === 3) content = Array.from(buf);
    else content = buf.toString(p.charset || 'utf8');
    process.stdout.write(JSON.stringify({ ok: res.ok, status: res.status, code: res.status, headers, content }));
  } catch (e) {
    process.stdout.write(JSON.stringify({ ok: false, status: 500, code: 500, headers: {}, content: '', error: String((e && e.message) || e) }));
  } finally { clearTimeout(timer); }
})();
`;

/**
 * 常驻同步 HTTP 通道：worker_threads + SharedArrayBuffer + Atomics.wait。
 *
 * drpy 的 `req()` 必须同步返回，但主线程阻塞后事件循环停摆，fetch 无法完成。
 * worker 线程不受主线程 Atomics.wait 影响，因此由它跑 fetch，主线程只等状态位。
 * 相比旧 spawnSync（每请求新进程 + 新 TLS，实测 0.45s），这里复用进程与连接池。
 * 任意失败都会返回 null，由调用方回退到 spawnSync 老路径，保证不因新路径失效而全挂。
 */
const SYNC_HTTP_WORKER = (() => {
  const REQ_CAP = 1 << 20;      // 1MB 请求体（含 POST form/json）
  const RESP_CAP = 12 << 20;    // 12MB 响应体（HTML/JSON 足够）
  let worker = null;
  let ctrl = null;
  let reqBuf = null;
  let respBuf = null;
  let seq = 0;
  let disabled = false;

  const workerFile = path.join(path.dirname(fileURLToPath(import.meta.url)), 'sync_http_worker.mjs');

  function start() {
    try {
      const sab = new SharedArrayBuffer(16);
      ctrl = new Int32Array(sab);
      const reqSab = new SharedArrayBuffer(REQ_CAP);
      const respSab = new SharedArrayBuffer(RESP_CAP);
      reqBuf = new Uint8Array(reqSab);
      respBuf = new Uint8Array(respSab);
      worker = new Worker(workerFile, { workerData: { sab, reqSab, respSab } });
      worker.on('error', () => { disabled = true; });
      worker.unref();
      return true;
    } catch (e) {
      process.stderr.write('[sync-http] worker 启动失败，回退 spawnSync: ' + (e && e.message ? e.message : e) + '\n');
      disabled = true;
      worker = null;
      return false;
    }
  }

  function restart() {
    try { if (worker) worker.terminate(); } catch { /* ignore */ }
    worker = null;
    ctrl = null;
    return start();
  }

  function call(payload, timeoutMs) {
    if (disabled) return null;
    if (!worker && !start()) return null;
    let bytes;
    try { bytes = Buffer.from(JSON.stringify(payload), 'utf8'); } catch { return null; }
    if (bytes.length > REQ_CAP) return null;
    try {
      reqBuf.set(bytes);
      Atomics.store(ctrl, 1, bytes.length);
      Atomics.store(ctrl, 2, 0);
      Atomics.store(ctrl, 3, ++seq);
      Atomics.store(ctrl, 0, 1);
      Atomics.notify(ctrl, 0);
      const deadline = Date.now() + timeoutMs;
      // 先判状态再等，避免请求极快完成时错过 not-equal 的短路。
      while (Atomics.load(ctrl, 0) !== 2) {
        const left = deadline - Date.now();
        if (left <= 0) { restart(); return null; }
        Atomics.wait(ctrl, 0, 1, Math.min(left, 250));
      }
      const len = Atomics.load(ctrl, 2);
      const text = Buffer.from(respBuf.buffer, 0, len).toString('utf8');
      Atomics.store(ctrl, 0, 0);
      return JSON.parse(text);
    } catch (e) {
      restart();
      return null;
    }
  }

  return { call, restart };
})();

function syncCurl(url, options = {}) {
  const headers = normalizeHeaders(options.headers);
  if (!Object.keys(headers).some(k => k.toLowerCase() === 'user-agent')) headers['User-Agent'] = DEFAULT_UA;
  if (!Object.keys(headers).some(k => k.toLowerCase() === 'referer')) {
    try { const u = new URL(url); headers['Referer'] = `${u.protocol}//${u.host}/`; } catch { /* ignore */ }
  }
  const method = String(options.method || 'GET').toUpperCase() === 'HEADER'
    ? 'HEAD'
    : String(options.method || 'GET').toUpperCase();
  let body;
  try { body = buildBody(options, true, headers); }
  catch (e) { return { ok: false, status: 500, code: 500, headers: {}, content: '', error: netErrorText(e) }; }
  if (body instanceof Uint8Array) {
    return { ok: false, status: 500, code: 500, headers: {}, content: '', error: 'Error: raw bytes require async request' };
  }
  const timeout = Math.min(Number(options.timeout) || 10000, 30000);
  const reqPayload = {
    url: withParams(url, options.params),
    method,
    headers,
    body,
    timeout,
    buffer: Number(options.buffer || 0),
    charset: options.charset || 'utf-8',
    redirect: Number(options.redirect ?? 1) === 1 ? 1 : 0,
  };
  // 首选常驻 worker（连接复用，无进程启动开销）
  const fast = SYNC_HTTP_WORKER.call(reqPayload, timeout + 3000);
  if (fast && typeof fast === 'object') return fast;
  // 回退：老 spawnSync 路径
  const payload = Buffer.from(JSON.stringify(reqPayload), 'utf8').toString('base64');
  try {
    const r = spawnSync(process.execPath, ['-e', SYNC_FETCH_SCRIPT, payload], {
      encoding: 'utf8', maxBuffer: 32 * 1024 * 1024, timeout: timeout + 5000,
    });
    if (r.error || !r.stdout) {
      return { ok: false, status: 500, code: 500, headers: {}, content: '', error: netErrorText({ message: String((r.error && r.error.message) || 'empty') }) };
    }
    return JSON.parse(r.stdout.trim());
  } catch (e) {
    return { ok: false, status: 500, code: 500, headers: {}, content: '', error: netErrorText(e) };
  }
}

function makeBridges(siteKey) {
  // ---- http 桥（Global.java + http.js 语义）----
  // Node 主线程 Atomics.wait 会冻结事件循环导致 fetch 死锁，同步桥不可行。
  // 方案：req/_http/http 均返回 Promise（原生 fetch），源代码 await req(...) 即可（drpy/App 系源全部 async/await）；
  // callFn 已对 Promise 做了 await。返回结构与 FongMi http.js 一致：{code, headers, content}。
  const siteDir = safeSiteDir(siteKey);
  // FongMi 根 Net 的 Cookie 由宿主持久化；这里按 siteKey 落盘，保证 runner 重启后
  // 根请求仍能带上上次登录/挑战拿到的 Cookie。session 的 Cookie 仍只在本进程内存。
  const cookiesFile = path.join(siteDir, 'cookies.json');
  const rootCookies = cookieJarFromObject(loadJsonFile(cookiesFile, {}));
  const saveRootCookies = () => writeJsonAtomic(cookiesFile, cookieJarToObject(rootCookies));
  const sessions = new Map();
  const sessionSeq = { value: 0 };
  const cookieKey = (url) => { try { return new URL(url).hostname; } catch { return ''; } };
  const cookieDomains = (hostname) => {
    const host = String(hostname || '').toLowerCase();
    if (!host) return [];
    const parts = host.split('.');
    if (parts.length < 2) return [host];
    const out = [];
    for (let i = parts.length - 1; i > 0; i -= 1) out.push(parts.slice(i).join('.'));
    out.push(host);
    return out;
  };
  const cookieDomainFor = (host, domainAttr) => {
    const domain = String(domainAttr || '').trim().replace(/^\./, '').toLowerCase();
    if (domain && (host === domain || host.endsWith(`.${domain}`))) return domain;
    return host;
  };
  const cookieExpired = (attrs) => {
    const maxAge = String(attrs.get('max-age') || '').trim();
    if (maxAge) {
      const value = Number(maxAge);
      if (Number.isFinite(value)) return value <= 0;
    }
    const expires = String(attrs.get('expires') || '').trim();
    if (expires) {
      const when = Date.parse(expires);
      if (Number.isFinite(when)) return when <= Date.now();
    }
    return false;
  };
  const cookiePathFor = (requestPath, attrPath) => {
    const raw = String(attrPath || '').trim();
    if (raw.startsWith('/')) return raw;
    const path = String(requestPath || '/');
    if (!path.startsWith('/')) return '/';
    const idx = path.lastIndexOf('/');
    return idx <= 0 ? '/' : path.slice(0, idx);
  };
  const cookiePathMatch = (requestPath, cookiePath) => {
    const req = String(requestPath || '/');
    const path = String(cookiePath || '/');
    if (path === '/') return true;
    return req === path || req.startsWith(path.endsWith('/') ? path : `${path}/`);
  };
  const cookieUrlParts = (url) => {
    try {
      const parsed = new URL(String(url));
      return { host: parsed.hostname, path: parsed.pathname || '/', secure: parsed.protocol === 'https:' };
    } catch { return { host: '', path: '/', secure: false }; }
  };
  const cookieEntryExpired = (entry) => Boolean(entry && entry.expires && entry.expires > 0 && entry.expires <= Date.now());
  const cookieJar = (netId) => {
    if (netId == null || netId === '') return rootCookies;
    const id = Number(netId);
    const session = sessions.get(id);
    if (!session) throw new Error('Network session is closed');
    return session.cookies;
  };
  const cookieHeader = (url, netId = null) => {
    const parts = cookieUrlParts(url);
    if (!parts.host) return '';
    const jars = cookieJar(netId);
    const values = new Map();
    for (const domain of cookieDomains(parts.host)) {
      const jar = jars.get(domain);
      if (!jar) continue;
      for (const [k, entry] of jar.entries()) {
        const cookie = entry && typeof entry === 'object' ? entry : { value: String(entry ?? ''), path: '/', secure: false, expires: 0 };
        if (!cookiePathMatch(parts.path, cookie.path || '/')) continue;
        if (cookie.secure && !parts.secure) continue;
        if (cookieEntryExpired(cookie)) continue;
        // 更具体的 Path 后写入，覆盖父域/父路径的同名 Cookie。
        values.set(k, String(cookie.value ?? ''));
      }
    }
    return [...values.entries()].map(([k, v]) => `${k}=${v}`).join('; ');
  };
  const absorbCookies = (url, res, netId = null) => {
    const parts = cookieUrlParts(url);
    const host = parts.host;
    if (!host) return false;
    let lines = [];
    try { lines = res.headers.getSetCookie ? res.headers.getSetCookie() : []; } catch { lines = []; }
    if (!lines.length) {
      const raw = res.headers.get('set-cookie');
      if (raw) lines = raw.split(/,(?=\s*[^;,=]+=[^;,]*)/);
    }
    if (!lines.length) return false;
    const jars = cookieJar(netId);
    let changed = false;
    for (const line of lines) {
      const partsLine = String(line).split(';');
      const pair = String(partsLine[0] || '').trim();
      const eq = pair.indexOf('=');
      if (eq <= 0) continue;
      const name = pair.slice(0, eq).trim();
      const value = pair.slice(eq + 1).trim();
      const attrs = new Map();
      for (const item of partsLine.slice(1)) {
        const trimmed = String(item).trim();
        if (!trimmed) continue;
        const idx = trimmed.indexOf('=');
        if (idx > 0) attrs.set(trimmed.slice(0, idx).trim().toLowerCase(), trimmed.slice(idx + 1).trim());
        else attrs.set(trimmed.toLowerCase(), '');
      }
      const domain = cookieDomainFor(host, attrs.get('domain'));
      const path = cookiePathFor(parts.path, attrs.get('path'));
      const jar = jars.get(domain) || new Map();
      const existing = jar.get(name);
      if (cookieExpired(attrs)) {
        // 删除只删除同一 name + domain + path 的条目，避免误删其它路径的登录态。
        if (existing && (existing.path || '/') === path) {
          jar.delete(name);
          if (jar.size) jars.set(domain, jar);
          else jars.delete(domain);
          changed = true;
        }
      } else {
        const expires = Number(attrs.get('max-age')) > 0
          ? Date.now() + Number(attrs.get('max-age')) * 1000
          : (attrs.get('expires') ? Date.parse(attrs.get('expires')) : 0);
        jar.set(name, {
          value,
          path,
          secure: attrs.has('secure'),
          httpOnly: attrs.has('httponly'),
          sameSite: String(attrs.get('samesite') || ''),
          expires: Number.isFinite(expires) ? expires : 0,
        });
        jars.set(domain, jar);
        changed = true;
      }
    }
    if (changed && (netId == null || netId === '')) saveRootCookies();
    return changed;
  };
  const fetchPromise = async (rawUrl, options = {}) => {
    const url = withParams(rawUrl, options.params);
    const ctl = new AbortController();
    const timeout = Math.max(1, Number(options.timeout) || 10000);
    const callTimeout = Math.max(0, Number(options.callTimeout) || 0);
    const timer = setTimeout(() => ctl.abort(new Error(`timeout ${timeout}ms`)), timeout);
    const callTimer = callTimeout > 0 ? setTimeout(() => ctl.abort(new Error(`callTimeout ${callTimeout}ms`)), callTimeout) : null;
    try {
      const headers = normalizeHeaders(options.headers);
      const rawMethod = String(options.method || 'GET').toUpperCase();
      const method = rawMethod === 'HEADER' ? 'HEAD' : rawMethod;
      const body = buildBody(options, false, headers);
      const hasType = Object.keys(headers).some(k => k.toLowerCase() === 'content-type');
      const isFormData = body != null && typeof FormData !== 'undefined' && body instanceof FormData;
      if (body != null && !isFormData && !hasType) {
        const pt = String(options.postType || 'json').toLowerCase();
        headers['Content-Type'] = pt === 'form'
          ? 'application/x-www-form-urlencoded; charset=utf-8'
          : 'application/json; charset=utf-8';
      }
      if (isFormData && hasType) {
        // FormData 必须让 fetch 自己生成 multipart boundary；调用方手写的 Content-Type 会丢 boundary。
        for (const k of Object.keys(headers)) if (k.toLowerCase() === 'content-type') delete headers[k];
      }
      const netId = options.netId == null || options.netId === '' ? null : Number(options.netId);
      const useCookie = options.cookie === true || netId != null;
      const hasCookie = Object.keys(headers).some(k => k.toLowerCase() === 'cookie');
      if (!hasCookie && useCookie) {
        const cookie = cookieHeader(url, netId);
        if (cookie) headers.Cookie = cookie;
      }
      const result = await fetch(url, {
        method,
        headers,
        body,
        signal: ctl.signal,
        redirect: Number(options.redirect ?? 1) === 1 ? 'follow' : 'manual',
      });
      if (useCookie) absorbCookies(url, result, netId);
      const responseHeaders = {};
      result.headers.forEach((v, k) => { responseHeaders[k] = v; });
      const contentType = result.headers.get('content-type') || '';
      const charset = options.charset || (contentType.match(/charset=([^;]+)/i)?.[1] || 'utf-8').trim();
      // 真流式：只取响应头，body 交给 openStream 的 reader 分块读。
      // 不能在这里 await arrayBuffer()，否则又把整个媒体读进内存。
      if (options.__stream === true) {
        return {
          ok: result.ok, status: result.status, code: result.status,
          headers: responseHeaders, contentType, response: result,
        };
      }
      const buf = Buffer.from(await result.arrayBuffer());
      if (options.__raw === true) {
        return {
          ok: result.ok, status: result.status, code: result.status,
          headers: responseHeaders, contentType, buffer: buf,
        };
      }
      return { ok: result.ok, status: result.status, code: result.status, headers: responseHeaders, content: responseContent(buf, { ...options, charset }) };
    } catch (e) {
      return { ok: false, status: 0, code: '', headers: {}, content: '', error: netErrorText(e) };
    } finally {
      clearTimeout(timer);
      if (callTimer) clearTimeout(callTimer);
    }
  };
  const localStore = new PersistentLocal(path.join(siteDir, 'local.json'));
  return {
    __fetch: fetchPromise,
    __local: { _kv: localStore.data, get(k, key) { return localStore.get(k, key); }, has(k, key) { return localStore.has(k, key); }, set(k, key, v) { localStore.set(k, key, v); }, delete(k, key) { localStore.delete(k, key); } },
    __setupDir: siteDir,
    __cookieHeader: cookieHeader,
    __setCookie: (url, cookie, netId = null) => {
      const key = cookieKey(url);
      if (!key) return true;
      const parts = cookieUrlParts(url);
      const jar = cookieJar(netId).get(key) || new Map();
      // 与浏览器 document.cookie / FongMi setCookie 对齐：允许带 Path/Secure 等属性。
      const segments = String(cookie || '').split(';');
      const pair = String(segments[0] || '').trim();
      const eq = pair.indexOf('=');
      if (eq <= 0) return true;
      const name = pair.slice(0, eq).trim();
      const value = pair.slice(eq + 1).trim();
      const attrs = new Map();
      for (const item of segments.slice(1)) {
        const part = item.trim();
        if (!part) continue;
        const idx = part.indexOf('=');
        if (idx > 0) attrs.set(part.slice(0, idx).trim().toLowerCase(), part.slice(idx + 1).trim());
        else attrs.set(part.toLowerCase(), '');
      }
      jar.set(name, {
        value,
        path: cookiePathFor(parts.path, attrs.get('path')),
        secure: attrs.has('secure'),
        httpOnly: attrs.has('httponly'),
        sameSite: String(attrs.get('samesite') || ''),
        expires: Number(attrs.get('max-age')) > 0
          ? Date.now() + Number(attrs.get('max-age')) * 1000
          : (attrs.get('expires') ? Date.parse(attrs.get('expires')) || 0 : 0),
      });
      cookieJar(netId).set(key, jar);
      if (netId == null || netId === '') saveRootCookies();
      return true;
    },
    __session: () => {
      const id = ++sessionSeq.value;
      sessions.set(id, { cookies: new Map() });
      return id;
    },
    __sessionInfo: (id) => sessions.get(Number(id)) || null,
    __closeSession: (id) => {
      if (id == null || id === '') return true;
      sessions.delete(Number(id));
      return true;
    },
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
        const m = String(mode).toLowerCase();
        const algo = m.includes('ctr') ? 'aes-128-ctr' : m.includes('ecb') ? 'aes-128-ecb' : 'aes-128-cbc';
        const k = Buffer.from(String(key).padEnd(16, '\0').slice(0, 16), 'utf8');
        const i = Buffer.from(String(iv).padEnd(16, '\0').slice(0, 16), 'utf8');
        const data = inBase64 ? Buffer.from(input, 'base64') : Buffer.from(input, 'utf8');
        const dc = encrypt ? crypto.createCipheriv(algo, k, algo.endsWith('-ecb') ? null : i) : crypto.createDecipheriv(algo, k, algo.endsWith('-ecb') ? null : i);
        if (m.includes('nopadding')) dc.setAutoPadding(false);
        const out = Buffer.concat([dc.update(data), dc.final()]);
        return outBase64 ? out.toString('base64') : out.toString('utf8');
      } catch (e) { return ''; }
    },
    desX(mode, encrypt, input, inBase64, key, iv, outBase64) {
      try {
        const raw = Buffer.from(String(key), 'utf8');
        let k;
        if (raw.length >= 24) k = raw.subarray(0, 24);
        else if (raw.length >= 16) k = Buffer.concat([raw.subarray(0, 16), raw.subarray(0, 8)]);
        else k = Buffer.concat([raw, raw, raw]).subarray(0, 24);
        const i = Buffer.from(String(iv).padEnd(8, '\0').slice(0, 8), 'utf8');
        const data = inBase64 ? Buffer.from(input, 'base64') : Buffer.from(input, 'utf8');
        const dc = encrypt ? crypto.createCipheriv('des-ede3-cbc', k, i) : crypto.createDecipheriv('des-ede3-cbc', k, i);
        const out = Buffer.concat([dc.update(data), dc.final()]);
        return outBase64 ? out.toString('base64') : out.toString('utf8');
      } catch (e) { return ''; }
    },
    rsaX(mode, pub, encrypt, input, inBase64, key, outBase64) {
      return rsaXCompat(mode, pub, encrypt, input, inBase64, key, outBase64);
    }, // 桌面桥 RSA，对齐 FongMi Crypto.rsa
    s2t(t) { return t; }, t2s(t) { return t; }, // 简繁转换桌面桥省略
    getProxy(local) { return `http://127.0.0.1:9978/proxy?do=js&siteKey=${encodeURIComponent(siteKey)}`; },
    js2Proxy(dynamic, siteType, sKey, url, headers) {
      const query = new URLSearchParams({ do: 'js', from: 'catvod', siteType: String(siteType || ''), siteKey: String(sKey || siteKey) });
      if (url) query.set('url', String(url));
      if (headers) query.set('header', JSON.stringify(headers));
      return `${PROXY_BASE}/proxy?${query.toString()}`;
    },
    local: { _kv: localStore.data, get(k, key) { return localStore.get(k, key); }, set(k, key, v) { localStore.set(k, key, v); }, delete(k, key) { localStore.delete(k, key); } },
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

function rsaXCompat(mode, publicKey, encrypt, input, inBase64, key, outBase64) {
  try {
    const normalizedMode = String(mode || '');
    const allowed = {
      'RSA/PKCS1': { padding: crypto.constants.RSA_PKCS1_PADDING, overhead: 11 },
      'RSA/None/OAEPPadding': { padding: crypto.constants.RSA_PKCS1_OAEP_PADDING, overhead: 42, oaep: true },
      'RSA/None/NoPadding': { padding: crypto.constants.RSA_NO_PADDING, overhead: 0 },
    };
    const conf = allowed[normalizedMode];
    if (!conf) return '';
    let rawKey = String(key || '');
    if (!rawKey.includes('BEGIN ')) {
      const body = rawKey.replace(/\s+/g, '').replace(/-/g, '+').replace(/_/g, '/');
      const label = publicKey ? 'PUBLIC' : 'PRIVATE';
      rawKey = `-----BEGIN ${label} KEY-----\n${body.match(/.{1,64}/g)?.join('\n') || ''}\n-----END ${label} KEY-----`;
    }
    const keyObj = publicKey ? crypto.createPublicKey(rawKey) : crypto.createPrivateKey(rawKey);
    const modulusBytes = Math.ceil((keyObj.asymmetricKeyDetails?.modulusLength || 0) / 8);
    if (!modulusBytes) return '';
    const data = inBase64
      ? Buffer.from(String(input || '').replace(/-/g, '+').replace(/_/g, '/'), 'base64')
      : Buffer.from(String(input ?? ''), 'utf8');
    if (!data.length) return '';
    const encryptBlock = Math.max(1, modulusBytes - conf.overhead);
    const decryptBlock = modulusBytes;
    const blockSize = encrypt ? encryptBlock : decryptBlock;
    const parts = [];
    for (let offset = 0; offset < data.length; offset += blockSize) {
      const length = Math.min(blockSize, data.length - offset);
      let block = data.subarray(offset, offset + length);
      if (encrypt && conf.padding === crypto.constants.RSA_NO_PADDING && length < modulusBytes) {
        const padded = Buffer.alloc(modulusBytes);
        block.copy(padded, modulusBytes - length);
        block = padded;
      }
      const options = { key: keyObj, padding: conf.padding };
      if (conf.oaep) options.oaepHash = 'sha1';
      const out = encrypt
        ? (publicKey ? crypto.publicEncrypt(options, block) : crypto.privateEncrypt(options, block))
        : (publicKey ? crypto.publicDecrypt(options, block) : crypto.privateDecrypt(options, block));
      parts.push(out);
    }
    const result = Buffer.concat(parts);
    return outBase64 ? result.toString('base64') : result.toString('utf8');
  } catch {
    return '';
  }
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
let SD_NET = null;
let SD_HOST = null;
let MODERN = false;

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
    specs.add(m[2]);
  }
  for (const m of code.matchAll(/import\s*['"]([^'"]+)['"]/g)) {
    specs.add(m[1]);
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

async function preloadRemotes(code, store, depth = 3, base = '') {
  const now = Date.now();
  const pending = collectImportSpecs(code)
    .map((src) => resolveSpec(src, base))
    .filter((url) => /^https?:/.test(url) && !store.has(url) && !(failedRemotes.has(url) && now - failedRemotes.get(url) < 10 * 60 * 1000));
  if (!pending.length || depth <= 0) return;
  for (const url of pending) {
    try {
      const f = cacheFileOf(url);
      if (fs.existsSync(f) && now - fs.statSync(f).mtimeMs < REMOTE_TTL_MS) {
        const text = fs.readFileSync(f, 'utf8');
        store.set(url, text);
        await preloadRemotes(text, store, depth - 1, url);
        continue;
      }
      const res = await fetch(url, { signal: AbortSignal.timeout(8000) });
      if (!res.ok) { failedRemotes.set(url, now); continue; }
      const text = await res.text();
      store.set(url, text);
      try { fs.mkdirSync(LIB_CACHE_DIR, { recursive: true }); fs.writeFileSync(f, text); } catch { /* 缓存失败不影响主流程 */ }
      await preloadRemotes(text, store, depth - 1, url);
    } catch { failedRemotes.set(url, now); /* 远程库取不到就交给 try/catch 兜底 */ }
  }
}

/**
 * 相对 import 缺失时允许回退到内置 lib 的白名单。
 *
 * drpy2 的 ESM 版驱动会 `import {cheerio, 模板} from "./drpy-core-lite.min.js"`，
 * 而订阅只提供驱动本体，兄弟文件永远不在缓存目录里。这类“框架级兄弟依赖”
 * 必须按文件名回退，否则整个驱动在 init 阶段就崩（来源是好的，判死是误判）。
 * 只放行已知结构可对齐的文件，避免拿结构不同的模块硬顶，把真缺依赖伪装成别的错误。
 */
const RELATIVE_LIB_FALLBACK = new Set([
  'drpy-core-lite.min.js', 'drpy-core.min.js',
  '模板.js', 'cheerio.min.js', 'gbk.js', 'crypto-js.js',
  'catvod.js', 'similarity.js', 'http.js', 'net.js', 'dialog.js',
]);

/** ESM specifier → 可 require 的路径；assets://js/lib/x.js 映射到内置 lib 目录 */
function resolveSpec(src, base = '') {
  if (typeof src === 'string' && src === 'catvod') return path.join(LIB_DIR, 'catvod.js');
  if (typeof src === 'string' && src.startsWith('catvod:')) return src;
  if (typeof src === 'string' && src.startsWith('assets://')) {
    const name = src.slice('assets://'.length).replace(/^js\/lib\//, '');
    return path.join(LIB_DIR, name);
  }
  if (typeof src === 'string' && (src.startsWith('./') || src.startsWith('../'))) {
    if (base && /^https?:/.test(base)) {
      try { return new URL(src, base).toString(); } catch { return src; }
    }
    if (base) {
      const resolved = path.resolve(path.dirname(base), src);
      // 兄弟依赖不在缓存目录 → 按 basename 回退内置 lib（drpy-core-lite.min.js 等）
      try {
        if (!fs.existsSync(resolved)) {
          const name = path.basename(resolved);
          if (RELATIVE_LIB_FALLBACK.has(name)) {
            const libFile = path.join(LIB_DIR, name);
            if (fs.existsSync(libFile)) return libFile;
          }
        }
      } catch { /* 探测失败按原路径走 */ }
      return resolved;
    }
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
function esmToCjs(code, base = '') {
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
      (_m, pre, sp, src) => `${pre}${sp}try{__require(${JSON.stringify(resolveSpec(src, base))})}catch(e){console.error("[import fail]",${JSON.stringify(resolveSpec(src, base))},e&&e.message)}`);
    // 2) import X / {A as a} / * as X from "x";
    code = code.replace(PAT_FROM, (_m, pre, sp, clause, src) => {
      const resolved = resolveSpec(src, base);
      const spec = JSON.stringify(resolved);
      const tmp = `__i${n++}`;
      const out = [`let ${tmp}=null;`, `try{${tmp}=__require(${spec})}catch(e){console.error("[import fail]",${spec},e&&e.message)}`];
      // 相对 import 在本地 cache 驱动里很常见（api 是本地路径，base 是原始远程 URL）。
      // 这里仍按 **原始 specifier** 判断是否远程：只有显式 http(s) 的命名导入才走
      // 内置 模板.js/cheerio.min.js 兜底；`./drpy-core-lite.min.js` 缺失时不能拿
      // 结构不同的本地 模板.js 硬顶，否则会把“源依赖缺失”伪装成 js.replace 错误。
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
    // 2.5) export { A as a } from './x.js' → const __i=require('./x.js'); exports.a=__i.A;
    code = code.replace(/(^|[;{}\n])([ \t]*)export\s*\{([^}]+)\}\s*from\s*['"]([^'"]+)['"]\s*;?/g, (_m, pre, sp, items, src) => {
      const tmp = `__i${n++}`;
      const spec = JSON.stringify(resolveSpec(src, base));
      const assigns = items.split(',').map(s => s.trim()).filter(Boolean).map(it => {
        const [imported, exported] = it.split(/\s+as\s+/);
        return `exports.${(exported || imported).trim()}=${tmp}.${imported.trim()};`;
      }).join('');
      return `${pre}${sp}const ${tmp}=__require(${spec});${assigns}`;
    });
    // 3) export { A as a, B } → exports.a=A; exports.B=B;
    //    注意：新版 drpy-core-lite 的导出名单里有中文符号（如 `i as 模板`），
    //    旧正则只允许 [A-Za-z0-9_$,\s]，会把整条 export 原样留给 vm，
    //    报 "Unexpected token 'export'"，进而 模板=null、init 报 getMubans 错误。
    code = code.replace(/(^|[;{}\n])([ \t]*)export\s*\{([^}]+)\}\s*;?/g, (_m, pre, sp, items) =>
      `${pre}${sp}` + items.split(',').map(s => s.trim()).filter(Boolean).map(it => {
        const [local, exported] = it.includes(' as ') ? it.split(/\s+as\s+/) : [it, it];
        return `exports.${exported.trim()}=${local.trim()};`;
      }).join(''));
    // 3.5) export const {a, b: c} = expr; → const {..}=expr; exports.a=a; exports.c=b;
    code = code.replace(/(^|[;{}\n])([ \t]*)export\s+const\s*\{([^}]+)\}\s*=\s*([^;]+);?/g, (_m, pre, sp, items, expr) => {
      const names = items.split(',').map(s => s.trim()).filter(Boolean).map(it => {
        const [local, exported] = it.split(':');
        return [(local || '').trim(), (exported || local || '').trim()];
      }).filter(([local]) => local);
      const assigns = names.map(([local, exported]) => `exports.${exported}=${local};`).join('');
      return `${pre}${sp}const {${items}} = ${expr};${assigns}`;
    });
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

/**
 * 构造 FongMi `catvod:host` 的桌面桥。
 * 只实现探针会用到、且不依赖 Android 的部分；缺失能力返回明确错误，
 * 不返回 undefined 让源在 `host.xxx is not a function` 处崩溃。
 */
function createHost(siteKey, bridges) {
  const siteDir = bridges.__setupDir || safeSiteDir(siteKey);
  const rootCache = new PersistentCache(path.join(siteDir, 'net_cache.json'));
  const sessionCaches = new Map();
  const cacheFor = (netId) => {
    if (netId == null || netId === '') return rootCache;
    const id = Number(netId);
    if (!bridges.__sessionInfo || !bridges.__sessionInfo(id)) throw new Error('Network session is closed');
    if (!sessionCaches.has(id)) sessionCaches.set(id, new PersistentCache(null));
    return sessionCaches.get(id);
  };
  const tickets = new Map();
  let ticketSeq = 0;
  // 同一 cache key 并发 miss 时只允许一个 loader 跑，其余调用挂起等待结果。
  const inflightByStore = new WeakMap();
  const inflightFor = (store) => {
    let pending = inflightByStore.get(store);
    if (!pending) {
      pending = new Map();
      inflightByStore.set(store, pending);
    }
    return pending;
  };
  const streamTokens = new Map();
  let streamSeq = 0;
  const socketTokens = new Map();
  let socketSeq = 0;
  const local = bridges.__local;
  const fetchPromise = bridges.__fetch;
  const json = (value) => JSON.stringify(value);
  const parse = (value, fallback = {}) => {
    try { return value == null ? fallback : (typeof value === 'string' ? JSON.parse(value) : value); } catch { return fallback; }
  };
  const cacheCall = (key, optionsJson, id, loader, complete, background = false) => {
    const options = parse(optionsJson, {});
    const store = cacheFor(id);
    const now = Date.now();
    const ttl = Number(options.ttl) || 0;
    const staleEnabled = options.stale !== false;
    // 对齐 NetCache.cached：ttl=0 直接绕过缓存，不读也不写。
    const existing = ttl > 0 ? store.get(key) : null;
    if (existing && ttl > 0 && now - existing.ts <= ttl) {
      if (!background) Promise.resolve().then(() => complete(existing.value, null, null));
      return true;
    }
    if (existing && staleEnabled && !background) {
      Promise.resolve().then(() => complete(existing.value, null, null));
      // 返回旧值的同时启动后台刷新，避免下一次仍然读到过期值。
      cacheCall(key, optionsJson, id, loader, complete, true);
      return true;
    }
    // single-flight：同一 key 已有 loader 在跑时，只登记 waiter，不重复请求。
    const pending = inflightFor(store);
    const running = pending.get(key);
    if (running != null && tickets.has(running)) {
      tickets.get(running).waiters.push({ complete, background });
      return true;
    }
    if (running != null) pending.delete(key);
    const ticket = ++ticketSeq;
    tickets.set(ticket, {
      key, options, store, background,
      waiters: [{ complete, background }],
    });
    pending.set(key, ticket);
    Promise.resolve()
      .then(() => loader(ticket))
      .then((value) => cacheResolve(ticket, json(value), null), (error) => cacheResolve(ticket, null, { reason: String(error && error.message || error) }));
    return true;
  };
  const cacheResolve = (ticket, value, error) => {
    const entry = tickets.get(ticket);
    if (!entry) return null;
    tickets.delete(ticket);
    const pending = inflightFor(entry.store);
    if (pending.get(entry.key) === ticket) pending.delete(entry.key);
    const ttl = Number(entry.options.ttl) || 0;
    if (!error && ttl > 0) entry.store.set(entry.key, value, Boolean(entry.options.persist));
    const reason = error ? String(error.reason || error) : null;
    for (const waiter of entry.waiters) {
      if (waiter.background) continue;
      try { waiter.complete(error ? null : value, reason, null); } catch { /* 单个 waiter 失败不能拖垮其余 */ }
    }
    return null;
  };
  const host = {
    siteKey,
    attach(spider, actions) { this.__spider = spider; this.__dialogActions = actions; return null; },
    req: fetchPromise,
    sleep: (ms) => new Promise((resolve) => setTimeout(resolve, Math.max(0, Number(ms) || 0))),
    local(operation, key, value) {
      if (operation === 'get') {
        if (!local.has || !local.has('host', key)) return JSON.stringify({ found: false });
        const found = local.get('host', key);
        return JSON.stringify({ found: true, value: parse(found, found) });
      }
      if (operation === 'set') { local.set('host', key, typeof value === 'string' ? value : json(value)); return JSON.stringify({ error: '' }); }
      if (operation === 'delete') { local.delete('host', key); return JSON.stringify({ error: '' }); }
      return JSON.stringify({ error: 'invalid local operation' });
    },
    cached: cacheCall,
    cacheResolve,
    peek(key, id = null) {
      const entry = cacheFor(id).get(key);
      return JSON.stringify(entry ? { found: true, value: parse(entry.value, entry.value) } : { found: false });
    },
    clearCache(key, id = null) {
      const store = cacheFor(id);
      if (key == null) store.clear(true);
      else store.delete(key, true);
      return '';
    },
    proxyUrl(params = {}, useLocal = true) {
      const values = params && typeof params === 'object' ? params : {};
      const query = new URLSearchParams({ do: 'js', siteKey });
      for (const [k, v] of Object.entries(values)) {
        if (k === 'do' || k === 'siteKey') continue;
        if (typeof v === 'string') query.set(k, v);
      }
      return `${PROXY_BASE}/proxy?${query.toString()}`;
    },
    danmakuUrl(id) { return id ? `spider://${siteKey}/${id}` : ''; },
    emitDanmaku() { return null; },
    getUserAgent() { return DEFAULT_UA; },
    getCookie(url, id = null) { return bridges.__cookieHeader ? bridges.__cookieHeader(url, id) : ''; },
    setCookie(url, cookie, id = null) { return bridges.__setCookie ? bridges.__setCookie(url, cookie, id) : true; },
    session() { return bridges.__session ? bridges.__session() : 1; },
    closeSession(id) {
      const numeric = Number(id);
      if (!Number.isNaN(numeric)) sessionCaches.delete(numeric);
      return bridges.__closeSession ? bridges.__closeSession(id) : true;
    },
    async stream(url, options = {}) {
      // FongMi 的 stream 是下载句柄；桌面用 openStream 的 reader 等价实现。
      return this.openStream(url, options);
    },
    streamBody() { throw new RuntimeUnsupportedError('stream body is not supported by desktop probe'); },
    async openStream(url, options = {}) {
      // FongMi openStream 的桌面等价：保留 fetch 的 ReadableStream，不在 openStream
      // 阶段读取 body。read(size) 时按网络 chunk 累积到 size，EOF 返回 null。
      const res = await fetchPromise(url, { ...options, __stream: true });
      if (res.error) return { error: res.error };
      const token = ++streamSeq;
      const reader = res.response && res.response.body ? res.response.body.getReader() : null;
      streamTokens.set(token, {
        reader,
        queue: Buffer.alloc(0),
        closed: false,
        eof: !reader,
      });
      return { code: res.code, headers: res.headers, contentType: res.contentType, token };
    },
    async streamRead(token, size) {
      const stream = streamTokens.get(Number(token));
      if (!stream || stream.closed) throw new Error('Stream reader is closed');
      const limit = Number(size);
      if (!Number.isInteger(limit) || limit < 1 || limit > 1048576) throw new RangeError('Chunk size must be 1..1048576 bytes');
      if (stream.queue.length >= limit) {
        const out = stream.queue.subarray(0, limit);
        stream.queue = stream.queue.subarray(limit);
        return out.buffer.slice(out.byteOffset, out.byteOffset + out.byteLength);
      }
      const parts = stream.queue.length ? [stream.queue] : [];
      let total = stream.queue.length;
      stream.queue = Buffer.alloc(0);
      while (!stream.eof && total < limit) {
        let result;
        try {
          result = await stream.reader.read();
        } catch (error) {
          stream.closed = true;
          streamTokens.delete(Number(token));
          throw error;
        }
        if (result.done) {
          stream.eof = true;
          break;
        }
        const chunk = Buffer.from(result.value);
        if (!chunk.length) continue;
        const need = limit - total;
        if (chunk.length <= need) {
          parts.push(chunk);
          total += chunk.length;
        } else {
          parts.push(chunk.subarray(0, need));
          stream.queue = chunk.subarray(need);
          total = limit;
        }
      }
      if (!total) return null;
      const buf = Buffer.concat(parts, total);
      return buf.buffer.slice(buf.byteOffset, buf.byteOffset + buf.byteLength);
    },
    streamClose(token) {
      const id = Number(token);
      const stream = streamTokens.get(id);
      if (!stream) return false;
      stream.closed = true;
      streamTokens.delete(id);
      if (stream.reader) {
        try { stream.reader.cancel().catch(() => {}); } catch { /* ignore */ }
      }
      return true;
    },
    connect(url, options = {}, callback) {
      if (typeof callback !== 'function') throw new TypeError('Socket listener must be a function');
      const id = ++socketSeq;
      let ws;
      try {
        const protocols = options && (options.protocol || options.protocols);
        ws = protocols ? new WebSocket(String(url), protocols) : new WebSocket(String(url));
      } catch (error) {
        throw new Error(netErrorText(error));
      }
      ws.binaryType = 'arraybuffer';
      const state = { ws, closed: false, queue: [] };
      socketTokens.set(id, state);
      const emit = (event) => {
        try { callback(event); } catch (error) { process.stderr.write(`[socket] ${error && error.message || error}\n`); }
      };
      // net.js 的 callback 负责组装 (socket,event)，host 只回传事件对象。
      ws.onopen = () => {
        const pending = state.queue.splice(0);
        for (const item of pending) {
          try { ws.send(item); } catch { /* 打开后仍失败则交给 onerror */ }
        }
        emit({ type: 'open' });
      };
      ws.onmessage = (event) => {
        const binary = event.data instanceof ArrayBuffer;
        emit({ type: 'message', content: binary ? event.data : String(event.data ?? ''), binary });
      };
      ws.onerror = (event) => {
        emit({ type: 'error', content: String(event?.message || event?.error?.message || 'websocket error') });
      };
      ws.onclose = (event) => {
        state.closed = true;
        socketTokens.delete(id);
        emit({ type: 'close', content: String(event?.reason || ''), code: event?.code ?? 1000 });
      };
      return id;
    },
    socketSend(id, text, bytes) {
      const state = socketTokens.get(Number(id));
      if (!state || state.closed) return false;
      const data = bytes != null ? Buffer.from(bytes) : String(text ?? '');
      if (state.ws.readyState === WebSocket.CONNECTING) {
        state.queue.push(data);
        return true;
      }
      if (state.ws.readyState !== WebSocket.OPEN) return false;
      state.ws.send(data);
      return true;
    },
    socketClose(id, cancel = false) {
      const state = socketTokens.get(Number(id));
      if (!state) return false;
      state.closed = true;
      try {
        if (cancel && typeof state.ws.terminate === 'function') state.ws.terminate();
        else state.ws.close();
      } catch { /* ignore */ }
      socketTokens.delete(Number(id));
      return true;
    },
    async download(url, filePath, options, callback) {
      try {
        const r = await fetchPromise(url, Object.assign({ buffer: 3 }, options || {}));
        if (r.error) throw new Error(r.error);
        const data = Array.isArray(r.content) ? Buffer.from(r.content) : Buffer.from(String(r.content || ''));
        fs.mkdirSync(path.dirname(filePath), { recursive: true });
        fs.writeFileSync(filePath, data);
        if (typeof callback === 'function') callback(null);
        return null;
      } catch (e) {
        if (typeof callback === 'function') callback(String(e && e.message || e));
        return null;
      }
    },
    openWeb() { return false; },
    htmlQuery(html, rule) {
      try { return parseByRule(String(html || ''), rule, false); } catch { return ''; }
    },
    dialog() { throw new RuntimeUnsupportedError('dialog UI is not supported by desktop probe'); },
    dialogActions: { action() { return '{}'; }, release() { return true; } },
    ws(url, options = {}) {
      const self = this;
      return new Promise((resolve, reject) => {
        let id = null;
        let settled = false;
        const listeners = new Map();
        const fire = (type, event) => {
          const fn = listeners.get(type);
          if (typeof fn === 'function') {
            try { fn(event); } catch (error) { process.stderr.write(`[ws] ${error && error.message || error}\n`); }
          }
        };
        const socket = {
          send(data) {
            if (id == null) return false;
            if (typeof data === 'string') return self.socketSend(id, data, null);
            if (ArrayBuffer.isView(data)) return self.socketSend(id, null, data);
            if (data instanceof ArrayBuffer) return self.socketSend(id, null, data);
            throw new TypeError('send requires text or bytes');
          },
          close() { if (id != null) self.socketClose(id, false); },
          cancel() { if (id != null) self.socketClose(id, true); },
          on(type, fn) { listeners.set(String(type), fn); return socket; },
          addEventListener(type, fn) { listeners.set(String(type), fn); return socket; },
        };
        try {
          id = self.connect(url, options, (event) => {
            if (event.type === 'open') {
              settled = true;
              resolve(socket);
            } else if (event.type === 'error' && !settled) {
              settled = true;
              reject(new Error(event.content || 'websocket error'));
            }
            fire(event.type, event);
          });
        } catch (error) {
          reject(new Error(netErrorText(error)));
        }
      });
    },
    eval(source, options) {
      if (!this.__evalContext) throw new RuntimeUnsupportedError('nested JS eval context is unavailable');
      return vm.runInContext(String(source), this.__evalContext, { filename: 'host-eval.js' });
    },
    s2t(t) { return t; },
    t2s(t) { return t; },
    joinUrl(parent, child) { try { return new URL(child, parent).toString(); } catch { return child; } },
    md5X(t) { return crypto.createHash('md5').update(String(t), 'utf8').digest('hex'); },
    sha256X(t) { return crypto.createHash('sha256').update(String(t), 'utf8').digest('hex'); },
    randomX(n) { return crypto.randomBytes(Math.max(0, Math.min(1024, Number(n) || 0))).toString('base64url'); },
    aesX(mode, encrypt, input, inBase64, key, iv, outBase64) {
      try {
        // FongMi Crypto.aes 无论 128/192/256 都把 key 补齐/截断到 AES_BLOCK_SIZE=16，
        // 所以这里固定走 aes-128，不能按 mode 里的 "256" 选 aes-256 再喂 16 字节 key。
        const m = String(mode).toLowerCase();
        const algo = m.includes('ctr') ? 'aes-128-ctr' : m.includes('ecb') ? 'aes-128-ecb' : 'aes-128-cbc';
        const k = Buffer.from(String(key).padEnd(16, '\0').slice(0, 16), 'utf8');
        const i = Buffer.from(String(iv).padEnd(16, '\0').slice(0, 16), 'utf8');
        const data = inBase64 ? Buffer.from(String(input), 'base64') : Buffer.from(String(input), 'utf8');
        const dc = encrypt ? crypto.createCipheriv(algo, k, algo.endsWith('-ecb') ? null : i) : crypto.createDecipheriv(algo, k, algo.endsWith('-ecb') ? null : i);
        if (m.includes('nopadding')) dc.setAutoPadding(false);
        const out = Buffer.concat([dc.update(data), dc.final()]);
        return outBase64 ? out.toString('base64') : out.toString('utf8');
      } catch { return ''; }
    },
    desX(mode, encrypt, input, inBase64, key, iv, outBase64) {
      try {
        // FongMi Crypto.des 用 DESede（3DES），不是单 DES；key 统一整理成 24 字节。
        const raw = Buffer.from(String(key), 'utf8');
        let k;
        if (raw.length >= 24) k = raw.subarray(0, 24);
        else if (raw.length >= 16) k = Buffer.concat([raw.subarray(0, 16), raw.subarray(0, 8)]);
        else k = Buffer.concat([raw, raw, raw]).subarray(0, 24);
        const i = Buffer.from(String(iv).padEnd(8, '\0').slice(0, 8), 'utf8');
        const data = inBase64 ? Buffer.from(String(input), 'base64') : Buffer.from(String(input), 'utf8');
        const dc = encrypt ? crypto.createCipheriv('des-ede3-cbc', k, i) : crypto.createDecipheriv('des-ede3-cbc', k, i);
        const out = Buffer.concat([dc.update(data), dc.final()]);
        return outBase64 ? out.toString('base64') : out.toString('utf8');
      } catch { return ''; }
    },
    rsaX(mode, pub, encrypt, input, inBase64, key, outBase64) {
      return rsaXCompat(mode, pub, encrypt, input, inBase64, key, outBase64);
    },
    wasm: { load() { throw new RuntimeUnsupportedError('wasm is not supported by desktop probe'); } },
  };
  return host;
}

async function mapLimit(items, mapper, limit = 4) {
  const list = Array.isArray(items) ? items : [];
  const max = Math.max(1, Number(limit) || 1);
  const results = new Array(list.length);
  let index = 0;
  const worker = async () => {
    while (index < list.length) {
      const current = index++;
      results[current] = await mapper(list[current], current);
    }
  };
  await Promise.all(Array.from({ length: Math.min(max, list.length) }, worker));
  return results;
}

function makeNetGlobal(host, bridges) {
  return {
    req: bridges.__fetch,
    json: async (url, options = {}) => {
      const r = await bridges.__fetch(url, options);
      if (r.error) throw new Error(r.error);
      if (!(r.code >= 200 && r.code < 300)) throw new Error(`HTTP ${r.code}`);
      return JSON.parse(r.content);
    },
    local: bridges.__local,
    batch: async (requests, limit = 4) => mapLimit(requests || [], async (item) => bridges.__fetch(item.url, item.options || {}), limit),
    map: async (items, mapper, limit = 4) => mapLimit(items || [], mapper, limit),
    sleep: (ms) => host.sleep(ms),
    cached: (key, options, loader, id = null, background = false) => host.cached(key, JSON.stringify(options || {}), id, loader, () => {}, background),
    refresh: (key, options, loader, id = null) => host.cached(key, JSON.stringify(Object.assign({}, options || {}, { stale: false })), id, loader, () => {}, true),
    peek: (key, id = null) => JSON.parse(host.peek(key, id) || '{}'),
    clearCache: (key = null, id = null) => host.clearCache(key, id),
    session: () => host.session(),
    closeSession: (id) => host.closeSession(id),
    openStream: async (url, options = {}) => {
      const reply = await host.openStream(url, options);
      if (reply.error != null) throw new Error(String(reply.error));
      const token = reply.token;
      let pending = false, closed = false, eof = false;
      return Object.freeze({
        code: reply.code, headers: reply.headers, contentType: reply.contentType,
        async read(size = 65536) {
          if (!Number.isInteger(size) || size < 1 || size > 1048576) throw new RangeError('Chunk size must be 1..1048576 bytes');
          if (eof) return null;
          if (closed) throw new Error('Stream reader is closed');
          if (pending) throw new Error('Stream read already pending');
          pending = true;
          try {
            const chunk = await host.streamRead(token, size);
            if (closed) throw new Error('Stream reader is closed');
            if (chunk === null) { eof = true; return null; }
            return chunk;
          } catch (error) {
            closed = true;
            host.streamClose(token);
            throw error;
          } finally {
            pending = false;
          }
        },
        close() {
          if (closed || eof) return false;
          closed = true;
          return host.streamClose(token);
        }
      });
    },
    ws: (url, options = {}) => host.ws(url, options),
    connect: (url, options = {}, callback) => {
      if (typeof callback !== 'function') throw new TypeError('Socket listener must be a function');
      let closed = false;
      let ended = false;
      const socket = {
        send(data) {
          if (closed) return false;
          if (typeof data === 'string') return host.socketSend(id, data, null);
          if (ArrayBuffer.isView(data)) return host.socketSend(id, null, data);
          if (data instanceof ArrayBuffer) return host.socketSend(id, null, data);
          throw new TypeError('send requires text or bytes');
        },
        close() {
          if (closed) return;
          closed = true;
          host.socketClose(id, false);
        },
        cancel() {
          if (ended) return;
          closed = true;
          ended = true;
          host.socketClose(id, true);
        },
      };
      const id = host.connect(url, options, (event) => {
        if (event.type === 'close') closed = ended = true;
        if (event.binary && event.content instanceof ArrayBuffer) event.content = new Uint8Array(event.content);
        const result = callback(socket, event);
        if (result && typeof result.then === 'function') {
          Promise.resolve(result).catch((error) => {
            socket.cancel();
            process.stderr.write(`[connect] ${error && error.message || error}\n`);
          });
        }
      });
      return socket;
    },
    stream: (url, options = {}) => host.stream(url, options),
    streamBody: (source, options = {}) => host.streamBody(source, options),
    getCookie: (url, id = null) => host.getCookie(url, id),
    setCookie: (url, cookie, id = null) => host.setCookie(url, cookie, id),
    proxyUrl: (params, local) => host.proxyUrl(params, local),
    getUserAgent: () => host.getUserAgent(),
  };
}
function ensureEsmCatvodPackage() {
  const esmRoot = path.join(RUNTIME_CACHE_ROOT, 'esm');
  const pkgDir = path.join(esmRoot, 'node_modules', 'catvod');
  const marker = path.join(pkgDir, 'host.mjs');
  const libFiles = ['catvod.js', 'net.js', 'dialog.js'];
  const stamp = crypto.createHash('sha1')
    .update(libFiles.map((name) => {
      try {
        const file = path.join(LIB_DIR, name);
        const stat = fs.statSync(file);
        return `${name}:${stat.size}:${stat.mtimeMs}`;
      } catch { return `${name}:missing`; }
    }).join('|'))
    .digest('hex').slice(0, 16);
  if (fs.existsSync(marker)) {
    try {
      if (fs.readFileSync(marker, 'utf8').includes(`sd-lib-${stamp}`)) return esmRoot;
    } catch { /* rebuild */ }
  }
  fs.mkdirSync(pkgDir, { recursive: true });
  fs.cpSync(LIB_DIR, pkgDir, { recursive: true, force: true });
  const rewrite = (dir) => {
    for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
      const file = path.join(dir, entry.name);
      if (entry.isDirectory()) { rewrite(file); continue; }
      if (!entry.name.endsWith('.js')) continue;
      const src = fs.readFileSync(file, 'utf8');
      const next = src.replace(/from\s+['"]catvod:host['"]/g, "from './host.mjs'");
      if (next !== src) fs.writeFileSync(file, next, 'utf8');
    }
  };
  rewrite(pkgDir);
  fs.writeFileSync(marker, `export default globalThis.__SD_HOST__; // sd-lib-${stamp}\n`, 'utf8');
  fs.writeFileSync(path.join(pkgDir, 'package.json'), JSON.stringify({
    name: 'catvod', version: '0.0.0', private: true, type: 'module', main: 'catvod.js',
  }), 'utf8');
  return esmRoot;
}

function copyEsmDeps(srcDir, workDir) {
  if (!srcDir || !fs.existsSync(srcDir)) return;
  // 只复制源文件同级的 .js/.mjs，避免本地源位于 Temp/Download 等大目录时递归复制整个目录。
  // 现代源依赖多在同级；不在同级的相对依赖会回退到 vm 路径。
  for (const entry of fs.readdirSync(srcDir, { withFileTypes: true })) {
    if (!entry.isFile()) continue;
    if (!entry.name.endsWith('.js') && !entry.name.endsWith('.mjs')) continue;
    const src = path.join(srcDir, entry.name);
    try {
      if (fs.statSync(src).size > 2 * 1024 * 1024) continue;
      fs.copyFileSync(src, path.join(workDir, entry.name));
    } catch { /* ignore */ }
  }
}

/**
 * 真 ESM 路径：只处理明确 `import ... from 'catvod'` + `export default` 的现代源。
 * 旧的 vm + esmToCjs 仍作为兜底，drpy/__jsEvalReturn 不进入这里。
 */
async function tryLoadModernEsm(code, api, host, siteKey) {
  if (!code.includes('catvod') || !/export\s+(default|class|function)/.test(code)) return null;
  const specs = collectImportSpecs(code);
  if (!specs.includes('catvod')) return null;
  if (!specs.every((s) => s === 'catvod' || !s.startsWith('.'))) {
    // 远程源的相对 import 没有本地文件可复制，交给 vm 路径处理。
    if (/^https?:/i.test(api)) return null;
  }
  try {
    const esmRoot = ensureEsmCatvodPackage();
    const workDir = path.join(
      esmRoot, 'work',
      crypto.createHash('sha1').update(String(siteKey) + '|' + String(api)).digest('hex').slice(0, 16),
    );
    fs.mkdirSync(workDir, { recursive: true });
    fs.writeFileSync(path.join(workDir, 'package.json'), '{"type":"module"}', 'utf8');
    copyEsmDeps(/^https?:/i.test(api) ? null : path.dirname(api), workDir);
    const entry = path.join(workDir, 'entry.mjs');
    fs.writeFileSync(entry, code, 'utf8');
    globalThis.__SD_HOST__ = host;
    const mod = await import(pathToFileURL(entry).href + '?t=' + Date.now());
    if (mod.__jsEvalReturn && typeof mod.__jsEvalReturn === 'function') {
      isCat = true;
      SPIDER = mod.__jsEvalReturn();
      return { style: 'esm-cat' };
    }
    if (mod.__JS_SPIDER__ && (typeof mod.__JS_SPIDER__ === 'object' || typeof mod.__JS_SPIDER__ === 'function')) {
      SPIDER = mod.__JS_SPIDER__;
      return { style: 'esm-global' };
    }
    if (mod.default) {
      MODERN = typeof mod.default === 'function' && /^class\s/.test(Function.prototype.toString.call(mod.default));
      SPIDER = typeof mod.default === 'function'
        ? (MODERN ? new mod.default() : mod.default())
        : mod.default;
      return { style: 'esm-default' };
    }
    return null;
  } catch (e) {
    process.stderr.write('[esm fallback] ' + (e && e.message ? e.message : e) + '\n');
    return null;
  }
}

/**
 * 判断 api 自身是否就是一个 drpy 规则文件（var rule = {...}）。
 * 这类源没有 init/home 等出口，不能当普通 spider 执行；
 * 必须把原始规则源码交给 drpy2 引擎，在引擎作用域里 eval，才能和 FongMi 对齐。
 * 真正的 drpy2.min.js 带 export default / module.exports，会被这里排除。
 */
function looksLikeDrpyRuleSource(code) {
  if (!code || typeof code !== 'string') return false;
  const text = code.replace(/^\uFEFF/, '');
  const hasRule = /(?:^|[;{}\n])\s*(?:(?:var|let|const)\s+)?rule\s*=\s*\{/.test(text);
  if (!hasRule) return false;
  const hasSpiderEntry = /__jsEvalReturn|__JS_SPIDER__|export\s+default|module\.exports|exports\s*\.\s*[A-Za-z_$][\w$]*\s*=|function\s+init\s*\(/.test(text);
  return !hasSpiderEntry;
}

async function loadSpider(api, siteKey, extRaw, apiBase = '') {
  SITE_KEY = siteKey; API = api; MODERN = false; SPIDER = null;
  let code = await fetchSource(api);
  isCat = code.includes('__jsEvalReturn');
  const rawCode = code;
  // api 可能是本地 cache 路径；驱动里的 import "./drpy-core-lite.min.js"
  // 必须按原始远程 URL 解析，否则会被误判成同目录本地文件而 import 失败。
  const codeBase = apiBase || api;

  // drpy 规则源直载：不在主沙箱里预执行 var rule，否则规则函数会落在错误的作用域。
  // 交给 drpy2.init(规则源码)，由引擎自己 eval(替换 var rule)，与 FongMi 完全同序。
  if (looksLikeDrpyRuleSource(rawCode)) {
    try {
      const eng = loadLib('drpy2.js');
      const drpy = eng && (eng.default || eng);
      if (drpy && typeof drpy.init === 'function') {
        SPIDER = drpy;
        return { style: 'drpy-rule', ruleCode: rawCode.replace(/^\uFEFF/, '') };
      }
    } catch (e) {
      process.stderr.write('[drpy rule load fail] ' + (e && e.message ? e.message : e) + '\n');
    }
  }

  code = hardenEvalCalls(code);
  code = esmToCjs(code, codeBase);
  assertNoEsmSyntax(code, path.basename(api));
  if (process.env.SD_DEBUG_ESM) {
    try { fs.writeFileSync(path.join(process.env.SD_DEBUG_ESM, 'src-' + path.basename(api) + '.cjs'), code, 'utf8'); } catch { /* ignore */ }
  }
  const bridges = makeBridges(siteKey);
  const host = createHost(siteKey, bridges);
  SD_HOST = host;
  const netGlobal = makeNetGlobal(host, bridges);
  SD_NET = netGlobal;

  // 现代源优先走真 ESM；失败再回退到 vm/esmToCjs。drpy/`__jsEvalReturn` 不会命中这里。
  const esmInfo = await tryLoadModernEsm(rawCode, api, host, siteKey);
  if (esmInfo) return esmInfo;

  const ctx = vm.createContext({
    ...bridges,
    __CATVOD_HOST__: host,
    net: netGlobal,
    host,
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
  host.__evalContext = ctx;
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
  // 注意必须扫**原始源码**：esmToCjs 之后 import 已经被改写成 __require("https://...")，
  // collectImportSpecs 就扫不到 specifier，drpy2 的 模板 会落到本地 percent-encoded
  // basename（%E6%A8%A1%E6%9D%BF.js）找不到，最终拿 stub，init 报
  // "模板.getMubans is not a function"。
  const remoteSrc = new Map();
  const remoteMods = new Map();
  await preloadRemotes(rawCode, remoteSrc, 3, codeBase);
  if (process.env.SD_DEBUG_REMOTE) {
    process.stderr.write('[remote preload] base=' + codeBase + ' keys=' + JSON.stringify([...remoteSrc.keys()]) + '\n');
  }
  const requireShim = (name) => {
    if (name === 'catvod:host') return host;
    if (name === 'catvod') name = path.join(LIB_DIR, 'catvod.js');
    if (remoteSrc.has(name)) {
      if (!remoteMods.has(name)) {
        try {
          let rc = esmToCjs(remoteSrc.get(name), name);
          assertNoEsmSyntax(rc, 'remote:' + name);
          const m = { exports: {} };
          const wrapRemote = vm.runInContext(`(function(exports, __require, module){\n${rc}\n})`, ctx, { filename: 'remote-' + remoteMods.size + '.js' });
          wrapRemote(m.exports, requireShim, m);
          remoteMods.set(name, m.exports);
        } catch (e) {
          process.stderr.write('[remote mod fail] ' + name + ' :: ' + (e && e.message ? e.message : e) + '\n');
          throw e;
        }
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
  // drpy 驱动的规则代码用直白 eval 执行，重复执行同一段规则时会撞上
  // "Identifier 'x' has already been declared"（quickjs 下宽容、V8 下严格）。
  // 这里把驱动里的 eval( 换成 __sdEval：失败时把 let/const 退化成 var 再跑一次，
  // 既保留直白 eval 的调用方作用域语义，又能兼容这类规则。
  const evalPrologue = 'const __sdEval=(thunk)=>{try{return thunk()}catch(e){throw e}};';
  const wrapped = `(function(exports, __require, module, __filename, __dirname, __siteKey, __ext){\n${evalPrologue}\n${code}\n;(function(){ try { if (typeof __JS_SPIDER__ !== 'undefined') { globalThis.__JS_SPIDER__ = __JS_SPIDER__; exports.__JS_SPIDER__ = __JS_SPIDER__; } } catch(e) {} try { if (typeof __jsEvalReturn === 'function') exports.__jsEvalReturn = __jsEvalReturn; } catch(e) {} })();\n})`;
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
    MODERN = typeof mod.default === 'function' && /^class\s/.test(Function.prototype.toString.call(mod.default));
    SPIDER = typeof mod.default === 'function'
      ? (MODERN ? new mod.default() : mod.default())
      : mod.default;
    return { style: 'default' };
  }
  // 兜底：源可能直接把方法挂 globalThis 或只挂到 exports（drpy 常见 exports.home = ...）
  if (typeof ctx.home === 'function') { SPIDER = ctx; return { style: 'global' }; }
  const FN_NAMES = ['init', 'home', 'homeVod', 'category', 'detail', 'search', 'play', 'destroy'];
  const modHit = FN_NAMES.filter(k => typeof mod[k] === 'function');
  if (modHit.length) { SPIDER = mod; return { style: 'exports' }; }
  const ctxHit = FN_NAMES.filter(k => typeof ctx[k] === 'function');
  if (ctxHit.length) { SPIDER = ctx; return { style: 'global' }; }
  throw new Error('未找到源出口（__jsEvalReturn / __JS_SPIDER__ / export default / exports 方法 / global 方法）');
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
  const base = (() => {
    let b = path.basename(name).replace(/\.(js|mjs)$/, '');
    // drpy2 远程 import 常是 percent-encoded（.../%E6%A8%A1%E6%9D%BF.js）；
    // 预取失败时按 basename 回退内置 lib，要先解码成 模板.js，否则找不到本地兜底。
    try { b = decodeURIComponent(b).replace(/\.(js|mjs)$/, ''); } catch { /* ignore */ }
    return b;
  })();
  const localFile = fs.existsSync(name) ? name : path.join(LIB_DIR, base + '.js');
  if (fs.existsSync(localFile)) {
    // 内置库同样是 ESM（export default / export{...}），统一走 esmToCjs 转成 CJS
    let code = esmToCjs(fs.readFileSync(localFile, 'utf8'), localFile);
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
    wrap(holder.exports, holder.module, (n) => {
      if (n === 'catvod:host') return SD_HOST;
      if (n === 'catvod') return loadLib('catvod.js');
      try { return loadLib(n); } catch { return {}; }
    });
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
/**
 * FongMi 的 Json.valid() 用 new JSONObject(text)，只接受 JSON 对象。
 * 这里必须保持一致：数组/null/布尔/数字都保持原字符串，不能当配置对象传给 init。
 */
function parseExtObject(extRaw) {
  if (typeof extRaw !== 'string') return null;
  const text = extRaw.trim();
  if (!text.startsWith('{') || !text.endsWith('}')) return null;
  try {
    const value = JSON.parse(text);
    return value && typeof value === 'object' && !Array.isArray(value) ? value : null;
  } catch {
    return null;
  }
}

function prepareExt(extRaw) {
  if (MODERN) return extRaw;  // FongMi 现代 Spider：init 收到原始 ext 字符串
  const obj = parseExtObject(extRaw);
  if (isCat) {
    // FongMi 旧版：cat 源 init 收 {stype:3, skey, ext}，ext 仅在 JSON 对象时解析
    return { stype: 3, skey: SITE_KEY, ext: obj ?? extRaw };
  }
  return obj ?? extRaw;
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
  const ALIAS = {
    home: 'homeContent', homeVod: 'homeVideoContent', category: 'categoryContent',
    detail: 'detailContent', search: 'searchContent', play: 'playerContent',
    live: 'liveContent', isVideo: 'isVideoFormat', manualCheck: 'manualVideoCheck',
  };
  const impl = (SPIDER && typeof SPIDER[fn] === 'function')
    ? fn
    : (ALIAS[fn] && SPIDER && typeof SPIDER[ALIAS[fn]] === 'function' ? ALIAS[fn] : fn);
  // pipeline 的 JS 分支统一传 [[vid]]，因为现代源 detailContent(ids) 需要 List。
  // 但 FongMi 旧式 Spider.detailContent 实际是 call("detail", ids.get(0))，
  // drpy2/drpy 的 detail(vod_url) 也按**单字符串**处理（会直接 split('$')/indexOf）。
  // 旧式源如果收到 [vid]，会报 "vod_url.indexOf is not a function" 或空详情。
  // 只在真正命中旧式 detail() 时解包，detailContent 形态保持 List 语义。
  if (fn === 'detail' && impl === 'detail' && args.length === 1
      && Array.isArray(args[0]) && args[0].length === 1) {
    args = [args[0][0]];
  }
  if (!SPIDER || typeof SPIDER[impl] !== 'function') return { raw: '', ms: 0, err: `源未实现 ${fn}()` };
  const t0 = Date.now();
  const normalize = (v) => {
    if (MODERN) {
      if (fn === 'isVideo' || fn === 'manualCheck') {
        if (typeof v !== 'boolean') throw new TypeError(`${fn} 必须返回布尔值`);
      } else if (fn === 'live') {
        if (v !== null && typeof v !== 'string' && typeof v !== 'object') throw new TypeError('liveContent 必须返回字符串、对象或数组');
      } else if (fn !== 'destroy' && fn !== 'sniffer' && fn !== 'proxy') {
        if (!v || typeof v !== 'object') throw new TypeError(`${fn} 必须返回对象或数组`);
      }
    }
    return typeof v === 'string' ? v : JSON.stringify(v);
  };
  try {
    const out = SPIDER[impl](...args);
    // Promise 形态（普通源异步）——在 async handle 里等待
    if (out && typeof out.then === 'function') {
      return out.then(v => ({
        raw: normalize(v),
        ms: Date.now() - t0, err: null,
      })).catch(e => ({ raw: '', ms: Date.now() - t0, err: errText(e) }));
    }
    return { raw: normalize(out), ms: Date.now() - t0, err: null };
  } catch (e) {
    return { raw: '', ms: Date.now() - t0, err: errText(e) };
  }
}

function createEvalContext(siteKey, options = {}) {
  const bridges = makeBridges(siteKey);
  const host = createHost(siteKey, bridges);
  const netGlobal = makeNetGlobal(host, bridges);
  const ctx = vm.createContext({
    ...bridges,
    __CATVOD_HOST__: host,
    net: netGlobal,
    host,
    __evalOptions: options,
    console: { log: (...a) => process.stderr.write("[eval] " + a.map(x => typeof x === "string" ? x : JSON.stringify(x)).join(" ") + "\n"), error: (...a) => process.stderr.write("[eval:err] " + a.map(String).join(" ") + "\n"), warn: () => {}, info: () => {} },
    globalThis: {},
    Buffer, URL, URLSearchParams, TextEncoder, TextDecoder, fetch,
    setTimeout, clearTimeout,
  });
  ctx.globalThis = ctx;
  host.__evalContext = ctx;
  for (const lib of ['crypto-js.js', 'gbk.js']) {
    try {
      const m = loadLib(lib);
      if (lib === 'crypto-js.js') ctx.CryptoJS = m && (m.default || m);
      else ctx.gbkTool = m && (m.gbkTool || m.default || m);
    } catch { /* optional */ }
  }
  return { ctx, host };
}

async function handle(req) {
  if (req.method === 'eval') {
    const { source, options } = req.params || {};
    const siteKey = req.params?.siteKey || SITE_KEY || '';
    try {
      const { ctx } = createEvalContext(siteKey, options || {});
      let value = vm.runInContext(String(source || ''), ctx, { filename: 'eval.js', timeout: 15000 });
      if (value && typeof value.then === 'function') value = await value;
      let raw;
      if (value === undefined) raw = 'null';
      else raw = JSON.stringify(value);
      return { id: req.id, result: { raw, ok: true } };
    } catch (e) {
      return { id: req.id, result: { raw: 'null', ok: false, err: errText(e) } };
    }
  }
  if (req.method === 'init') {
    const { api, siteKey, ext } = req.params;
    try {
      const info = await loadSpider(api, siteKey, ext ?? '', req.params.apiBase || '');
      if (SPIDER) {
        try { if (!SPIDER.siteKey) SPIDER.siteKey = siteKey; } catch { /* ignore */ }
        try { if (!SPIDER.net && SD_NET) SPIDER.net = SD_NET; } catch { /* ignore */ }
        try { if (!SPIDER.local && SD_NET) SPIDER.local = SD_NET.local; } catch { /* ignore */ }
        try { if (!SPIDER.js && SD_NET) SPIDER.js = { eval: () => { throw new Error('nested JS eval is not supported by desktop probe'); } }; } catch { /* ignore */ }
      }
      // quickjs Spider.init → call("init", getExt(ext))；源 init 多为 async（内部 await req）
      if (info.style === 'drpy-rule') {
        // 规则源码交给 drpy2 引擎，由引擎在自身作用域内 eval(替换 var rule)
        if (!info.ruleCode) throw new Error('drpy rule 源缺少规则源码');
        await SPIDER.init(info.ruleCode);
      } else if (SPIDER && typeof SPIDER.init === 'function') {
        await SPIDER.init(prepareExt(ext ?? ''));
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
    if (fn === 'detail' && !MODERN && args.length === 1 && Array.isArray(args[0]) && args[0].length === 1 && Array.isArray(args[0][0])) {
      // 现代 Spider 走 [[id]]；旧式 cat/drpy 走 [id]
      args = args[0];
    }
    const r = await callFn(fn, args);
    return { id: req.id, result: r };
  }
  if (req.method === 'destroy') {
    let timer = null;
    try {
      if (SPIDER && typeof SPIDER.destroy === 'function') {
        const done = Promise.resolve().then(() => SPIDER.destroy());
        const timeout = new Promise((_, reject) => {
          timer = setTimeout(() => reject(new Error('RuntimeTimeout: destroy >5000ms')), 5000);
        });
        await Promise.race([done, timeout]);
      }
    } catch { /* FongMi 同样吞掉 destroy 异常；超时后由进程退出兜底 */ }
    finally { if (timer) clearTimeout(timer); }
    SPIDER = null;
    return { id: req.id, result: { ok: true } };
  }
  return { id: req.id, error: `未知 method: ${req.method}` };
}

// stdin 行协议：保持进程存活，供同一站点的 init 状态、cookie、local 跨调用复用。
const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
let chain = Promise.resolve();
rl.on('line', (line) => {
  if (!line.trim()) return;
  let req;
  try { req = JSON.parse(line); } catch { return; }
  chain = chain.then(async () => {
    try {
      const resp = await handle(req);
      process.stdout.write(JSON.stringify(resp) + '\n');
    } catch (e) {
      process.stdout.write(JSON.stringify({
        id: req.id,
        error: `runner异常: ${e && e.name ? e.name : 'Error'}: ${e && e.message ? e.message : e}`,
      }) + '\n');
    }
  }).catch((e) => {
    process.stderr.write(String(e && e.stack || e) + '\n');
  });
});
rl.on('close', () => {
  chain.finally(() => process.exit(0));
});
process.on('uncaughtException', (e) => {
  process.stderr.write('uncaughtException: ' + String(e && e.stack || e) + '\n');
  process.exit(1);
});
process.on('unhandledRejection', (e) => {
  process.stderr.write('unhandledRejection: ' + String(e && (e.stack || e) || e) + '\n');
});
