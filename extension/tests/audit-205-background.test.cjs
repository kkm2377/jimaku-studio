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

for (const service of ['netflix', 'prime']) {
  test(`실시간 번역 시작이 끝까지 가고 폴링이 예약됩니다 (${service})`, async () => {
    const url = service === 'netflix'
      ? 'https://www.netflix.com/watch/81234567'
      : 'https://www.primevideo.com/detail/0ABCDEF';
    const fetched = [];
    const env = loadBackground({
      storageData: { serverUrl: 'http://127.0.0.1:8000', subtitleSettings: { showDualSubtitles: true } },
      fetchImpl: async (u) => {
        fetched.push(u);
        return jsonResponse({ job_id: 'job1', status: 'running', title: 'T', session_id: 's1' });
      },
      chromeOverrides: {
        'chrome.tabs.get': async () => ({ id: 5, url }),
        'chrome.tabs.sendMessage': async () => ({ version: '9.9.9' }),
      },
    });
    env.sandbox._ensureCurrentContentScriptVersion = async () => ({});
    env.sandbox._collectNetflixSource = async () => ({
      title: 'T', sourceLanguage: 'ko', format: 'srt', content: '1\n00:00:01,000 --> 00:00:02,000\nx\n',
      detail: 'd', trackLabel: 'ko', cueCount: 1, positionSeconds: 0,
    });
    env.sandbox._collectPrimeSource = env.sandbox._collectNetflixSource;
    env.sandbox._refreshRecordingTitleFromLive = () => {};
    const result = await env.run('startLiveTranslation(5, {})');
    assert.equal(result.error, undefined);
    assert.equal(result.ok, true);
    assert.ok(fetched.some((u) => u.endsWith('/api/live-translation/start')));
    const entry = env.run('liveTranslations.get(5)');
    assert.ok(entry, 'liveTranslations 에 등록돼야 합니다');
    assert.equal(entry.showDualSource, service === 'prime');
    assert.ok(env.timers.length >= 1, '폴링이 예약돼야 합니다');
  });
}

const REC_STATE = {
  isRecording: true, isAdPaused: false, skippedAdCount: 0, skippedAdDurationSeconds: 0,
  currentSessionId: 'sess_a', currentTabId: 5, currentUrl: 'https://www.netflix.com/watch/1',
  chunkIndex: 3, recordingStartTime: Date.now(), recordingError: null, _title: 'T',
};

function recordingEnv(extra = {}) {
  const env = loadBackground({
    storageData: { serverUrl: 'http://127.0.0.1:8000', jimakuState: { ...REC_STATE } },
    ...extra,
  });
  return env;
}

async function settle() { await new Promise((r) => setImmediate(r)); await new Promise((r) => setImmediate(r)); }

test('서버가 5xx 여도 진행 중인 녹음 상태를 지우지 않습니다', async () => {
  for (const status of [500, 503, 429]) {
    const env = recordingEnv({ fetchImpl: async () => jsonResponse({}, status) });
    await settle();
    const result = await env.run('reconcileRecordingStateWithServer()');
    assert.equal(result, 'unknown', `HTTP ${status}`);
    assert.equal(env.run('state.isRecording'), true);
    assert.equal(env.run('state.currentTabId'), 5);
  }
  const env = recordingEnv({ fetchImpl: async () => jsonResponse({}, 404) });
  await settle();
  assert.equal(await env.run('reconcileRecordingStateWithServer()'), 'cleared');
  assert.equal(env.run('state.isRecording'), false);
});

test('워커 상태 복원이 끝나기 전의 메시지는 복원 뒤에 처리합니다', async () => {
  const env = recordingEnv({ delayStorage: true });
  env.sandbox.performHealthCheck = async () => {};
  const listener = env.listeners.onMessage[0];
  const responses = [];
  const ret = listener({ target: 'background', type: 'GET_STATE' }, {}, (r) => responses.push(r));
  assert.equal(ret, true, '비동기 응답이므로 true 여야 합니다');
  assert.equal(responses.length, 0, '복원 전에는 idle 로 답하면 안 됩니다');
  env.flushStorage();
  await settle();
  assert.equal(responses.length, 1);
  assert.equal(responses[0].isRecording, true);
  assert.equal(responses[0].currentSessionId, 'sess_a');
});

