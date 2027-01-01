// dsh-wb2api · DeepSeek Harness Host plugin for the bundled wb2api bridge.
//
// What this file does:
//   1. Ensures the local wb2api bridge (Python, loopback only) is running. An
//      already-running wb2api on the same port is reused and never stopped.
//   2. Registers the bridge as the DSH model-provider route `wb2api`, with the
//      model ids the bridge actually advertises on /v1/models.
//   3. Gives each Agent three small tools: wb2api_login, wb2api_status and
//      wb2api_models.
//
// Account credentials never pass through this file. The login child writes
// them to ~/.wb2api/credentials.json, and only the local placeholder key from
// config.json is stored in the DSH credential seam for the loopback route.
import { spawn } from 'node:child_process';
import { existsSync, readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

export const name = 'dsh-wb2api';
export const displayName = 'WorkBuddy bridge (wb2api)';
export const inject = ['agents', 'tools', 'piAiProviders', 'credentials'];

const PKG = dirname(fileURLToPath(import.meta.url));
const ROUTE = 'wb2api';
const CREDENTIAL_REF = 'WB2API_LOCAL_KEY';
const REFRESH_INTERVAL_MS = 5 * 60 * 1000;
const FALLBACK_MODELS = ['deepseek-v4.1-flash', 'glm-5.3-flash'];

// Model metadata verified against the WorkBuddy catalog served by wb2api.
// Unknown ids stay usable: they are advertised with conservative defaults.
const MODEL_HINTS = {
  'deepseek-v4.1-flash': {
    name: 'DeepSeek V4.1 Flash (WorkBuddy)',
    input: ['text', 'image'],
    contextWindow: 1000000,
    maxTokens: 128000,
    reasoningEfforts: { off: 'none', low: 'low', high: 'high', max: 'max' },
  },
  'glm-5.3-flash': {
    name: 'GLM-5.3-Flash (WorkBuddy)',
    input: ['text'],
    contextWindow: 1000000,
    maxTokens: 131072,
    reasoningEfforts: { low: 'low', high: 'high', max: 'max' },
  },
};

function readJsonFile(path) {
  try {
    return JSON.parse(readFileSync(path, 'utf8'));
  } catch {
    return null;
  }
}

const bridgeConfig = readJsonFile(join(PKG, 'config.json')) || {};
const port = Number.isInteger(bridgeConfig.port) && bridgeConfig.port > 0 && bridgeConfig.port < 65536
  ? bridgeConfig.port
  : 8795;
const baseUrl = `http://127.0.0.1:${port}`;
const clientKey = typeof bridgeConfig.client_key === 'string' && bridgeConfig.client_key
  ? bridgeConfig.client_key
  : 'sk-wb-local';

const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

function oneLine(value, max = 240) {
  return String(value ?? '').replace(/[\r\n\t]+/g, ' ').replace(/\s{2,}/g, ' ').trim().slice(0, max);
}

function redactLog(value, max = 280) {
  return String(value ?? '')
    .replace(/\u001b\[[0-9;]*m/g, '')
    .replace(/\b(?:Bearer\s+|sk-)[A-Za-z0-9._~+/=-]{8,}/gi, '[redacted]')
    .replace(/https?:\/\/\S+/gi, '[url]')
    .trim()
    .split(/\r?\n/)
    .filter(Boolean)
    .slice(-2)
    .join(' | ')
    .slice(-max);
}

export function extractAuthUrl(text) {
  const match = String(text ?? '').match(/https?:\/\/[^\s"'<>]+/);
  return match ? match[0] : '';
}

export function buildProviderProfile(ids, endpoint) {
  const seen = new Set();
  const models = [];
  for (const raw of ids) {
    if (typeof raw !== 'string') continue;
    const id = raw.trim().slice(0, 200);
    if (!id || seen.has(id)) continue;
    seen.add(id);
    const hint = MODEL_HINTS[id];
    models.push(hint ? { id, ...structuredClone(hint) } : { id, name: id });
  }
  return {
    displayName: 'WorkBuddy (wb2api)',
    apiKeyEnv: CREDENTIAL_REF,
    api: 'openai-completions',
    baseURL: `${endpoint}/v1`,
    compat: { thinkingFormat: 'deepseek', supportsReasoningEffort: true },
    models,
  };
}

function pythonCandidates(config) {
  const explicit = (typeof config.python === 'string' && config.python.trim())
    || process.env.DSH_WB2API_PYTHON || '';
  if (explicit) return [{ command: explicit, prefix: [] }];
  if (process.platform === 'win32') {
    return [
      { command: 'py', prefix: ['-3'] },
      { command: 'python', prefix: [] },
      { command: 'python3', prefix: [] },
    ];
  }
  return [
    { command: 'python3', prefix: [] },
    { command: 'python', prefix: [] },
  ];
}

function childEnv() {
  return { ...process.env, PYTHONUNBUFFERED: '1', PYTHONIOENCODING: 'utf-8' };
}

export function apply(ctx, config = {}) {
  const autoStart = config.autoStart !== false;
  const log = {
    info: (message) => { try { ctx.logger?.info?.(message); } catch { /* logging is best effort */ } },
    warn: (message) => { try { ctx.logger?.warn?.('wb2api: ' + message); } catch { /* logging is best effort */ } },
  };

  let stopped = false;
  let ownedChild = null;
  let starting = null;
  let serveLog = '';
  let loginLog = '';
  let lastLogin = null;
  let registration = null;
  let advertised = FALLBACK_MODELS.slice();
  let advertisedSignature = advertised.join('\n');
  let credentialNote = '';
  let lastModelError = '';
  let refreshTimer = null;
  const attached = new Map();

  async function bridgeHealth() {
    try {
      const response = await fetch(`${baseUrl}/healthz`, { signal: AbortSignal.timeout(1500) });
      if (!response.ok) return null;
      const body = await response.json();
      return body?.ok === true && body?.service === 'wb2api' ? body : null;
    } catch {
      return null;
    }
  }

  function rememberServeOutput(chunk) {
    serveLog = (serveLog + chunk).slice(-6000);
  }

  function spawnServe(candidate) {
    return new Promise((resolve, reject) => {
      const entry = join(PKG, 'main.py');
      if (!existsSync(entry)) { reject(new Error('安装目录里找不到 main.py')); return; }
      let child;
      try {
        child = spawn(candidate.command, [...candidate.prefix, '-u', entry, 'serve'], {
          cwd: PKG,
          env: childEnv(),
          stdio: ['ignore', 'pipe', 'pipe'],
          windowsHide: true,
        });
      } catch (error) { reject(error); return; }
      let started = false;
      const onEarlyError = (error) => { if (!started) reject(error); };
      child.once('error', onEarlyError);
      child.once('spawn', () => {
        started = true;
        child.off('error', onEarlyError);
        child.on('error', () => {});
        resolve(child);
      });
      child.stdout?.setEncoding('utf8');
      child.stderr?.setEncoding('utf8');
      child.stdout?.on('data', rememberServeOutput);
      child.stderr?.on('data', rememberServeOutput);
    });
  }

  function killOwned(child) {
    if (!child || child.exitCode !== null) return;
    try { child.kill(); } catch { /* already gone */ }
  }

  async function ensureBridge() {
    if (stopped) throw new Error('插件已经停用');
    const existing = await bridgeHealth();
    if (existing) return ownedChild && ownedChild.exitCode === null ? 'started' : 'external';
    if (!autoStart) throw new Error(`本地 ${baseUrl} 没有运行中的 wb2api 桥，且插件的 autoStart 已关闭`);
    if (starting) return starting;
    starting = (async () => {
      serveLog = '';
      let lastError = null;
      for (const candidate of pythonCandidates(config)) {
        if (stopped) throw new Error('插件已经停用');
        let child;
        try {
          child = await spawnServe(candidate);
        } catch (error) {
          lastError = error;
          continue;
        }
        ownedChild = child;
        child.once('exit', () => { if (ownedChild === child) ownedChild = null; });
        for (let i = 0; i < 60; i += 1) {
          await delay(200);
          if (stopped) { killOwned(child); throw new Error('插件已经停用'); }
          if (child.exitCode !== null) {
            if (ownedChild === child) ownedChild = null;
            const hint = redactLog(serveLog);
            throw new Error(`wb2api 桥启动后马上退出（代码 ${child.exitCode}）。${hint || '没有输出；请确认 Python 3.10+ 可用，并检查 ' + port + ' 端口'}`);
          }
          if (await bridgeHealth()) return 'started';
        }
        killOwned(child);
        if (ownedChild === child) ownedChild = null;
        throw new Error('wb2api 桥启动超时，请确认 Python 版本和端口占用');
      }
      const missing = lastError?.code === 'ENOENT' ? '没有找到 Python' : oneLine(lastError?.message || lastError);
      throw new Error(`无法启动 wb2api 桥：${missing}。请安装 Python 3.10+ 并确保 python（或 py -3）在 PATH 中`);
    })();
    try {
      return await starting;
    } finally {
      starting = null;
    }
  }

  async function ensureLocalKey() {
    if (stopped) return;
    try {
      await ctx.credentials.set(CREDENTIAL_REF, clientKey);
      credentialNote = `已在 DSH 凭据存储登记本地占位密钥 ${CREDENTIAL_REF}`;
    } catch (error) {
      credentialNote = `无法登记本地占位密钥 ${CREDENTIAL_REF}：${oneLine(error?.message || error, 120)}`;
      log.warn(credentialNote);
    }
  }

  function publishModels(ids, why) {
    if (stopped || !registration) return;
    const clean = [];
    for (const id of ids) {
      if (typeof id === 'string' && id.trim() && !clean.includes(id.trim())) clean.push(id.trim());
    }
    if (clean.length === 0) return;
    const signature = clean.join('\n');
    if (signature === advertisedSignature) return;
    try {
      registration.replace(buildProviderProfile(clean, baseUrl));
      advertised = clean;
      advertisedSignature = signature;
      lastModelError = '';
      log.info(`advertised ${clean.length} model(s) on route ${ROUTE} (${why})`);
    } catch (error) {
      lastModelError = oneLine(error?.message || error, 160);
      log.warn('更新模型目录失败：' + lastModelError);
    }
  }

  async function refreshModels(why) {
    if (stopped) return;
    try {
      const health = await bridgeHealth();
      if (!health || health.credentials !== true) return;
      const response = await fetch(`${baseUrl}/v1/models`, {
        headers: { Authorization: `Bearer ${clientKey}`, Accept: 'application/json' },
        signal: AbortSignal.timeout(8000),
      });
      if (!response.ok) {
        lastModelError = `GET /v1/models 返回 HTTP ${response.status}`;
        return;
      }
      const body = await response.json();
      const ids = Array.isArray(body?.data) ? body.data.map((item) => item?.id) : [];
      if (ids.length > 0) publishModels(ids, why);
    } catch (error) {
      lastModelError = oneLine(error?.message || error, 160);
    }
  }

  function registerRoute() {
    try {
      registration = ctx.piAiProviders.register(ROUTE, buildProviderProfile(FALLBACK_MODELS, baseUrl));
      advertised = FALLBACK_MODELS.slice();
      advertisedSignature = advertised.join('\n');
    } catch (error) {
      registration = null;
      log.warn('无法注册模型提供方路由：' + oneLine(error?.message || error, 200));
    }
  }

  function spawnLogin(candidate) {
    return new Promise((resolve, reject) => {
      let child;
      try {
        child = spawn(candidate.command, [...candidate.prefix, '-u', join(PKG, 'main.py'), 'login'], {
          cwd: PKG,
          env: childEnv(),
          stdio: ['ignore', 'pipe', 'pipe'],
          windowsHide: true,
        });
      } catch (error) { reject(error); return; }
      let started = false;
      child.once('error', (error) => { if (!started) reject(error); });
      child.once('spawn', () => { started = true; resolve(child); });
      child.stdout?.setEncoding('utf8');
      child.stderr?.setEncoding('utf8');
      child.stdout?.on('data', (chunk) => {
        loginLog = (loginLog + chunk).slice(-6000);
        if (lastLogin && lastLogin.child === child && !lastLogin.url) lastLogin.url = extractAuthUrl(loginLog);
      });
      child.stderr?.on('data', (chunk) => { loginLog = (loginLog + chunk).slice(-6000); });
      child.once('exit', (code) => {
        if (lastLogin && lastLogin.child === child) {
          lastLogin.exited = true;
          lastLogin.exitCode = code;
          lastLogin.ok = code === 0 && /登录成功/.test(loginLog);
        }
      });
    });
  }

  async function startLogin() {
    loginLog = '';
    let lastError = null;
    for (const candidate of pythonCandidates(config)) {
      try {
        const child = await spawnLogin(candidate);
        lastLogin = { child, url: '', exited: false, exitCode: null, ok: false };
        return lastLogin;
      } catch (error) {
        lastError = error;
      }
    }
    const missing = lastError?.code === 'ENOENT' ? '没有找到 Python' : oneLine(lastError?.message || lastError);
    throw new Error(`无法启动登录进程：${missing}。请安装 Python 3.10+ 并确保它在 PATH 中`);
  }

  async function waitForAuthUrl(entry, timeoutMs) {
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
      if (entry.url) return entry.url;
      if (entry.exited) return '';
      await delay(100);
    }
    return entry.url || '';
  }

  function statusMessage(health, mode) {
    if (!health) return '本地 wb2api 桥现在不可用。';
    const parts = [`本地 wb2api 桥在线：${baseUrl}`];
    parts.push(mode === 'external' ? '复用已经运行的外部实例，本插件不会停它' : '由本插件启动并托管');
    parts.push(health.credentials === true ? '已保存 WorkBuddy 登录凭证' : '还没有登录凭证，请调用 wb2api_login');
    if (health.credentials === true) parts.push(health.authorized === true ? '最近一次检查/续期通过' : '最近一次检查未通过，可能需要重新登录');
    if (Number.isInteger(health.models_cached)) parts.push(`已缓存 ${health.models_cached} 个模型`);
    parts.push(`模型路由 ${ROUTE} 当前公布：${advertised.join('、')}`);
    if (credentialNote) parts.push(credentialNote);
    if (lastModelError) parts.push(`模型目录提示：${lastModelError}`);
    return parts.join('；') + '。';
  }

  const outputSchema = {
    schema: {
      type: 'object',
      properties: { ok: { type: 'boolean' }, message: { type: 'string' } },
      required: ['ok', 'message'],
      additionalProperties: false,
    },
    render: (_args, value) => [{ type: 'text', text: value?.message || '' }],
  };

  function attach(agent) {
    if (stopped || attached.has(agent)) return;
    const disposers = [];
    try {
      disposers.push(agent.ctx.tools.register({
        name: 'wb2api_status',
        description: '查看本机 wb2api（WorkBuddy 反代桥）是否在线、是否已登录自己的账号、由谁启动，以及当前公布给 DSH 的模型。不返回任何令牌或账号凭证。',
        parameters: { type: 'object', properties: {}, additionalProperties: false },
        output: outputSchema,
        execute: async () => {
          try {
            if (stopped) return { ok: false, message: '插件已经停用。' };
            let mode = ownedChild && ownedChild.exitCode === null ? 'started' : 'external';
            let health = await bridgeHealth();
            if (!health) {
              try { mode = await ensureBridge(); } catch (error) { return { ok: false, message: oneLine(error?.message || error, 300) }; }
              health = await bridgeHealth();
            }
            void refreshModels('status');
            return { ok: Boolean(health), message: statusMessage(health, mode) };
          } catch (error) { return { ok: false, message: '没看成：' + oneLine(error?.message || error, 240) }; }
        },
      }));
      disposers.push(agent.ctx.tools.register({
        name: 'wb2api_models',
        description: '列出当前 WorkBuddy 账号通过本地 wb2api 桥实际可用的模型 ID。',
        parameters: { type: 'object', properties: {}, additionalProperties: false },
        output: outputSchema,
        execute: async () => {
          try {
            if (stopped) return { ok: false, message: '插件已经停用。' };
            try { await ensureBridge(); } catch (error) { return { ok: false, message: oneLine(error?.message || error, 300) }; }
            let response;
            try {
              response = await fetch(`${baseUrl}/v1/models`, {
                headers: { Authorization: `Bearer ${clientKey}`, Accept: 'application/json' },
                signal: AbortSignal.timeout(20000),
              });
            } catch (error) { return { ok: false, message: '读取模型列表失败：' + oneLine(error?.message || error, 160) }; }
            if (!response.ok) {
              let detail = '';
              try { const body = await response.json(); detail = oneLine(body?.error?.message || body?.error || '', 160); } catch { /* not JSON */ }
              const advice = response.status === 503 ? '。桥还没有登录凭证，请先调用 wb2api_login。' : '.';
              return { ok: false, message: `读取模型列表失败：HTTP ${response.status}${detail ? ' ' + detail : ''}${advice}` };
            }
            const body = await response.json();
            const ids = Array.isArray(body?.data) ? body.data.map((item) => item?.id).filter((id) => typeof id === 'string' && id.trim()) : [];
            if (ids.length === 0) return { ok: false, message: '桥返回了空的模型列表。' };
            publishModels(ids, 'wb2api_models');
            return { ok: true, message: `当前可用模型（${ids.length}）：${ids.join('、')}。在 DSH 模型选择器里找 WorkBuddy (wb2api) 路由。` };
          } catch (error) { return { ok: false, message: '没读到：' + oneLine(error?.message || error, 240) }; }
        },
      }));
      disposers.push(agent.ctx.tools.register({
        name: 'wb2api_login',
        description: '为本地 wb2api 桥发起 WorkBuddy 账号授权登录，返回一条约 10 分钟内有效的一次性授权链接。只应由使用者本人在自己的浏览器打开，不要把链接发给别人。',
        parameters: { type: 'object', properties: {}, additionalProperties: false },
        output: outputSchema,
        execute: async () => {
          try {
            if (stopped) return { ok: false, message: '插件已经停用。' };
            if (lastLogin && !lastLogin.exited) {
              if (lastLogin.url) {
                return { ok: true, message: '已有一条登录流程在等待确认。请在浏览器打开下面的链接，用你自己的 WorkBuddy 账号确认（约 10 分钟内有效，等同于临时登录凭据，不要转发）：\n' + lastLogin.url };
              }
              return { ok: true, message: '登录流程正在启动，稍等几秒后再调用一次 wb2api_login 取授权链接。' };
            }
            let entry;
            try { entry = await startLogin(); } catch (error) { return { ok: false, message: oneLine(error?.message || error, 300) }; }
            const url = await waitForAuthUrl(entry, 15000);
            if (!url) {
              if (!entry.exited) { try { entry.child.kill(); } catch { /* ignore */ } }
              if (entry.ok) return { ok: true, message: '登录成功，凭证已经写入本机。可以调用 wb2api_models 确认模型目录。' };
              const hint = redactLog(loginLog, 160);
              return { ok: false, message: '登录进程没有返回授权链接。' + (hint ? '输出：' + hint : '请检查网络后重试。') };
            }
            return { ok: true, message: '已发起 WorkBuddy 登录。请在浏览器打开下面的链接，用你自己的 WorkBuddy 账号确认（约 10 分钟内有效，链接等同于临时登录凭据，不要转发）：\n' + url + '\n确认后可以调用 wb2api_status 查看结果，再调用 wb2api_models 刷新模型目录。' };
          } catch (error) { return { ok: false, message: '发起登录失败：' + oneLine(error?.message || error, 240) }; }
        },
      }));
      attached.set(agent, { disposers });
    } catch (error) {
      log.warn('注册工具失败：' + oneLine(error?.message || error, 200));
      for (const dispose of disposers.reverse()) { try { dispose?.(); } catch { /* ignore */ } }
    }
  }

  function detach(agent) {
    const entry = attached.get(agent);
    if (!entry) return;
    attached.delete(agent);
    for (const dispose of entry.disposers.reverse()) { try { dispose?.(); } catch { /* ignore */ } }
  }

  registerRoute();
  const offCreated = ctx.on('agent/created', ({ agent }) => attach(agent));
  const offDisposed = ctx.on('agent/disposed', ({ agent }) => detach(agent));
  try { for (const agent of ctx.agents.list()) attach(agent); } catch (error) { log.warn('未能列出当前 Agent：' + oneLine(error?.message || error, 160)); }

  if (!stopped) {
    refreshTimer = setInterval(() => { void refreshModels('timer'); }, REFRESH_INTERVAL_MS);
    refreshTimer.unref?.();
    void (async () => {
      await ensureLocalKey();
      try { await ensureBridge(); } catch (error) { log.warn(oneLine(error?.message || error, 260)); return; }
      await refreshModels('startup');
    })();
  }

  return () => {
    stopped = true;
    offCreated?.();
    offDisposed?.();
    if (refreshTimer) { clearInterval(refreshTimer); refreshTimer = null; }
    for (const [, entry] of attached) {
      for (const dispose of entry.disposers.reverse()) { try { dispose?.(); } catch { /* ignore */ } }
    }
    attached.clear();
    try { registration?.(); } catch { /* already withdrawn */ }
    registration = null;
    killOwned(ownedChild);
    ownedChild = null;
    if (lastLogin && !lastLogin.exited) {
      try { lastLogin.child.kill(); } catch { /* already gone */ }
    }
  };
}
