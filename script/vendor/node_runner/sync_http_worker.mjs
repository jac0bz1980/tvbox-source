/**
 * sync_http_worker.mjs —— 常驻同步 HTTP sidecar
 *
 * 背景：drpy 的 `req()` 是同步语义，主线程必须阻塞等待结果。
 * 旧实现每次请求 `spawnSync(node -e …)`，实测单次纯开销 ≈ 0.45s（起进程 + 新建 TLS），
 * 一个详情页 2~3 个请求就会吃掉 1~2s，慢站直接撞 30s 超时。
 *
 * 现在：worker 常驻，主线程用 Atomics.wait 阻塞，worker 侧跑 fetch（undici 连接池复用 keep-alive）。
 * 协议（共享内存）：
 *   ctrl[0] 状态：0=空闲 1=请求就绪 2=响应就绪 3=worker 侧超时/异常
 *   ctrl[1] 请求字节数   ctrl[2] 响应字节数   ctrl[3] 序号
 *   reqSab / respSab 分别为请求/响应 JSON 的字节缓冲区
 */
import { workerData } from 'node:worker_threads';

const ctrl = new Int32Array(workerData.sab);
const reqBuf = new Uint8Array(workerData.reqSab);
const respBuf = new Uint8Array(workerData.respSab);

const ERR = (message, status = 500) => ({ ok: false, status, code: status, headers: {}, content: '', error: String(message) });

async function doFetch(p) {
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), Math.max(500, Number(p.timeout) || 10000));
  try {
    const res = await fetch(p.url, {
      method: p.method || 'GET',
      headers: p.headers || {},
      body: p.method && p.method !== 'GET' && p.method !== 'HEAD' ? p.body : undefined,
      signal: ctl.signal,
      redirect: p.redirect ? 'follow' : 'manual',
    });
    const buf = Buffer.from(await res.arrayBuffer());
    let content;
    if (p.buffer === 2) content = buf.toString('base64');
    else if (p.buffer === 1 || p.buffer === 3) content = Array.from(buf);
    else content = buf.toString(p.charset || 'utf8');
    const headers = {};
    res.headers.forEach((v, k) => { headers[k] = v; });
    return { ok: res.ok, status: res.status, code: res.status, headers, content };
  } catch (e) {
    return ERR((e && e.message) || e);
  } finally {
    clearTimeout(timer);
  }
}

function reply(obj) {
  const bytes = Buffer.from(JSON.stringify(obj), 'utf8');
  const n = Math.min(bytes.length, respBuf.length);
  respBuf.set(bytes.subarray(0, n));
  Atomics.store(ctrl, 2, n);
  Atomics.store(ctrl, 0, 2);
  Atomics.notify(ctrl, 0);
}

// 状态机：0=空闲（worker 可睡） 1=请求就绪 2=响应就绪（等主线程读走并复位 0）
while (true) {
  // 上一轮响应还没被主线程取走时，先睡在 2 上，避免忙等。
  let state = Atomics.load(ctrl, 0);
  if (state === 2) {
    Atomics.wait(ctrl, 0, 2, 50);
    continue;
  }
  if (state !== 1) {
    Atomics.wait(ctrl, 0, 0, 200);
    continue;
  }
  let payload;
  try {
    const len = Atomics.load(ctrl, 1);
    payload = JSON.parse(Buffer.from(reqBuf.buffer, 0, len).toString('utf8'));
  } catch (e) {
    reply(ERR('bad request payload: ' + e.message));
    continue;
  }
  if (payload.kind === 'ping') {
    reply({ ok: true, status: 200, code: 200, headers: {}, content: 'pong' });
    continue;
  }
  reply(await doFetch(payload));
}