test('응답이 없는 메시지도 복원 대기 중에 연 채널을 닫습니다', async () => {
  const env = recordingEnv({ delayStorage: true });
  env.sandbox.performHealthCheck = async () => {};
  let closed = 0;
  env.listeners.onMessage[0]({ type: 'UNKNOWN_TYPE' }, {}, () => { closed += 1; });
  env.flushStorage();
  await settle();
  assert.equal(closed, 1);
});

test('예약된 영상 종료 finalize 는 메모리에 없어도 storage 에서 지웁니다', async () => {
  const env = recordingEnv();
  env.store.jimakuPendingVideoEndFinalize = { sessionId: 'sess_a' };
  await settle();
  env.sandbox.cancelPendingVideoEndFinalize('test');
  await settle();
  assert.equal('jimakuPendingVideoEndFinalize' in env.store, false);
});

test('녹음 시작이 진행 중이면 두 번째 시작과 준비는 새 세션을 만들지 않습니다', async () => {
  const startCalls = [];
  let releaseTab;
  const env = loadBackground({
    storageData: { serverUrl: 'http://127.0.0.1:8000' },
    fetchImpl: async (u) => { startCalls.push(u); return jsonResponse({ session_id: 'new1' }); },
    chromeOverrides: {
      'chrome.tabs.get': () => new Promise((resolve) => {
        releaseTab = () => resolve({ id: 5, url: 'https://www.netflix.com/watch/1', title: 'T' });
      }),
    },
  });
  await settle();
  env.sandbox.ensureOffscreenDocument = async () => {};
  env.sandbox.closeOffscreenDocument = async () => {};
  const first = env.run('startRecording(5, "작품", "stream1")');
  await settle();
  const second = await env.run('startRecording(5, "작품", "stream1")');
  assert.equal(second.errorCode, 'recording_start_in_progress');
  const prepared = await env.run('prepareRecordingSession({ tabId: 5, title: "작품" })');
  assert.equal(prepared.errorCode, 'recording_start_in_progress');
  assert.equal(startCalls.filter((u) => u.endsWith('/api/recording/start')).length, 0);
  releaseTab();
  await first.catch(() => {});
});

test('동시에 들어온 녹음 저장 실패는 한 번만 처리합니다', async () => {
  const aborts = [];
  const env = recordingEnv({
    fetchImpl: async (u) => { if (u.endsWith('/api/recording/abort')) aborts.push(u); return jsonResponse({}); },
  });
  await settle();
  env.sandbox.closeOffscreenDocument = async () => {};
  env.sandbox.notifyRecordingFailure = () => {};
  env.sandbox.requestOffscreenStop = async () => ({ ok: true });
  const msg = { sessionId: 'sess_a', code: 'x', message: 'm' };
  await Promise.all([
    env.run('handleRecordingStorageFailure(' + JSON.stringify(msg) + ')'),
    env.run('handleRecordingStorageFailure(' + JSON.stringify(msg) + ')'),
  ]);
  assert.equal(aborts.length, 1);
});

test('수동 중지 뒤 abort 가 실패하면 상태를 비우고 녹음기를 닫습니다', async () => {
  let closed = 0;
  const env = recordingEnv({
    fetchImpl: async (u) => (u.endsWith('/api/recording/abort') ? jsonResponse({}, 500) : jsonResponse({})),
  });
  await settle();
  env.sandbox.getVideoEndStateFromTab = async () => null;
  env.sandbox.requestOffscreenStop = async () => ({ ok: true });
  env.sandbox.closeOffscreenDocument = async () => { closed += 1; };
  const result = await env.run('stopRecording()');
  assert.ok(result.error);
  assert.equal(env.run('state.isRecording'), false);
  assert.equal(closed, 1);
  assert.equal(env.run('_isFinalizing'), false);
});

