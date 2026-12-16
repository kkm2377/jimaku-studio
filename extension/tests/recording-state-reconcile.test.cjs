const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

// background.js 는 Service Worker 전용이라 통째로 로드할 수 없습니다.
// 검사가 필요한 함수만 잘라 같은 소스에서 평가합니다.
const source = fs.readFileSync(
  path.join(__dirname, '../background.js'), 'utf8',
);

function extractFunction(name) {
  const marker = `function ${name}(`;
  const found = source.indexOf(marker);
  assert.notEqual(found, -1, `${name} 을 찾지 못했습니다`);
  // "async function" 에서 잘라내면 async 키워드가 사라져 await 가 깨집니다.
  const start = source.slice(Math.max(0, found - 6), found).endsWith('async ')
    ? found - 6
    : found;
  let depth = 0;
  let index = found;
  for (; index < source.length; index += 1) {
    if (source[index] === '(') depth += 1;
    else if (source[index] === ')') {
      depth -= 1;
      if (depth === 0) break;
    }
  }
  void start;
  const braceStart = source.indexOf('{', index);
  depth = 0;
  for (let i = braceStart; i < source.length; i += 1) {
    if (source[i] === '{') depth += 1;
    else if (source[i] === '}') {
      depth -= 1;
      if (depth === 0) return source.slice(start, i + 1);
    }
  }
  throw new Error(`${name} 의 본문을 닫는 중 실패했습니다`);
}

function makeHarness({ status = 200, payload = { status: 'done' }, throws = null } = {}) {
  const calls = { cleared: 0, fetched: [] };
  const ctx = {
    console: { log() {}, warn() {}, error() {} },
    API_BASE: 'http://127.0.0.1:8000',
    AbortSignal: { timeout: () => ({}) },
    state: { isRecording: true, currentSessionId: '20260926_000000_aaaaaa' },
    async fetch(url) {
      calls.fetched.push(url);
      if (throws) throw new Error(throws);
      return {
        ok: status >= 200 && status < 300,
        status,
        json: async () => payload,
      };
    },
    clearRecordingState: async () => {
      calls.cleared += 1;
      ctx.state.isRecording = false;
    },
  };
  return { ctx, calls };
}

// 실제 구현을 그대로 평가합니다 (복제본이 아니라 원본 소스).
// reconcile 함수만 추출합니다. clearRecordingState 는 chrome.storage 를
// 쓰므로 목으로 주입하고, 여기선 "해제 호출 여부"만 봅니다.
const fnSource = extractFunction('reconcileRecordingStateWithServer');

function evaluate(ctx) {
  // eslint-disable-next-line no-new-func
  const factory = new Function(
    'state', 'fetch', 'clearRecordingState', 'API_BASE', 'AbortSignal', 'serverFetch', '_isFinalizing',
    `${fnSource}\nreturn { reconcileRecordingStateWithServer };`,
  );
  return factory(
    ctx.state, ctx.fetch, ctx.clearRecordingState, ctx.API_BASE, ctx.AbortSignal, ctx.fetch, Boolean(ctx._isFinalizing),
  );
}

test('finalize transition in flight (_isFinalizing=true) keeps recording state intact even if old session status is merging/done', async () => {
  const { ctx, calls } = makeHarness({ payload: { status: 'merging' } });
  ctx._isFinalizing = true;
  const { reconcileRecordingStateWithServer } = evaluate(ctx);
  const verdict = await reconcileRecordingStateWithServer();
  assert.equal(verdict, 'recording');
  assert.equal(calls.cleared, 0, '회차 전환(finalize) 도중에는 currentTabId 등 녹음 상태를 초기화하면 안 됩니다');
  assert.equal(calls.fetched.length, 0);
});

test('stale recording state is cleared when the server says the session is done', async () => {
  const { ctx, calls } = makeHarness({ payload: { status: 'done' } });
  const { reconcileRecordingStateWithServer } = evaluate(ctx);
  const verdict = await reconcileRecordingStateWithServer();
  assert.equal(verdict, 'cleared');
  assert.equal(calls.cleared, 1, '낡은 녹음 상태가 해제되어야 자막이 로드됩니다');
  assert.equal(ctx.state.isRecording, false);
});

test('a genuinely active recording is not cleared', async () => {
  const { ctx, calls } = makeHarness({ payload: { status: 'recording' } });
  const { reconcileRecordingStateWithServer } = evaluate(ctx);
  assert.equal(await reconcileRecordingStateWithServer(), 'recording');
  assert.equal(calls.cleared, 0, '진짜 녹음 중인데 상태를 지우면 자막이 덮어씁니다');
});

test('processing and ready are still treated as active', async () => {
  for (const status of ['processing', 'ready']) {
    const { ctx, calls } = makeHarness({ payload: { status } });
    const { reconcileRecordingStateWithServer } = evaluate(ctx);
    assert.equal(await reconcileRecordingStateWithServer(), 'recording', status);
    assert.equal(calls.cleared, 0, status);
  }
});

