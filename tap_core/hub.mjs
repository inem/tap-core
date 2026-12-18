// Generic volatile request/result transport. No Actions/Needs/Flows or journal.
import { closeSync, constants, existsSync, fstatSync, mkdirSync, openSync, readFileSync, readSync, realpathSync, statSync, writeFileSync } from 'node:fs';
import { appendFile, writeFile } from 'node:fs/promises';
import { homedir } from 'node:os';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { timingSafeEqual } from 'node:crypto';
import { LiveCaptureFeed, MAX_LIVE_BYTES } from './live-capture.mjs';
const root = process.argv[2];
const profile = JSON.parse(readFileSync(join(root, 'profile.json'), 'utf8'));
let effective = null;
try { effective = JSON.parse(readFileSync(join(root, 'state/effective-runtime.json'), 'utf8')); } catch {}
const bridge = effective?.bridge ?? profile.bridge;
const components = effective?.components ?? profile.components;
const pythonBin = components.python === '/usr/bin/python3'
  ? (process.env.TAP_PYTHON || (existsSync('/Applications/Xcode.app/Contents/Developer/usr/bin/python3')
      ? '/Applications/Xcode.app/Contents/Developer/usr/bin/python3'
      : components.python))
  : components.python;
const secret = readFileSync(join(root, 'state/component-token'), 'utf8').trim();
const pageToken = readFileSync(join(root, 'state/bridge-token'), 'utf8').trim();
const here = dirname(fileURLToPath(import.meta.url));
const VERSION = 'tap.bridge/v1';
const MAX_REQUEST_BYTES = 5 * 1024 * 1024;
const MAX_RESULT_BYTES = 5 * 1024 * 1024;
const MAX_SIGNALS_FILE_BYTES = 5 * 1024 * 1024;
const peers = new Set();
const pages = new Map(), commands = new Map();
const liveCapture = new LiveCaptureFeed();
const signalsFile = join(root, 'data/signals.jsonl');
const signalSubscribers = new Set();
const recentSignals = [];
let signalsBytes = 0;
try {
  const st = statSync(signalsFile);
  signalsBytes = st.size;
  if (st.size > 0) {
    const tailLen = Math.min(st.size, 65536);
    const fd = openSync(signalsFile, 'r');
    try {
      const buf = Buffer.allocUnsafe(tailLen);
      const bytesRead = readSync(fd, buf, 0, tailLen, st.size - tailLen);
      let text = buf.subarray(0, bytesRead).toString('utf8');
      if (st.size > tailLen) {
        const nl = text.indexOf('\n');
        text = nl >= 0 ? text.slice(nl + 1) : '';
      }
      for (const line of text.trim().split('\n')) {
        if (!line) continue;
        try { recentSignals.push(JSON.parse(line)); } catch {}
      }
      if (recentSignals.length > 50) recentSignals.splice(0, recentSignals.length - 50);
    } finally {
      closeSync(fd);
    }
  }
} catch {}
function recordSignal(ws, name, payload) {
  const record = {
    version: VERSION,
    ts: Date.now() / 1000,
    page: ws.data.page,
    origin: ws.data.origin,
    signal: name,
    payload: payload ?? null
  };
  recentSignals.push(record);
  if (recentSignals.length > 50) recentSignals.shift();
  const line = JSON.stringify(record) + '\n';
  signalsBytes += Buffer.byteLength(line);
  if (signalsBytes > MAX_SIGNALS_FILE_BYTES) {
    const compact = recentSignals.map(r => JSON.stringify(r) + '\n').join('');
    signalsBytes = Buffer.byteLength(compact);
    writeFile(signalsFile, compact).catch(() => {});
  } else {
    appendFile(signalsFile, line).catch(() => {});
  }
  for (const sub of signalSubscribers) {
    try { sub(record); } catch {}
  }
}
let active = 0;
let planRevision = null;
const equal = (a, b) => typeof a === 'string' && Buffer.byteLength(a) === Buffer.byteLength(b) && timingSafeEqual(Buffer.from(a), Buffer.from(b));
const originAllowed = (origin, origins) => Array.isArray(origins) && (origins.includes('*') || origins.includes(origin));
function liveBridge() {
  try {
    const value = JSON.parse(readFileSync(join(root, 'state/effective-runtime.json'), 'utf8'))?.bridge;
    const saved = JSON.parse(readFileSync(join(root, 'profile.json'), 'utf8'))?.bridge;
    if (value && typeof value.enabled === 'boolean' && Array.isArray(value.allow_origins) && Array.isArray(value.exclude_origins))
      return {...value, exclude_origins:Array.isArray(saved?.exclude_origins) ? saved.exclude_origins : value.exclude_origins};
  } catch {}
  return bridge;
}
const sitesRoot = existsSync(join(root, 'sites')) ? join(root, 'sites') : (existsSync('/Users/inem/Code/tap-sites') ? '/Users/inem/Code/tap-sites' : null);
function originSiteFolders(origin) {
  if (!sitesRoot || typeof origin !== 'string') return [];
  try {
    const u = new URL(origin);
    const hostPort = u.port ? `${u.hostname}:${u.port}` : u.hostname;
    const bare = u.hostname.replace(/^www\./, '');
    const names = [...new Set([hostPort, bare, '_all'])];
    return names.map(n => join(sitesRoot, n)).filter(p => { try { return statSync(p).isDirectory(); } catch { return false; } });
  } catch { return []; }
}
const allowed = origin => {
  const current = liveBridge();
  if (!current.enabled || current.exclude_origins.includes(origin)) return false;
  if (originAllowed(origin, current.allow_origins)) return true;
  return originSiteFolders(origin).some(p => !p.endsWith('/_all'));
};
const encode = value => JSON.stringify(value);
const fail = (code, message) => ({ok: false, error: {code, message, completion: 'unknown'}});
// A handler may finish with a non-zero process status after it has already
// produced a typed, user-actionable error. Keep only small operational fields;
// never forward stderr or arbitrary handler payloads to the page.
function handlerFailure(result) {
  if (!result || typeof result !== 'object' || result.ok !== false
      || typeof result.error?.code !== 'string' || typeof result.error?.message !== 'string') return null;
  const error = {code: result.error.code.slice(0, 64), message: result.error.message.slice(0, 1024), completion: 'unknown'};
  const details = result.error.details;
  if (details && typeof details === 'object' && !Array.isArray(details)) {
    const safe = {};
    for (const key of ['phase', 'timeout_ms', 'exit_code']) {
      const value = details[key];
      if ((typeof value === 'string' && value.length <= 128) || Number.isSafeInteger(value)) safe[key] = value;
    }
    if (Object.keys(safe).length) error.details = safe;
  }
  return {ok: false, error};
}
function send(ws, value) { if (!ws.data.closed) ws.send(encode({version: VERSION, session: ws.data.session, ...value})); }
function controllerAllowed(request) { return equal(request.headers.get('authorization'), 'Bearer ' + secret); }
function publicPage(ws) { return {page:ws.data.page, origin:ws.data.origin, connected:true}; }
async function controller(request, url) {
  if (!controllerAllowed(request)) return new Response('Denied', {status:403});
  if (url.pathname === '/v1/capture/live') {
    if (request.method === 'GET') {
      if (request.headers.get('accept') !== 'text/event-stream') return Response.json(liveCapture.health());
      return liveCapture.subscribe(request.headers.get('last-event-id'));
    }
    if (request.method === 'POST') {
      try {
        const value = JSON.parse(await bounded(request.body, MAX_LIVE_BYTES));
        const sequence = liveCapture.publish(value);
        return Response.json({ok:true,cursor:liveCapture.cursor(sequence)}, {status:202});
      } catch { return Response.json({ok:false,error:{code:'invalid_observation'}},{status:400}); }
    }
    return new Response('Method not allowed', {status:405});
  }
  if (request.method === 'GET' && url.pathname === '/v1/pages')
    return Response.json({version:VERSION, pages:[...pages.values()].map(publicPage)});
  if (request.method === 'GET' && url.pathname === '/v1/signals') {
    if (request.headers.get('accept') === 'text/event-stream') {
      let sub;
      const stream = new ReadableStream({
        start(ctrl) {
          sub = (record) => {
            try { ctrl.enqueue(new TextEncoder().encode(`data: ${JSON.stringify(record)}\n\n`)); } catch {}
          };
          signalSubscribers.add(sub);
        },
        cancel() {
          if (sub) signalSubscribers.delete(sub);
        }
      });
      return new Response(stream, {
        headers: {
          'Content-Type': 'text/event-stream',
          'Cache-Control': 'no-cache',
          'Connection': 'keep-alive'
        }
      });
    }
    return Response.json({version:VERSION, signals:recentSignals});
  }
  const match = url.pathname.match(/^\/v1\/pages\/([^/]+)\/commands$/);
  if (request.method !== 'POST' || !match) return new Response('Not found', {status:404});
  const ws = pages.get(decodeURIComponent(match[1]));
  if (!ws || ws.data.closed) return Response.json({ok:false,error:{code:'page_not_found'}},{status:404});
  if (commands.size >= 8 || [...commands.values()].filter(command => command.ws === ws).length >= 4)
    return Response.json({ok:false,error:{code:'busy'}},{status:503});
  let body;
  try { const text = await request.text(); if (Buffer.byteLength(text) > MAX_REQUEST_BYTES) throw new Error('input_limit'); body = JSON.parse(text); }
  catch (cause) { return Response.json({ok:false,error:{code:cause.message === 'input_limit' ? 'input_limit' : 'invalid_json'}},{status:400}); }
  if (!body || typeof body.operation !== 'string' || !/^[a-z][a-z0-9]*(?:[.-][a-z0-9]+)+$/.test(body.operation) || !Object.hasOwn(body,'args'))
    return Response.json({ok:false,error:{code:'invalid_command'}},{status:400});
  const id = crypto.randomUUID();
  const outcome = await new Promise(resolve => {
    const timer = setTimeout(() => { commands.delete(id); resolve({ok:false,error:{code:'command_timeout'}}); }, 7000);
    commands.set(id, {ws, timer, resolve});
    send(ws, {kind:'Command', id, operation:body.operation, args:body.args});
  });
  return Response.json(outcome, {status:outcome.ok ? 200 : 400});
}
const bridgeStateFile = join(root, 'state/bridge.json');
let bridgeStateMtimeMs = -1;
function readPlanRevision() {
  try {
    const st = statSync(bridgeStateFile);
    if (st.mtimeMs === bridgeStateMtimeMs && planRevision !== null) return planRevision;
    bridgeStateMtimeMs = st.mtimeMs;
    const value = JSON.parse(readFileSync(bridgeStateFile, 'utf8'))?.configuration;
    return typeof value === 'string' && /^[a-f0-9]{64}$/.test(value) ? value : null;
  } catch { return null; }
}
planRevision = readPlanRevision();
setInterval(() => {
  const current = readPlanRevision();
  if (current && planRevision && current !== planRevision) {
    planRevision = current;
    for (const ws of peers) if (ws.data.page) send(ws, {kind: 'PlanChanged', revision: current});
  } else if (current) planRevision = current;
}, 2000);
function reject(ws, code) { send(ws, {kind: 'Error', ...fail(code, code)}); ws.close(1008, code); }
async function bounded(stream, limit) {
  let count = 0, chunks = [];
  for await (const chunk of stream) {
    count += chunk.byteLength;
    if (count > limit) throw new Error('output_limit');
    chunks.push(Buffer.from(chunk));
  }
  return Buffer.concat(chunks).toString('utf8');
}
const IMAGE_CHUNK = 128 * 1024;
const MAX_IMAGE_SIZE = 16 * 1024 * 1024;
function imageMime(header) {
  if (header.length >= 8 && header[0] === 0x89 && header[1] === 0x50 && header[2] === 0x4e && header[3] === 0x47
      && header[4] === 0x0d && header[5] === 0x0a && header[6] === 0x1a && header[7] === 0x0a) return 'image/png';
  if (header.length >= 3 && header[0] === 0xff && header[1] === 0xd8 && header[2] === 0xff) return 'image/jpeg';
  const ascii6 = header.subarray(0, 6).toString('ascii');
  if (ascii6 === 'GIF87a' || ascii6 === 'GIF89a') return 'image/gif';
  if (header.subarray(0, 4).toString('ascii') === 'RIFF' && header.subarray(8, 12).toString('ascii') === 'WEBP') return 'image/webp';
  if (header.length >= 2 && header[0] === 0x42 && header[1] === 0x4d) return 'image/bmp';
  if (header.length >= 4 && header[0] === 0x00 && header[1] === 0x00 && header[2] === 0x01 && header[3] === 0x00) return 'image/x-icon';
  const ftyp = header.subarray(8, 12).toString('ascii');
  if (header.subarray(4, 8).toString('ascii') === 'ftyp' && (ftyp === 'avif' || ftyp === 'avis')) return 'image/avif';
  throw new Error('unsupported_image');
}
function readLocalImage(args) {
  let fd = null;
  try {
    const value = args.path;
    const offset = args.offset ?? 0;
    if (typeof value !== 'string' || value.length <= 1 || value.length > 4096) throw new Error('invalid_path');
    for (let i = 0; i < value.length; i++) if (value.charCodeAt(i) < 32) throw new Error('invalid_path');
    if (!(value.startsWith('/') || value.startsWith('~/'))) throw new Error('invalid_path');
    if (typeof offset !== 'number' || !Number.isInteger(offset) || offset < 0 || offset >= MAX_IMAGE_SIZE) throw new Error('invalid_offset');
    const resolved = value.startsWith('~/') ? join(homedir(), value.slice(2)) : value;
    fd = openSync(resolved, constants.O_RDONLY | constants.O_NONBLOCK);
    const info = fstatSync(fd, {bigint: true});
    if (!info.isFile()) throw new Error('not_file');
    if (info.size <= 0n || info.size > BigInt(MAX_IMAGE_SIZE)) throw new Error('image_size');
    const snapshot = `${info.dev}:${info.ino}:${info.size}:${info.mtimeNs}`;
    if (offset && args.snapshot !== snapshot) throw new Error('image_changed');
    const size = Number(info.size);
    if (offset >= size) throw new Error('invalid_offset');
    const header = Buffer.allocUnsafe(Math.min(32, size));
    const headerRead = readSync(fd, header, 0, header.length, 0);
    const mime = imageMime(header.subarray(0, headerRead));
    const chunkLen = Math.min(IMAGE_CHUNK, size - offset);
    const data = Buffer.allocUnsafe(chunkLen);
    const dataRead = readSync(fd, data, 0, chunkLen, offset);
    const after = fstatSync(fd, {bigint: true});
    if (after.mtimeNs !== info.mtimeNs || after.size !== info.size) throw new Error('image_changed');
    return {ok: true, value: {data: data.subarray(0, dataRead).toString('base64'), offset, size, mime, snapshot}};
  } catch (error) {
    if (error?.code === 'ENOENT') return fail('path_missing', 'Этот путь не существует на этом Mac');
    if (['image_size', 'image_changed', 'unsupported_image', 'invalid_path', 'invalid_offset', 'not_file'].includes(error?.message)) {
      const code = ['image_size', 'image_changed', 'unsupported_image'].includes(error.message) ? error.message : 'invalid_path';
      const messages = {
        image_size: 'Изображение превышает 16 МБ или пустое',
        image_changed: 'Изображение изменилось во время загрузки',
        unsupported_image: 'Этот формат изображения не поддерживается',
      };
      return fail(code, messages[code] || 'Нужен абсолютный локальный путь');
    }
    return fail('finder_failed', 'Не удалось показать путь в Finder');
  } finally {
    if (fd !== null) { try { closeSync(fd); } catch {} }
  }
}
const HANDLER_FILE_ALIASES = {
  'example.sdk-youtube-copy': 'copy-buttons.py',
  'youtube.subtitles': 'subtitles.py',
  'x.subtitles': 'subtitles.py',
  'x.posts': 'posts.py',
  'chatgpt.files': 'files.py',
  'chatgpt.sandbox-fetch': 'sandbox-fetch.py',
  'tap.local-paths': 'local-paths.py',
  'tap.inspector': 'inspector.py',
  'tap.intake': 'intake.py',
};
const CANONICAL_HANDLER_IDS = {
  'copy-buttons.py': 'example.sdk-youtube-copy',
  'local-paths.py': 'tap.local-paths',
  'intake.py': 'tap.intake',
  'inspector.py': 'tap.inspector',
  'sandbox-fetch.py': 'chatgpt.sandbox-fetch',
  'files.py': 'chatgpt.files',
  'posts.py': 'x.posts',
};
function resolveSiteHandler(origin, handlerName) {
  if (!sitesRoot || typeof handlerName !== 'string' || !/^[a-zA-Z0-9_.-]+$/.test(handlerName) || handlerName.includes('..')) return null;
  const candidates = [];
  if (HANDLER_FILE_ALIASES[handlerName]) candidates.push(HANDLER_FILE_ALIASES[handlerName]);
  candidates.push(handlerName.endsWith('.py') ? handlerName : `${handlerName}.py`);
  if (handlerName.includes('.')) {
    const shortName = handlerName.split('.').pop();
    if (shortName) candidates.push(`${shortName}.py`);
  }
  for (const folder of originSiteFolders(origin)) {
    for (const file of candidates) {
      const full = join(folder, file);
      try {
        if (statSync(full).isFile()) {
          const real = realpathSync(full);
          const canonicalId = CANONICAL_HANDLER_IDS[file] || handlerName;
          return {command: [pythonBin, real], config: {'request-timeout-ms': 60000}, handlerId: canonicalId};
        }
      } catch {}
    }
  }
  return null;
}
async function builtinHandler(handler, args) {
  if ((handler === 'tap.fetch' || handler === 'fetch') && args && typeof args === 'object') {
    const url = args.url;
    if (typeof url !== 'string' || !/^https?:\/\//i.test(url)) return fail('invalid_url', 'Expected http(s) URL');
    try {
      const res = await fetch(url, {
        method: typeof args.method === 'string' ? args.method : 'GET',
        headers: args.headers && typeof args.headers === 'object' ? args.headers : undefined,
        body: typeof args.body === 'string' ? args.body : undefined,
      });
      const buf = Buffer.from(await res.arrayBuffer());
      if (buf.byteLength > MAX_RESULT_BYTES) return fail('output_limit', 'Response exceeds 5 MiB');
      const headers = {};
      res.headers.forEach((v, k) => { headers[k] = v; });
      return {ok: true, value: {
        status: res.status,
        ok: res.ok,
        headers,
        text: args.binary ? undefined : buf.toString('utf8'),
        base64: args.binary ? buf.toString('base64') : undefined,
      }};
    } catch (e) {
      return fail('fetch_failed', String(e?.message || e));
    }
  }
  if ((handler === 'tap.reveal' || handler === 'reveal') && args && typeof args === 'object') {
    const raw = args.path;
    if (typeof raw !== 'string' || !raw) return fail('invalid_path', 'Expected local path');
    const resolved = raw.startsWith('~/') ? join(homedir(), raw.slice(2)) : raw;
    if (!existsSync(resolved)) return fail('path_missing', 'Path does not exist on this Mac');
    const p = Bun.spawn(['/usr/bin/open', '-R', resolved]);
    await p.exited;
    return {ok: true, value: {path: resolved}};
  }
  if ((handler === 'tap.clipboard' || handler === 'clipboard') && args && typeof args === 'object') {
    if (typeof args.text === 'string') {
      const p = Bun.spawn(['/usr/bin/pbcopy'], {stdin: 'pipe'});
      p.stdin.write(args.text);
      p.stdin.end();
      await p.exited;
      return {ok: true, value: {copied: true}};
    }
  }
  return null;
}
async function invoke(ws, request) {
  if ((request.handler === 'tap.local-paths' || request.handler === 'local-paths') && request.args && typeof request.args === 'object' && request.args.action === 'read_image') {
    return readLocalImage(request.args);
  }
  const builtin = await builtinHandler(request.handler, request.args);
  if (builtin !== null) return builtin;
  const siteBinding = resolveSiteHandler(ws.data.origin, request.handler);
  const legacyBinding = Object.hasOwn(components.handlers, request.handler) ? components.handlers[request.handler] : null;
  const binding = siteBinding || (legacyBinding && originAllowed(ws.data.origin, legacyBinding.origins) ? {...legacyBinding, handlerId: request.handler} : null);
  if (!binding) return fail('handler_denied', 'Handler is not granted to this origin');
  if (active >= 8 || ws.data.pending >= 4) return fail('busy', 'Handler capacity exceeded');
  const requestedTimeout = binding.config?.['request-timeout-ms'];
  const timeoutMs = Number.isInteger(requestedTimeout) && requestedTimeout >= 1000 && requestedTimeout <= 60000
    ? requestedTimeout : 60000;
  active++; ws.data.pending++;
  let child, timer;
  try {
    const handlerId = binding.handlerId || request.handler;
    const stateDir = join(root, 'state/handlers', handlerId);
    const outputDir = join(root, 'data/handlers', handlerId);
    const logDir = join(root, 'logs/handlers', handlerId);
    try {
      mkdirSync(stateDir, {recursive: true, mode: 0o700});
      mkdirSync(outputDir, {recursive: true, mode: 0o700});
      mkdirSync(logDir, {recursive: true, mode: 0o700});
    } catch {}
    const context = {version: 1, handler_id: handlerId, origin: ws.data.origin, page_id: ws.data.page,
      session_id: ws.data.session, request_id: request.id, config: binding.config || {}, profile_root: root,
      state_dir: stateDir, output_dir: outputDir, log_dir: logDir};
    const cmd = binding.command.map((arg, i) => i === 0 && arg === '/usr/bin/python3' ? pythonBin : arg);
    child = Bun.spawn([pythonBin, '-B', join(here, 'guardian.py'), String(process.pid), ...cmd], {
      cwd: root, detached: true, stdin: 'pipe', stdout: 'pipe', stderr: 'pipe',
      env: {...process.env, TAP_PACK_CONTEXT: encode(context)},
    });
    ws.data.children.add(child);
    child.stdin.write(encode({version: 1, request_id: request.id, args: request.args}) + '\n');
    child.stdin.end();
    const timeout = new Promise((_, reject) => { timer = setTimeout(() => reject(new Error('handler_timeout')), timeoutMs); });
    const [output, diagnostic, code] = await Promise.race([Promise.all([bounded(child.stdout, MAX_RESULT_BYTES), bounded(child.stderr, 65536), child.exited]), timeout]);
    let result;
    try { result = JSON.parse(output); } catch {}
    const typedFailure = handlerFailure(result);
    if (code !== 0) {
      writeFileSync(join(context.log_dir, 'last-failure.json'), encode({request_id: request.id, exit_code: code, stderr: diagnostic}), {mode: 0o600});
      if (typedFailure) return typedFailure;
      return fail('handler_failed', 'Handler exited unsuccessfully');
    }
    if (result === undefined) return fail('handler_protocol', 'Expected JSON handler result');
    if (!result || typeof result !== 'object' || typeof result.ok !== 'boolean') return fail('handler_protocol', 'Expected JSON result with boolean ok');
    if (result.ok) return {ok: true, value: result.value ?? null};
    return typedFailure || fail('handler_protocol', 'Expected typed handler error');
  } catch (error) { return fail(error.message === 'handler_timeout' ? 'handler_timeout' : 'handler_failed', 'Handler failed or completion is uncertain'); }
  finally {
    clearTimeout(timer);
    if (child) { try { process.kill(-child.pid, 'SIGKILL'); } catch {} ws.data.children.delete(child); }
    active--; ws.data.pending--;
  }
}
const server = Bun.serve({
  hostname: '127.0.0.1', port: bridge.hub_port,
  async fetch(request, server) {
    const url = new URL(request.url);
    if (url.pathname.startsWith('/v1/')) return controller(request, url);
    if (request.method !== 'GET') return new Response('Method not allowed', {status: 405});
    if (url.pathname === '/health') return equal(request.headers.get('authorization'), 'Bearer ' + secret)
      ? Response.json({version: VERSION, pid: process.pid, sessions: peers.size, active_handlers: active}) : new Response('Denied', {status: 403});
    const origin = request.headers.get('x-tap-probe-origin');
    if (!equal(request.headers.get('x-tap-component-token'), secret) || !equal(request.headers.get('x-tap-probe-token'), pageToken) || !allowed(origin))
      return new Response('Denied', {status: 403});
    if (url.pathname === '/__tap/probe/runtime.js') return new Response(Bun.file(join(here, 'page-runtime.js')), {headers: {'Content-Type': 'application/javascript', 'Cache-Control': 'no-store'}});
    if (url.pathname !== '/__tap/probe/ws' || request.headers.get('origin') !== origin) return new Response('Denied', {status: 403});
    if (peers.size >= 64) return new Response('Busy', {status: 503});
    if (server.upgrade(request, {data: {origin, session: crypto.randomUUID(), page: null, closed: false, pending: 0, seen: new Set(), children: new Set()}})) return;
    return new Response('Expected WebSocket', {status: 400});
  },
  websocket: {
    // Page requests, command results and handler results share a 5 MiB cap.
    // The socket must accept the full transport envelope in either direction.
    maxPayloadLength: MAX_RESULT_BYTES, idleTimeout: 30,
    open(ws) { peers.add(ws); ws.data.timer = setTimeout(() => reject(ws, 'hello_timeout'), 3000); },
    async message(ws, raw) {
      if (typeof raw !== 'string') return reject(ws, 'text_required');
      let value;
      try { value = JSON.parse(raw); } catch { return reject(ws, 'invalid_json'); }
      if (!value || value.version !== VERSION) return reject(ws, 'protocol_mismatch');
      if (!ws.data.page) {
        if (value.kind !== 'Hello' || typeof value.page !== 'string' || !/^[a-f0-9-]{36}$/.test(value.page) || value.origin !== ws.data.origin)
          return reject(ws, 'invalid_hello');
        clearTimeout(ws.data.timer); ws.data.page = value.page;
        const previous = pages.get(value.page);
        if (previous && previous !== ws) previous.close(1000, 'replaced');
        pages.set(value.page, ws);
        return send(ws, {kind: 'Welcome', page: value.page, revision: planRevision});
      }
      if (value.kind === 'CommandResult' && value.session === ws.data.session && typeof value.id === 'string') {
        const command = commands.get(value.id);
        if (!command) return;
        if (command.ws !== ws || typeof value.ok !== 'boolean') return reject(ws, 'invalid_command_result');
        commands.delete(value.id); clearTimeout(command.timer);
        command.resolve(value.ok ? {ok:true,value:value.value ?? null} : {ok:false,error:value.error || {code:'operation_failed'}});
        return;
      }
      if (value.kind === 'Signal' && value.session === ws.data.session && typeof value.name === 'string') {
        recordSignal(ws, value.name, value.payload);
        return;
      }
      if (value.kind !== 'Request' || value.session !== ws.data.session || typeof value.id !== 'string' || !/^[a-f0-9-]{36}$/.test(value.id)
          || typeof value.handler !== 'string' || !Object.hasOwn(value, 'args')) return reject(ws, 'invalid_request');
      if (Buffer.byteLength(raw) > MAX_REQUEST_BYTES) return reject(ws, 'input_limit');
      if (ws.data.seen.has(value.id) || ws.data.seen.size >= 1024) return reject(ws, 'duplicate_or_limit');
      ws.data.seen.add(value.id);
      const result = await invoke(ws, value);
      // A result belongs to this socket/session only, never a lookup by page ID.
      send(ws, {kind: 'Result', id: value.id, ...result});
    },
    close(ws) {
      clearTimeout(ws.data.timer); ws.data.closed = true; peers.delete(ws);
      if (ws.data.page && pages.get(ws.data.page) === ws) pages.delete(ws.data.page);
      for (const [id, command] of commands) if (command.ws === ws) {
        commands.delete(id); clearTimeout(command.timer); command.resolve({ok:false,error:{code:'disconnected'}});
      }
      for (const child of ws.data.children) { try { process.kill(-child.pid, 'SIGKILL'); } catch {} }
    },
  },
});
console.log(encode({ready: true, pid: process.pid, version: VERSION, port: server.port}));