test('finalize 진행 중의 수동 중지는 바로 돌려보냅니다', async () => {
  const env = recordingEnv();
  await settle();
  env.run('_isFinalizing = true');
  const result = await env.run('stopRecording()');
  assert.equal(result.reason, 'already_finalizing');
  assert.equal(env.run('state.isRecording'), true);
});

test('회차 전환에서 finalize 요청이 실패하면 미완성 보존 abort 와 정리와 알림을 합니다', async () => {
  const calls = [];
  let closed = 0;
  const notices = [];
  const env = recordingEnv({
    fetchImpl: async (u, init) => {
      calls.push([u.replace('http://127.0.0.1:8000', ''), init?.body]);
      return u.endsWith('/api/recording/finalize') ? jsonResponse({}, 500) : jsonResponse({});
    },
  });
  await settle();
  env.sandbox.requestOffscreenStop = async () => ({ ok: true });
  env.sandbox.closeOffscreenDocument = async () => { closed += 1; };
  env.sandbox.notifyRecordingFailure = (...a) => notices.push(a);
  await env.listeners.onUpdated[0](5, { url: 'https://www.netflix.com/watch/2' }, { id: 5, url: 'https://www.netflix.com/watch/2', title: 'T2' });
  const abort = calls.find(([u]) => u === '/api/recording/abort');
  assert.ok(abort, '이전 세션 abort 가 있어야 합니다');
  assert.equal(JSON.parse(abort[1]).session_id, 'sess_a');
  assert.equal(closed, 1);
  assert.equal(notices.length, 1);
  assert.equal(env.run('state.isRecording'), false);
});

test('회차 전환에서 finalize 가 받아들여진 뒤의 실패는 abort 하지 않습니다', async () => {
  const calls = [];
  const env = recordingEnv({
    fetchImpl: async (u) => {
      calls.push(u.replace('http://127.0.0.1:8000', ''));
      return jsonResponse({});
    },
  });
  await settle();
  env.sandbox.requestOffscreenStop = async () => ({ ok: true });
  env.sandbox.closeOffscreenDocument = async () => {};
  env.sandbox.notifyRecordingFailure = () => {};
  env.sandbox.watchPipelineSession = async () => { throw new Error('감시 실패'); };
  await env.listeners.onUpdated[0](5, { url: 'https://www.netflix.com/watch/2' }, { id: 5, url: 'https://www.netflix.com/watch/2', title: 'T2' });
  assert.ok(calls.includes('/api/recording/finalize'));
  assert.equal(calls.includes('/api/recording/abort'), false);
  assert.equal(env.run('state.isRecording'), false);
});

test('늦게 온 CHUNK_UPLOADED 는 녹음기가 그 세션을 녹음 중이 아니면 상태를 되살리지 않습니다', async () => {
  const env = loadBackground({
    storageData: { serverUrl: 'http://127.0.0.1:8000' },
    chromeOverrides: { 'chrome.runtime.getContexts': async () => [] },
  });
  await settle();
  env.listeners.onMessage[0]({ type: 'CHUNK_UPLOADED', sessionId: 'old_sess', chunkIndex: 9 }, {}, () => {});
  await settle();
  await settle();
  assert.equal(env.run('state.isRecording'), false);
});

test('녹음기가 그 세션을 녹음 중이면 CHUNK_UPLOADED 로 상태를 복원합니다', async () => {
  const env = loadBackground({
    storageData: { serverUrl: 'http://127.0.0.1:8000' },
    chromeOverrides: {
      'chrome.runtime.getContexts': async () => [{}],
      'chrome.runtime.getURL': (p) => p,
      'chrome.runtime.sendMessage': (msg, cb) => {
        if (typeof cb === 'function') cb({ alive: true, isRecording: true, sessionId: 'live_sess' });
        return Promise.resolve(undefined);
      },
    },
  });
  await settle();
  env.sandbox._ensureRecordingTabId = async () => {};
  env.listeners.onMessage[0]({ type: 'CHUNK_UPLOADED', sessionId: 'live_sess', chunkIndex: 2 }, {}, () => {});
  await settle();
  await settle();
  assert.equal(env.run('state.isRecording'), true);
  assert.equal(env.run('state.currentSessionId'), 'live_sess');
});

