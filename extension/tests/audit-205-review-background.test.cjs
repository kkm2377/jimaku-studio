// 2.0.5 감사에서 찾은 서비스 워커 결함의 회귀 테스트입니다.
// background.js 전체를 vm 에서 실제로 실행하고, chrome 과 fetch 만 가짜로 둡니다.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const ROOT = process.env.EXT_ROOT || path.join(__dirname, '..');

function deepChrome(overrides) {
  const make = (pathParts) => new Proxy(function noop() {}, {
    get(_t, prop) {
      if (prop === 'then') return undefined;
      const key = [...pathParts, String(prop)].join('.');
      if (key in overrides) return overrides[key];
      return make([...pathParts, String(prop)]);
    },
    apply() { return Promise.resolve(undefined); },
  });
  return make(['chrome']);
}

// storageData: chrome.storage.local 초기값. restoreDelay: get 콜백을 늦출 때 true.
function loadBackground({ storageData = {}, fetchImpl, chromeOverrides = {}, delayStorage = false } = {}) {
  const store = { ...storageData };
  const pendingGets = [];
  const listeners = { onMessage: [], onUpdated: [] };
  const sent = [];
  const timers = [];
  const storageGet = (keys, cb) => {
    const run = () => {
      const out = {};
      const list = keys == null ? Object.keys(store)
        : typeof keys === 'string' ? [keys]
          : Array.isArray(keys) ? keys : Object.keys(keys);
      for (const k of list) if (k in store) out[k] = store[k];
      if (typeof cb === 'function') { cb(out); return undefined; }
      return out;
    };
    if (delayStorage && typeof cb === 'function') { pendingGets.push(run); return undefined; }
    return typeof cb === 'function' ? run() : Promise.resolve(run());
  };
  const overrides = {
    'chrome.storage.local.get': storageGet,
    'chrome.storage.local.set': async (obj) => { Object.assign(store, obj); },
    'chrome.storage.local.remove': async (k) => { for (const key of [].concat(k)) delete store[key]; },
    'chrome.runtime.onMessage': { addListener: (fn) => listeners.onMessage.push(fn) },
    'chrome.tabs.onUpdated': { addListener: (fn) => listeners.onUpdated.push(fn) },
    'chrome.runtime.getManifest': () => ({ version: '9.9.9' }),
    'chrome.runtime.sendMessage': async (msg) => { sent.push(msg); return undefined; },
    'chrome.offscreen': undefined,
    ...chromeOverrides,
  };
  for (const [k, v] of Object.entries(overrides)) if (v === undefined) delete overrides[k];
  const sandbox = {
    console: { log() {}, info() {}, warn() {}, error() {} },
    URL, URLSearchParams, AbortController, AbortSignal, Promise, JSON, Date, Math,
    fetch: fetchImpl || (async () => { throw new Error('fetch 목이 없습니다'); }),
    setTimeout: (fn, ms) => { const t = { fn, ms }; timers.push(t); return t; },
    clearTimeout: (t) => { const i = timers.indexOf(t); if (i >= 0) timers.splice(i, 1); },
    setInterval: () => 0, clearInterval() {},
    chrome: deepChrome(overrides),
  };
  sandbox.globalThis = sandbox;
  sandbox.self = sandbox;
  vm.createContext(sandbox);
  sandbox.importScripts = (...files) => {
    for (const f of files) {
      vm.runInContext(fs.readFileSync(path.join(ROOT, f), 'utf8'), sandbox, { filename: f });
    }
  };
  vm.runInContext(fs.readFileSync(path.join(ROOT, 'background.js'), 'utf8'), sandbox, { filename: 'background.js' });
  return {
    sandbox, store, listeners, sent, timers,
    run: (code) => vm.runInContext(code, sandbox),
    flushStorage: () => { while (pendingGets.length) pendingGets.shift()(); },
  };
}

function jsonResponse(body, status = 200) {
  return { ok: status >= 200 && status < 300, status, json: async () => body, text: async () => JSON.stringify(body) };
}


async function settle() { await new Promise((r) => setImmediate(r)); await new Promise((r) => setImmediate(r)); }

const REC = {
  isRecording: true, isAdPaused: false, skippedAdCount: 0, skippedAdDurationSeconds: 0,
  currentSessionId: 'sess_h', currentTabId: 5, currentUrl: 'https://www.netflix.com/watch/1',
  chunkIndex: 3, recordingStartTime: Date.now(), recordingError: null, _title: 'T',
};

test('헬스체크가 녹음 중이면 하트비트를 서버에 보냅니다', async () => {
  const calls = [];
  const env = loadBackground({
    storageData: { serverUrl: 'http://127.0.0.1:8000', jimakuState: { ...REC } },
    fetchImpl: async (u, init) => { calls.push([u, init]); return jsonResponse({ status: 'ok' }); },
    chromeOverrides: { 'chrome.runtime.getContexts': async () => [] },
  });
  env.sandbox.recoverRecording = async () => {};
  await settle();
  calls.length = 0;
  await env.run('performHealthCheck()');
  const hb = calls.find(([u]) => u.endsWith('/api/recording/sess_h/runtime-state'));
  assert.ok(hb, '하트비트 요청이 있어야 합니다');
  assert.equal(hb[1].method, 'PATCH');
  assert.deepEqual(JSON.parse(hb[1].body), { heartbeat: true });
});