test('unknown session id clears the flag instead of blocking subtitles forever', async () => {
  const { ctx, calls } = makeHarness({ status: 404 });
  const { reconcileRecordingStateWithServer } = evaluate(ctx);
  assert.equal(await reconcileRecordingStateWithServer(), 'cleared');
  assert.equal(calls.cleared, 1);
});

test('server unreachable defers to caution and keeps the flag', async () => {
  const { ctx, calls } = makeHarness({ throws: 'network down' });
  const { reconcileRecordingStateWithServer } = evaluate(ctx);
  assert.equal(await reconcileRecordingStateWithServer(), 'unknown');
  assert.equal(calls.cleared, 0, '서버를 못 물었는데 상태를 지우면 안 됩니다');
});

test('missing currentSessionId clears the flag', async () => {
  const { ctx, calls } = makeHarness();
  ctx.state.currentSessionId = null;
  const { reconcileRecordingStateWithServer } = evaluate(ctx);
  assert.equal(await reconcileRecordingStateWithServer(), 'cleared');
  assert.equal(calls.cleared, 1);
  assert.equal(calls.fetched.length, 0);
});

test('handleAutoSubtitle only skips subtitles when recording is genuinely active', () => {
  // 게이트 로직을 정적으로 확인합니다. recording 이 아닌 이유(unknown 포함)로
  //는 절대 자막 로드를 건너뛰면 안 됩니다.
  const gate = extractFunction('handleAutoSubtitle');
  assert.match(gate, /if \(verdict !== "cleared"\)/,
    'stale 상태를 해제했다면 자막을 불러와야 합니다');
  assert.match(gate, /return \{ skipped: true, reason: "recording" \}/);
  // 서버 확인을 반드시 먼저 합니다.
  assert.ok(
    gate.indexOf('reconcileRecordingStateWithServer()')
      < gate.indexOf('reason: "recording"'),
    '서버 확인 없이 곧바로 skip 하면 원인을 알 수 없습니다',
  );
});

test('the URL-change failure path clears recording state', () => {
  // finalize 된 세션을 abort 하지 않으면서, 녹음 상태는 비워야 합니다.
  // 남겨 두면 자막 자동 로드가 영구히 꺼집니다.
  const handler = source.slice(
    source.indexOf('// ─── URL 변경 감지'),
    source.indexOf('// ─── 타이틀 업데이트'),
  );
  assert.match(handler, /await clearRecordingState\(\)/,
    '세션 전환 실패 시 녹음 상태를 해제해야 합니다');
  assert.match(handler, /activeSessionId !== finalizedSessionId/,
    '이미 finalize 된 세션을 abort 하면 안 됩니다');
});

test('재생 위치가 중간이면 수동 종료에서 녹음 폐기를 안내한다', async () => {
  const source = require('node:fs').readFileSync(require('node:path').join(__dirname, '..', 'background.js'), 'utf8');
  const start = source.indexOf('async function planManualStop(');
  const end = source.indexOf('async function stopRecording(', start);
  const plan = require('node:vm').runInNewContext(source.slice(start, end) + '\nplanManualStop', {
    state: { recordingStartTime: Date.now() - 5000 },
    _pendingVideoEndFinalize: null, MANUAL_STOP_COMPLETE_RATIO: 0.985,
    getVideoEndStateFromTab: async () => ({hasVideo: true, currentTime: 50, duration: 100}),
  });
  assert.equal((await plan('session', 7)).action, 'discard');
});

test('공식 자막 수집 실패는 제한된 사유만 서버에 남긴다', async () => {
  const source = require('node:fs').readFileSync(require('node:path').join(__dirname, '..', 'background.js'), 'utf8');
  const start = source.indexOf('const _activeReferenceCcUploads');
  const end = source.indexOf('async function _handleAutoLiveTranslation(', start);
  const requests = [];
  const upload = require('node:vm').runInNewContext(source.slice(start, end) + '\n_uploadRecordingReferenceCcInBackground', {
    state: {isRecording: true, currentSessionId: 'session'}, _liveVideoFromUrl: () => ({service: 'netflix'}),
    setTimeout: callback => callback(), console: {warn: () => {}},
    AbortSignal: {timeout: () => ({})}, RECORDING_CONTROL_TIMEOUT_MS: 1000,
    _collectNetflixSource: async () => ({error: '개인 정보가 포함될 수 있는 원문', code: 'track_info_unavailable'}),
    serverFetch: async (path, request) => { requests.push([path, JSON.parse(request.body)]); return {ok: true}; },
  });
  await upload(7, 'session', 'https://www.netflix.com/watch/123');
  assert.equal(requests.length, 1);
  assert.equal(requests[0][0], '/api/recording/session/runtime-state');
  assert.deepEqual(requests[0][1], {reference_cc_failure: 'track_info_unavailable'});
});