// ─── offscreen.js: 업로드 재시도 ───
function offscreenHarness(fetchImpl) {
  let now = 0;
  let nextId = 0;
  const timers = new Map();
  const messages = [];
  const context = vm.createContext({
    Blob, FormData, AbortController,
    console: { log() {}, warn() {}, error() {} },
    fetch: fetchImpl,
    Date: { now: () => now },
    chrome: { runtime: { onMessage: { addListener() {} }, sendMessage: async (m) => { messages.push(m); } } },
    setTimeout(cb, delay) { timers.set(++nextId, { cb, at: now + delay }); return nextId; },
    clearTimeout(id) { timers.delete(id); },
  });
  vm.runInContext(fs.readFileSync(path.join(ROOT, 'offscreen.js'), 'utf8'), context);
  const run = (code) => vm.runInContext(code, context);
  run('currentSessionId = "s1"; currentApiBase = "http://localhost:8000";');
  const flush = async () => { for (let i = 0; i < 30; i++) await Promise.resolve(); };
  async function tick(ms) {
    const end = now + ms;
    await flush();
    for (;;) {
      const due = [...timers].filter(([, t]) => t.at <= end).sort((a, b) => a[1].at - b[1].at)[0];
      if (!due) break;
      now = due[1].at; timers.delete(due[0]); due[1].cb(); await flush();
    }
    now = end; await flush();
  }
  return { run, tick, flush, messages };
}

test('서버가 1분 넘게 막혀도 녹음을 멈추지 않고 청크를 순서대로 올립니다', async () => {
  const sent = [];
  const serverBackAt = 90000;
  let h;
  h = offscreenHarness(async (_u, options) => {
    if (h.run('Date.now()') < serverBackAt) throw new TypeError('Failed to fetch');
    sent.push(options.body.get('chunk_index'));
    return { ok: true };
  });
  h.run('uploadChunkAndRelease(new Blob(["a"]), 0); uploadChunkAndRelease(new Blob(["b"]), 1);');
  await h.tick(60000);
  assert.equal(h.run('uploadFatalError'), null);
  await h.tick(60000);
  assert.deepEqual(sent, ['0', '1']);
  assert.equal(h.run('uploadFatalError'), null);
  assert.equal(h.messages.filter((m) => m.type === 'CHUNK_UPLOAD_FAILED').length, 0);
});

test('업로드 큐가 상한을 넘을 때만 upload_queue_full 로 실패합니다', async () => {
  const h = offscreenHarness(async () => { throw new TypeError('Failed to fetch'); });
  for (let i = 0; i < 20; i++) h.run(`uploadChunkAndRelease(new Blob(["x"]), ${i});`);
  assert.equal(h.run('uploadFatalError'), null);
  h.run('uploadChunkAndRelease(new Blob(["x"]), 20);');
  assert.equal(h.run('uploadFatalError.code'), 'upload_queue_full');
});

// ─── gdrive.js ───
function loadGdrive(fetchImpl) {
  const sandbox = {
    URL, AbortSignal, console: { log() {}, warn() {}, error() {} },
    fetch: fetchImpl,
    chrome: { storage: { local: { get: (_k, cb) => cb({ gdriveApiKey: 'k' }) } } },
  };
  vm.createContext(sandbox);
  vm.runInContext(fs.readFileSync(path.join(ROOT, 'gdrive.js'), 'utf8'), sandbox);
  return { gdrive: vm.runInContext('jimakuGDrive', sandbox), sandbox };
}

test('Drive 목록 조회가 두 번째 페이지에서 500 이면 부분 목록 대신 오류를 던집니다', async () => {
  let calls = 0;
  const { gdrive } = loadGdrive(async () => {
    calls += 1;
    if (calls === 1) return { ok: true, json: async () => ({ files: [{ id: 'a', name: 'a.srt' }], nextPageToken: 't2' }) };
    return { ok: false, status: 500, json: async () => ({}) };
  });
  await assert.rejects(() => gdrive._listFilesInFolder('f'), /500/);
});