test('하트비트가 실패해도 헬스체크는 계속됩니다', async () => {
  let recovered = 0;
  const env = loadBackground({
    storageData: { serverUrl: 'http://127.0.0.1:8000', jimakuState: { ...REC } },
    fetchImpl: async () => { throw new TypeError('Failed to fetch'); },
    chromeOverrides: { 'chrome.runtime.getContexts': async () => [] },
  });
  env.sandbox.recoverRecording = async () => { recovered += 1; };
  await settle();
  recovered = 0;
  await env.run('performHealthCheck()');
  assert.equal(recovered, 1);
});

test('녹음 중이 아니면 하트비트를 보내지 않습니다', async () => {
  const calls = [];
  const env = loadBackground({
    storageData: { serverUrl: 'http://127.0.0.1:8000' },
    fetchImpl: async (u) => { calls.push(u); return jsonResponse({}); },
    chromeOverrides: { 'chrome.runtime.getContexts': async () => [] },
  });
  env.sandbox.recoverRecording = async () => {};
  await settle();
  await env.run('performHealthCheck()');
  assert.equal(calls.some((u) => u.includes('runtime-state')), false);
});

test('상태 복원 콜백이 result 없이 불려도 메시지가 대기하지 않습니다', async () => {
  const env = loadBackground({
    storageData: { serverUrl: 'http://127.0.0.1:8000' },
    chromeOverrides: {
      'chrome.storage.local.get': (keys, cb) => { if (typeof cb === 'function') cb(undefined); return Promise.resolve({}); },
    },
  });
  await settle();
  const responses = [];
  env.listeners.onMessage[0]({ target: 'background', type: 'GET_STATE' }, {}, (r) => responses.push(r));
  await settle();
  assert.equal(responses.length, 1);
  assert.equal(responses[0].isRecording, false);
});

test('상태 복원 중 예외가 나도 복원 완료로 넘어갑니다', async () => {
  // 복원 때 performHealthCheck 가 던지는 경우를 흉내 냅니다.
  const env2 = loadBackground({
    storageData: { serverUrl: 'http://127.0.0.1:8000', jimakuState: { ...REC } },
    chromeOverrides: {},
    delayStorage: true,
  });
  env2.sandbox.performHealthCheck = () => { throw new Error('boom'); };
  const responses = [];
  env2.listeners.onMessage[0]({ target: 'background', type: 'GET_STATE' }, {}, (r) => responses.push(r));
  try { env2.flushStorage(); } catch (_e) { /* 콜백 예외는 밖으로 나올 수 있습니다 */ }
  await settle();
  assert.equal(responses.length, 1, 'GET_STATE 가 응답돼야 합니다');
});

function liveEnv(fetchImpl) {
  const env = loadBackground({
    storageData: { serverUrl: 'http://127.0.0.1:8000', subtitleSettings: {} },
    fetchImpl,
    chromeOverrides: {
      'chrome.tabs.get': async () => ({ id: 5, url: 'https://www.netflix.com/watch/81234567' }),
    },
  });
  env.sandbox._ensureCurrentContentScriptVersion = async () => ({});
  env.sandbox._collectNetflixSource = async () => ({
    title: 'T', sourceLanguage: 'ko', format: 'srt', content: '1\n00:00:01,000 --> 00:00:02,000\nx\n',
    detail: 'd', trackLabel: 'ko', cueCount: 1, positionSeconds: 0,
  });
  env.sandbox._refreshRecordingTitleFromLive = () => {};
  return env;
}

test('실시간 번역 시작 요청은 120초 타임아웃 signal 을 씁니다', async () => {
  let seen;
  const env = liveEnv(async (_u, init) => { seen = init; return jsonResponse({ job_id: 'j', status: 'running' }); });
  const requested = [];
  const realTimeout = env.sandbox.AbortSignal.timeout;
  env.sandbox.AbortSignal = { timeout: (ms) => { requested.push(ms); return realTimeout.call(AbortSignal, ms); } };
  await env.run('startLiveTranslation(5, {})');
  assert.ok(seen.signal);
  assert.ok(requested.includes(120000), `요청된 타임아웃: ${requested}`);
});

test('실시간 번역 시작이 시간 초과면 응답이 늦다고 알립니다', async () => {
  const env = liveEnv(async () => { const e = new Error('t'); e.name = 'TimeoutError'; throw e; });
  const result = await env.run('startLiveTranslation(5, {})');
  assert.match(result.error, /응답이 늦/);
});

test('실시간 번역 시작이 연결 실패면 기존 문구를 씁니다', async () => {
  const env = liveEnv(async () => { throw new TypeError('Failed to fetch'); });
  const result = await env.run('startLiveTranslation(5, {})');
  assert.match(result.error, /연결할 수 없습니다/);
});