test('Drive 폴더 조회가 429 이면 폴더 없음(null) 이 아니라 오류입니다', async () => {
  const { gdrive } = loadGdrive(async () => ({ ok: false, status: 429, json: async () => ({}) }));
  await assert.rejects(() => gdrive._findSubfolder('p', 'subtitles'), /429/);
  await assert.rejects(() => gdrive.scanSubtitleFiles('root'), /429/);
});

test('Drive 요청에는 타임아웃 signal 이 붙습니다', async () => {
  const signals = [];
  const { gdrive } = loadGdrive(async (_u, init) => {
    signals.push(init?.signal);
    return { ok: true, json: async () => ({ files: [] }) };
  });
  await gdrive._findSubfolder('p', 'subtitles');
  assert.ok(signals[0], 'signal 이 있어야 합니다');
});

test('Drive ID 를 뽑지 못한 URL 은 https 와 Google 호스트만 요청합니다', () => {
  const { gdrive } = loadGdrive(async () => ({ ok: true }));
  assert.throws(() => gdrive._toDirectUrl('http://drive.google.com/x'), /Google/);
  assert.throws(() => gdrive._toDirectUrl('https://evil.example.com/x'), /Google/);
  assert.throws(() => gdrive._toDirectUrl('https://google.com.evil.com/x'), /Google/);
  assert.match(gdrive._toDirectUrl('https://docs.google.com/x'), /^https:\/\/docs\.google\.com\/x\?_t=/);
  assert.match(gdrive._toDirectUrl('https://drive.google.com/file/d/ABCDEFGHIJK/view'), /id=ABCDEFGHIJK/);
});

test('serverFetch 는 signal 이 없으면 기본 타임아웃을 붙이고, 있으면 그대로 둡니다', async () => {
  const seen = [];
  const env = loadBackground({
    storageData: { serverUrl: 'http://127.0.0.1:8000' },
    fetchImpl: async (_u, init) => { seen.push(init?.signal); return jsonResponse({}); },
  });
  await env.run('serverFetch("/api/x")');
  const mine = new AbortController().signal;
  env.sandbox.__mine = mine;
  await env.run('serverFetch("/api/y", { signal: __mine })');
  assert.ok(seen[0], '기본 signal');
  assert.equal(seen[1], mine);
});

// ─── gcp-credits-sync.js ───
const GCP_SOURCE = fs.readFileSync(path.join(ROOT, 'gcp-credits-sync.js'), 'utf8');

function fakeCreditsDocument() {
  const cell = (text) => ({ textContent: text, innerText: text });
  const row = (cells) => ({ querySelectorAll: () => cells.map(cell), querySelector: () => null });
  const header = { querySelectorAll: () => ['Credit name', 'Status', 'Percent remaining', 'Remaining value', 'Original value', 'Start date', 'End date'].map(cell), querySelector: () => ({}) };
  const body = [row(['Free Trial', 'Active', '52%', '$156.20', '$300.00', '2026-08-28', 'Nov 27, 2026'])];
  const table = {
    tagName: 'TABLE',
    querySelectorAll: (sel) => (sel === 'thead tr' ? [header] : sel === 'tbody tr' ? body : []),
  };
  return {
    body: { appendChild() {} },
    documentElement: {},
    querySelectorAll: () => [table],
    getElementById: () => null,
    createElement: () => ({ style: {}, setAttribute() {} }),
  };
}

test('GCP 크레딧 서버 저장이 실패하면 서명을 비우고 다시 보냅니다', async () => {
  const sends = [];
  const timeouts = [];
  const sandbox = {
    console, URL, Date, JSON, Math, Array, Object, String, Number, Promise,
    document: fakeCreditsDocument(),
    window: {
      location: { href: 'https://console.cloud.google.com/billing/01AAAA-BBBBBB-CCCCCC/credits' },
      addEventListener() {},
    },
    chrome: {
      runtime: {
        sendMessage: (msg, cb) => { sends.push(msg); cb({ ok: sends.length > 1 }); },
        onMessage: { addListener() {} },
      },
    },
    setTimeout: (fn, ms) => { timeouts.push({ fn, ms }); return timeouts.length; },
    clearTimeout() {}, setInterval: () => 0, clearInterval() {},
  };
  vm.createContext(sandbox);
  vm.runInContext(GCP_SOURCE, sandbox);
  assert.equal(sends.length, 1);
  const retry = timeouts.find((t) => t.ms === 30000);
  assert.ok(retry, '서버 저장 실패 뒤 재시도가 예약돼야 합니다');
  retry.fn();
  assert.equal(sends.length, 2, '같은 스냅샷을 다시 보내야 합니다');
});

test('GCP 크레딧 표에서 비활성 행은 활성 행보다 우선하지 않습니다', () => {
  const { parseCreditsTableFromRows } = require(path.join(ROOT, 'gcp-credits-sync.js'));
  const snapshot = parseCreditsTableFromRows(
    ['크레딧 이름', '상태', '남은 비율', '남은 금액', '원래 금액', '시작일', '종료일'],
    [
      ['프로모션 A', '비활성', '90%', '₩900,000', '₩1,000,000', '2026. 9. 1.', '2026. 12. 1.'],
      ['프로모션 B', '활성', '10%', '₩10,000', '₩100,000', '2026. 9. 1.', '2026. 12. 1.'],
    ],
    'https://console.cloud.google.com/billing/AAAAAA-BBBBBB-CCCCCC/credits',
  );
  assert.equal(snapshot.synced_credit_name, '프로모션 B');
});

test('확인한 회차의 중간 중지만 폐기하고 완료나 다른 회차로 바뀌면 다시 확인한다', async () => {
  const requests = [];
  const env = recordingEnv({ fetchImpl: async (u, init) => {
    if (/recording\/(abort|finalize)$/.test(u)) requests.push([u, JSON.parse(init.body)]);
    return jsonResponse({});
  } });
  await settle();
  const video = { hasVideo: true, currentTime: 600, duration: 3600 };
  env.sandbox.getVideoEndStateFromTab = async () => video;
  env.sandbox.requestOffscreenStop = async () => ({ ok: true });
  env.sandbox.closeOffscreenDocument = async () => {};
  for (const [id, action] of [['other', 'discard'], ['sess_a', 'keep'], ['sess_a', 'finalize']]) {
    const result = await env.run(`stopRecording({sessionId: "${id}", action: "${action}"})`);
    assert.ok(result.error);
    assert.equal(env.run('state.isRecording'), true);
  }
  assert.equal(requests.length, 0);
  const result = await env.run('stopRecording({sessionId:"sess_a",action:"discard"})');
  assert.equal(result.stopAction, 'discard');
  assert.equal(requests.length, 1);
  assert.ok(requests[0][0].endsWith('/abort'));
  assert.equal(requests[0][1].discard, true);
  assert.equal(requests[0][1].session_id, 'sess_a');
});

test('광고·재생 정보 누락·종료 후 리셋은 보호하고, 끝으로 건너뛴 짧은 녹음은 완료로 보지 않는다', async () => {
  const env = recordingEnv();
  await settle();
  const video = {hasVideo: true, currentTime: 3550, duration: 3600};
  env.sandbox.getVideoEndStateFromTab = async () => video;
  const plan = () => env.run('planManualStop("sess_a", 5)');
  assert.equal((await plan()).action, 'discard');
  env.run('state.recordingStartTime = Date.now() - 3550000');
  assert.equal((await plan()).action, 'finalize');
  video.isAdPlaying = true;
  assert.equal((await plan()).action, 'keep');
  video.isAdPlaying = false;
  video.currentTime = null;
  assert.equal((await plan()).action, 'keep');
  video.currentTime = 0;
  video.paused = true;
  assert.equal((await plan()).action, 'keep');
});
