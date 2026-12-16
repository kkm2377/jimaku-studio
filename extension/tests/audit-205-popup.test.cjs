const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const EXT_DIR = path.join(__dirname, '..');
const POPUP = fs.readFileSync(path.join(EXT_DIR, 'popup.js'), 'utf8');
const ENGINE = fs.readFileSync(path.join(EXT_DIR, 'engine-settings.js'), 'utf8');
const VIDEO_FILE = fs.readFileSync(path.join(EXT_DIR, 'video-file.js'), 'utf8');

// popup.js 에서 함수 하나의 소스를 그대로 잘라 냅니다.
function extractFunction(name, source = POPUP) {
  const match = new RegExp(`(?:async )?function ${name}\\(`).exec(source);
  assert.ok(match, `${name} 함수를 찾지 못했습니다`);
  let index = match.index + match[0].length;
  let parens = 1;
  while (parens > 0) {
    if (source[index] === '(') parens += 1;
    if (source[index] === ')') parens -= 1;
    index += 1;
  }
  const start = source.indexOf('{', index);
  let depth = 0;
  for (let cursor = start; cursor < source.length; cursor += 1) {
    if (source[cursor] === '{') depth += 1;
    if (source[cursor] === '}') {
      depth -= 1;
      if (depth === 0) return source.slice(match.index, cursor + 1);
    }
  }
  throw new Error(name);
}

function load(names, globals = {}, source = POPUP) {
  const sandbox = { ...globals };
  vm.createContext(sandbox);
  vm.runInContext(names.map((name) => extractFunction(name, source)).join('\n'), sandbox);
  return sandbox;
}

function element(extra = {}) {
  return {
    disabled: false, hidden: false, innerHTML: '', textContent: '', value: '',
    style: {}, dataset: {},
    classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
    ...extra,
  };
}

// ─── sendMessage 가 서비스 워커 통신 실패를 알린다 ───

test('sendMessage: runtime.lastError 가 있으면 빈 객체 대신 error 를 돌려줍니다', async () => {
  const chrome = { runtime: { lastError: null, sendMessage: null } };
  const sandbox = load(['sendMessage'], { chrome });

  chrome.runtime.sendMessage = (_message, callback) => {
    chrome.runtime.lastError = { message: 'Could not establish connection.' };
    callback(undefined);
    chrome.runtime.lastError = null;
  };
  const failed = await sandbox.sendMessage({ type: 'GET_STATE' });
  assert.equal(failed.errorCode, 'extension_message_failed');
  assert.match(failed.error, /Could not establish/);

  chrome.runtime.sendMessage = (_message, callback) => callback({ ok: true });
  assert.deepEqual({ ...(await sandbox.sendMessage({})) }, { ok: true });

  // 응답이 비어 있는 정상 호출은 기존처럼 빈 객체입니다.
  chrome.runtime.sendMessage = (_message, callback) => callback(undefined);
  assert.deepEqual({ ...(await sandbox.sendMessage({})) }, {});
});

test('refreshState: 서비스 워커 통신 실패 응답으로 화면을 되돌리지 않습니다', async () => {
  const btnRecord = element({ innerHTML: '녹음 중지' });
  const sandbox = load(['refreshState'], {
    _latestRecordingState: { isRecording: true },
    _recordingActionBusy: false,
    _serverOfflineLock: false,
    getState: async () => ({ error: 'x', errorCode: 'extension_message_failed' }),
    document: { getElementById: () => btnRecord },
  });
  await sandbox.refreshState();
  assert.equal(sandbox._latestRecordingState.isRecording, true);
  assert.equal(btnRecord.innerHTML, '녹음 중지');
});

// ─── 녹음 버튼 연타 방지 ───

function recordingHarness() {
  const btnRecord = element();
  const calls = [];
  let releasePrepare;
  const prepareGate = new Promise((resolve) => { releasePrepare = resolve; });
  const sandbox = load(
    ['_handleRecordButtonClick', 'startRecordingFlow', 'refreshState'],
    {
      _recordingActionBusy: false,
      _latestRecordingState: {},
      _contextHintReady: Promise.resolve(),
      document: {
        getElementById: (id) => (id === 'btnRecord' ? btnRecord : element({ querySelector: () => null })),
      },
      chrome: {
        tabs: { query: async () => [{ id: 7, title: '영상' }] },
        tabCapture: { getMediaStreamId: async () => 'stream' },
      },
      getState: async () => ({ isRecording: false }),
      getSelectiveLanguageSettings: async () => ({}),
      _parseLabelInput: () => [],
      _ensureRecordingServerReady: async () => {},
      _setServerOfflineBanner() {},
      _showPopupToast() {},
      _notifyPopup(message) { sandbox.notices.push(message); },
      notices: [],
      _serverOfflineLock: false,
      startRecordingTimer() {},
      stopRecordingTimer() {},
      _syncWatchCardWithRecordingState() {},
      _syncPipelineActivityUI() {},
      refreshSessionList: async () => {},
      sendMessage: async (message) => {
        calls.push(message.type);
        if (message.type === 'PREPARE_RECORDING_SESSION') {
          await prepareGate;
          return { sessionId: 's1' };
        }
        return {};
      },
    },
  );
  return { sandbox, btnRecord, calls, releasePrepare };
}

test('녹음 시작을 연타해도 PREPARE_RECORDING_SESSION 은 한 번만 나갑니다', async () => {
  const { sandbox, calls, releasePrepare } = recordingHarness();
  const first = sandbox._handleRecordButtonClick();
  await new Promise((resolve) => setTimeout(resolve, 10));
  await sandbox._handleRecordButtonClick();
  await sandbox._handleRecordButtonClick();
  releasePrepare();
  await first;
  assert.equal(calls.filter((type) => type === 'PREPARE_RECORDING_SESSION').length, 1);
  assert.equal(sandbox._recordingActionBusy, false, '끝나면 다시 누를 수 있어야 합니다');
});

test('동작이 진행 중일 때 refreshState 는 버튼을 켜거나 문구를 되돌리지 않습니다', async () => {
  const { sandbox, btnRecord } = recordingHarness();
  btnRecord.disabled = true;
  btnRecord.innerHTML = '시작 중...';
  sandbox._recordingActionBusy = true;
  await sandbox.refreshState();
  assert.equal(btnRecord.disabled, true);
  assert.equal(btnRecord.innerHTML, '시작 중...');

  sandbox._recordingActionBusy = false;
  await sandbox.refreshState();
  assert.equal(btnRecord.disabled, false);
  assert.match(btnRecord.innerHTML, /녹음 시작/);
});

test('준비 응답에 sessionId 가 없으면 START_RECORDING 을 보내지 않고 오류를 알립니다', async () => {
  const { sandbox, calls } = recordingHarness();
  const alerts = sandbox.notices;
  sandbox.sendMessage = async (message) => {
    calls.push(message.type);
    return message.type === 'PREPARE_RECORDING_SESSION'
      ? { error: 'Could not establish connection.', errorCode: 'extension_message_failed' }
      : {};
  };
  await sandbox._handleRecordButtonClick();
  assert.ok(!calls.includes('START_RECORDING'));
  assert.equal(alerts.length, 1);
  assert.match(alerts[0], /녹음 시작 실패/);
});

// ─── 표시 설정 적용 ───

test('표시 설정 적용은 실시간 번역·변환·Drive 전용 자막을 다시 불러오지 않습니다', () => {
  const { _canReloadActiveSubtitle: canReload } = load(['_canReloadActiveSubtitle']);
  const button = {};
  assert.equal(canReload({ language: 'ja', source: 'local' }, button), true);
  assert.equal(canReload({ language: 'ko', source: 'gdrive' }, button), true);
  assert.equal(canReload({ language: 'ja', source: 'live_translation' }, button), false);
  assert.equal(canReload({ language: 'dual', source: 'converted' }, button), false);
  assert.equal(canReload({ language: 'ja', source: 'local' }, null), false, '버튼이 없으면 null 로 다시 불러오지 않습니다');
});

test('표시 설정 적용 핸들러는 동시 자막 설정이 바뀐 때만 재로드를 판단합니다', () => {
  const body = extractFunction('initSubtitleSettings');
  assert.match(body, /previousSettings\.showDualSubtitles/);
  assert.match(body, /_canReloadActiveSubtitle\(active, activeBtn\)/);
  assert.doesNotMatch(body, /await loadSubtitle\(active\.language, active\.filename, activeBtn\);\s*\}\s*\}\s*_showPopupToast/);
});

// ─── 녹음 저장 실패 배너 ───

test('다른 세션의 백그라운드 작업이 있어도 녹음 저장 실패 배너를 지우지 않습니다', () => {
  const sent = [];
  const badge = element();
  const banner = element();
  const sandbox = load(['_syncPipelineActivityUI', '_getActiveBackgroundJob'], {
    _formatStatusText: (status) => status,
    _formatBackgroundJobMeta: () => '',
    escapeHtml: String,
    PROCESSING_STATUSES: new Set(['translating']),
    WAITING_PIPELINE_STATUSES: new Set(['queued']),
    _latestBackgroundJobs: [{ session_id: 'other', status: 'translating' }],
    _latestSessionItems: [],
    _latestRecordingState: { isRecording: false, recordingError: { sessionId: 'failed', message: '실패' } },
    chrome: { runtime: { sendMessage: (m) => { sent.push(m.type); return Promise.resolve(); } } },
    document: {
      getElementById: (id) => ({ statusBadge: badge, recordingErrorBanner: banner })[id] || element(),
    },
  });
  sandbox._syncPipelineActivityUI();
  assert.ok(sandbox._latestRecordingState.recordingError, '무관한 작업 때문에 오류가 지워지면 안 됩니다');
  assert.deepEqual(sent, []);

  // 오류가 난 세션 자체가 다시 처리 중이면 배너를 지웁니다.
  sandbox._latestBackgroundJobs = [{ session_id: 'failed', status: 'translating' }];
  sandbox._syncPipelineActivityUI();
  assert.equal(sandbox._latestRecordingState.recordingError, null);
  assert.deepEqual(sent, ['CLEAR_RECORDING_ERROR']);
});

// ─── 서버 요청 제한 시간과 겹침 방지 ───

test('fetchWithTimeout 은 signal 을 붙이고, 호출부가 준 signal 은 그대로 둡니다', async () => {
  const seen = [];
  const sandbox = load(['fetchWithTimeout'], {
    FETCH_TIMEOUT_MS: 8000,
    AbortSignal,
    fetch: async (url, options) => { seen.push(options); return {}; },
  });
  await sandbox.fetchWithTimeout('http://x/a', { cache: 'no-store' });
  assert.ok(seen[0].signal, '기본 제한 시간 신호가 붙어야 합니다');
  assert.equal(seen[0].cache, 'no-store');
  const own = new AbortController().signal;
  await sandbox.fetchWithTimeout('http://x/b', { signal: own });
  assert.equal(seen[1].signal, own);
});

test('refreshSessionList 는 앞 요청이 끝나기 전에 새 요청을 보내지 않습니다', async () => {
  let fetchCount = 0;
  let resolveFetch;
  const sandbox = load(['refreshSessionList', '_refreshSessionListOnce'], {
    _sessionListPromise: null,
    getApiBase: async () => 'http://x',
    fetchWithTimeout: () => {
      fetchCount += 1;
      return new Promise((resolve) => { resolveFetch = resolve; });
    },
    document: { getElementById: () => element({ hidden: true }) },
    _lastSessionListHtml: '',
    _latestSessionItems: [],
    _serverErrorMessage: () => '오류',
    escapeHtml: String,
    refreshBackgroundJobs: async () => {},
    checkBackendConnection() {},
  });
  const a = sandbox.refreshSessionList();
  const b = sandbox.refreshSessionList();
  await new Promise((resolve) => setTimeout(resolve, 10));
  assert.equal(fetchCount, 1);
  assert.equal(a, b, '같은 요청을 함께 기다려야 합니다');
  resolveFetch({ ok: false, status: 500, json: async () => ({}) });
  await a;
  sandbox.refreshSessionList();
  await new Promise((resolve) => setTimeout(resolve, 10));
  assert.equal(fetchCount, 2, '끝난 뒤에는 새 요청을 보냅니다');
});

test('녹음 기록 폴링 경로의 fetch 에는 모두 제한 시간이 붙습니다', () => {
  for (const name of ['_refreshSessionListOnce', '_refreshBackgroundJobsOnce']) {
    const body = extractFunction(name);
    assert.doesNotMatch(body, /(?<![\w.])fetch\(/, `${name} 에 제한 시간 없는 fetch 가 있습니다`);
    assert.match(body, /fetchWithTimeout\(/);
  }
  const engineFetches = ENGINE.match(/(?<![\w.])fetch\(/g) || [];
  assert.equal(engineFetches.length, 0, 'engine-settings.js 의 요청에도 제한 시간이 필요합니다');
});

test('소스 필터 클릭은 캐시를 쓰고 자막 탭 진입은 TTL 캐시를 씁니다', () => {
  const filter = POPUP.match(/_subtitleFilter = btn\.dataset\.filter;[\s\S]{0,200}/)[0];
  assert.match(filter, /refreshSubtitleList\(\{ useCache: true \}\)/);
  assert.match(POPUP, /refreshSubtitleList\(\{ useCache: true, maxAgeMs: SUBTITLE_LIST_CACHE_TTL_MS \}\)/);
});

// ─── 시청 카드 문맥 ───

test('initWatchCard 는 speechBlocked 를 지우지 않고 문맥을 병합합니다', () => {
  const body = extractFunction('initWatchCard');
  assert.match(body, /Object\.assign\(_watchCardContext, \{/);
  assert.doesNotMatch(body, /_watchCardContext = \{/);
});

// ─── 엔진 설정 ───

test('클라우드 전용 서버에서 음성 인식이 꺼져 있으면 고를 수 없는 로컬 MLX 를 선택값으로 보이지 않습니다', () => {
  const { sttProviderView } = load(['sttProviderView'], {}, ENGINE);
  const off = sttProviderView({
    cloud_only: true, allow_gcp_free_trial_speech: false, stt_engine: 'mlx', ai_enabled: false,
  });
  assert.equal(off.selected, '');
  assert.equal(off.mlxHidden, true);
  assert.equal(off.speechOff, true);

  const on = sttProviderView({
    cloud_only: true, allow_gcp_free_trial_speech: true, google_cloud_translation_available: true,
    stt_engine: 'google_cloud_speech', ai_enabled: false,
  });
  assert.equal(on.selected, 'google_cloud_speech');
  assert.equal(on.googleDisabled, false);

  const local = sttProviderView({ cloud_only: false, stt_engine: 'mlx', ai_enabled: true });
  assert.equal(local.selected, 'mlx');
  assert.equal(local.mlxDisabled, false);
});

// ─── GCP 무료 체험 만료일 ───

test('만료일 저장: 빈 값은 지움 확인이 필요하고 날짜 형식이 아니면 보내지 않습니다', () => {
  const { _buildGcpTrialPayload: build, _gcpLifecycleErrorText: errorText } = load(
    ['_buildGcpTrialPayload', '_gcpLifecycleErrorText'],
  );
  assert.equal(build('abc', '').error?.includes('YYYY-MM-DD'), true);
  assert.ok(build('2026-13-45', '').error, '존재하지 않는 날짜는 보내지 않습니다');
  assert.equal(build('2026-12-31', '').error, undefined);
  assert.equal(build('2026-12-31', '').trial_end_date, '2026-12-31');

  const cleared = build('', '');
  assert.equal(cleared.clearsEndDate, true);
  assert.equal(cleared.trial_end_date, '');
  assert.equal('credit_budget_usd' in cleared, false, '빈 예산이 0 으로 저장되면 안 됩니다');

  assert.equal(build('2026-12-31', '300').credit_budget_usd, 300);
  assert.equal(build('2026-12-31', '0').credit_budget_usd, 0, '명시한 0 은 그대로 보냅니다');

  assert.equal(errorText({ detail: '날짜 형식 오류' }, 422), '날짜 형식 오류');
  assert.equal(errorText({ detail: [{ msg: 'a' }, { msg: 'b' }] }, 422), 'a / b');
  assert.equal(errorText({}, 500), '저장 실패 (500)');
});

// ─── Drive·외부 주소 검증 ───

test('Drive 다운로드 주소는 https 이고 Google 호스트일 때만 허용합니다', () => {
  const helperNames = ['_isAllowedDriveUrl', '_isHttpUrl', '_isGoogleHttpsUrl'];
  const hosts = POPUP.match(/const DRIVE_DOWNLOAD_HOSTS = new Set\(\[[\s\S]*?\]\);/)[0];
  const sandbox = { URL };
  vm.createContext(sandbox);
  vm.runInContext(hosts + '\n' + helperNames.map((name) => extractFunction(name)).join('\n'), sandbox);

  assert.equal(sandbox._isAllowedDriveUrl('https://drive.google.com/uc?export=download&id=abc'), true);
  assert.equal(sandbox._isAllowedDriveUrl('https://drive.usercontent.google.com/download?id=abc'), true);
  assert.equal(sandbox._isAllowedDriveUrl('http://drive.google.com/uc?id=abc'), false);
  assert.equal(sandbox._isAllowedDriveUrl('https://localhost:8000/secret'), false);
  assert.equal(sandbox._isAllowedDriveUrl('https://drive.google.com.evil.example/x'), false);
  assert.equal(sandbox._isAllowedDriveUrl(''), false);

  assert.equal(sandbox._isHttpUrl('https://www.netflix.com/watch/1'), true);
  assert.equal(sandbox._isHttpUrl('javascript:alert(1)'), false);
  assert.equal(sandbox._isHttpUrl('chrome://extensions'), false);

  assert.equal(sandbox._isGoogleHttpsUrl('https://console.cloud.google.com/billing'), true);
  assert.equal(sandbox._isGoogleHttpsUrl('https://google.com.evil.example/'), false);
  assert.equal(sandbox._isGoogleHttpsUrl('http://console.cloud.google.com/'), false);
});

test('loadSubtitle 은 허용되지 않은 Drive 주소를 내려받지 않습니다', () => {
  const body = extractFunction('loadSubtitle');
  const guard = body.indexOf('_isAllowedDriveUrl(downloadUrl)');
  const download = body.indexOf('jimakuGDrive.downloadSubtitle(downloadUrl)');
  assert.ok(guard > 0 && download > guard, '다운로드 전에 주소를 검사해야 합니다');
});

// ─── 상태 표 / 죽은 코드 ───

test('백엔드 ProcessingStatus 와 canceled 상태가 상태 문구 표에 모두 있습니다', () => {
  const schema = fs.readFileSync(path.join(EXT_DIR, '..', 'backend', 'app', 'models', 'schemas.py'), 'utf8');
  const block = schema.slice(schema.indexOf('class ProcessingStatus'), schema.indexOf('# ─── 녹음 관련'));
  const statuses = [...block.matchAll(/^\s{4}(\w+) = "\1"/gm)].map((m) => m[1]);
  assert.ok(statuses.length > 15);
  const mapBlock = POPUP.match(/const STATUS_TEXT_MAP = \{[\s\S]*?\n\};/)[0];
  for (const status of [...statuses, 'canceled']) {
    assert.match(mapBlock, new RegExp(`\\b${status}:`), `${status} 문구가 없습니다`);
  }
});

test('백엔드에 대응 코드가 없는 Gemini 쿼터 보정 코드는 제거되었습니다', () => {
  assert.doesNotMatch(POPUP, /_enrichCloudProgress|_cloudProgressCache/);
});

// ─── 변환 작업 폴링 ───

test('변환 작업 폴링은 HTTP 오류가 이어지면 포기하고 저장된 작업을 지웁니다', () => {
  const body = extractFunction('initSubtitleConverter');
  assert.match(body, /MAX_CONVERSION_HTTP_FAILURES/);
  assert.match(body, /httpFailures >= MAX_CONVERSION_HTTP_FAILURES/);
  assert.match(body, /httpError\.httpStatus = response\.status/);
});

test('변환 완료 후 별도 다운로드 안내를 보존하고 이전 서버의 응답도 표시합니다', () => {
  const popup = load(['showCompletedConversion'], {
    _convertedDualSubtitle: null,
    progressBar: element(),
    statusText: element(),
    resultTitle: element(),
    resultContainer: element({ hidden: true }),
    dropText: element(),
  });
  const data = { filename: 'episode.01', total_lines: 2, dual_content: '하나 / 一' };
  const detail = '기존 동명 파일은 그대로 두었습니다. 작업 결과를 별도로 다운로드하세요.';
  popup.showCompletedConversion({ ...data, detail });
  assert.equal(popup.statusText.textContent, detail);
  assert.equal(popup.resultContainer.hidden, false);
  assert.equal(popup._convertedDualSubtitle.dual_content, data.dual_content);
  popup.showCompletedConversion(data);
  assert.match(popup.statusText.textContent, /2개 대사 변환 완료/);
});

// ─── 영상 파일 작업 ───

function videoFileHarness({ saved, responses }) {
  const handlers = {};
  const timers = [];
  const timerFns = [];
  const removed = [];
  const el = (extra = {}) => ({
    hidden: false, disabled: false, textContent: '', value: '', files: [], open: true,
    addEventListener: () => {},
    replaceChildren() {}, append() {}, focus() {}, reset() {},
    ...extra,
  });
  const panel = el({ addEventListener: (type, fn) => { handlers[`panel:${type}`] = fn; } });
  const another = el({ addEventListener: (type, fn) => { handlers[`another:${type}`] = fn; } });
  const elements = {
    fileTool: panel, anotherFileJob: another, fileJobStatus: el(), videoFileForm: el(),
  };
  const calls = [];
  const sandbox = {
    document: { getElementById: (id) => elements[id] || el() },
    chrome: {
      storage: {
        local: {
          get: async () => ({ jimakuVideoFileJob: saved }),
          remove: async (key) => { removed.push(key); },
          set: async () => {},
        },
      },
    },
    getApiBase: async () => 'http://server',
    STATUS_TEXT_MAP: {},
    SELECTIVE_LANGUAGE_LABELS: {},
    FETCH_TIMEOUT_MS: 8000,
    AbortSignal, FormData, URLSearchParams, encodeURIComponent,
    fetch: async (url) => {
      calls.push(url);
      const next = responses.shift();
      return { ok: next.status < 400, status: next.status, json: async () => next.body || {} };
    },
    setTimeout: (fn, ms) => { timers.push(ms); timerFns.push(fn); return timers.length; },
    clearTimeout() {},
  };
  vm.createContext(sandbox);
  vm.runInContext(VIDEO_FILE, sandbox);
  return { handlers, timers, timerFns, removed, elements, calls };
}

test('영상 작업 상태가 404 이면 저장된 작업을 지우고 폴링을 멈춥니다', async () => {
  const { handlers, timers, removed, elements } = videoFileHarness({
    saved: { base: 'http://server', session: 's1' },
    responses: [{ status: 404, body: { detail: 'not found' } }],
  });
  await handlers['panel:toggle']();
  assert.deepEqual(removed, ['jimakuVideoFileJob']);
  assert.deepEqual(timers, [], '404 뒤에는 다시 조회하지 않습니다');
  assert.equal(elements.videoFileForm.hidden, false, '새 작업을 시작할 수 있어야 합니다');
});

test('영상 작업 상태 서버 오류가 계속되면 5회째에 포기합니다', async () => {
  const responses = Array.from({ length: 6 }, () => ({ status: 500, body: { detail: '내부 오류' } }));
  const { handlers, timers, timerFns, removed } = videoFileHarness({
    saved: { base: 'http://server', session: 's1' },
    responses,
  });
  // 예약된 재조회를 직접 이어 줍니다. 5번 실패하면 더는 예약되지 않아야 합니다.
  await handlers['panel:toggle']();
  while (timerFns.length) await timerFns.shift()();
  assert.equal(timers.length, 4, '실패 5회 중 4번만 재조회를 예약합니다');
  assert.deepEqual(removed, ['jimakuVideoFileJob']);
});

test('다른 파일 버튼은 저장된 작업 키를 지웁니다', () => {
  const { handlers, removed } = videoFileHarness({ saved: null, responses: [] });
  handlers['another:click']();
  assert.deepEqual(removed, ['jimakuVideoFileJob']);
});

test('영상 작업 완료 응답에 subtitles 가 없어도 오류 없이 처리합니다', async () => {
  const { handlers, timers, removed } = videoFileHarness({
    saved: { base: 'http://server', session: 's1' },
    responses: [{ status: 200, body: { status: 'done', title: '제목' } }],
  });
  await handlers['panel:toggle']();
  assert.deepEqual(timers, []);
  assert.deepEqual(removed, []);
});

test('광고 문구가 남은 녹음은 제목 입력을 표시하고 갱신된 제목을 다시 그린다', async () => {
  const listEl = element();
  const item = { session_id: 's1', status: 'done', title: '나는 솔로 - 광고 후 계속됩니다' };
  const sandbox = load(['_refreshSessionListOnce'], {
    getApiBase: async () => 'http://x',
    fetchWithTimeout: async () => ({ ok: true, json: async () => [item] }),
    document: { getElementById: () => listEl },
    JimakuVideoState: require('../video-state.js'),
    _lastSessionListHtml: '',
    _latestSessionItems: [],
    _getSessionDisplayState: () => ({ statusClass: 'done', statusText: '완료', isProcessing: false }),
    _formatSessionMeta: () => '1시간 33분',
    _sessionErrorDetailHtml: () => '',
    _backgroundJobsLoaded: true,
    PROCESSING_STATUSES: new Set(),
    _serverErrorMessage: String,
    escapeHtml: String,
    refreshBackgroundJobs: async () => {},
    checkBackendConnection() {},
  });

  await sandbox._refreshSessionListOnce();
  assert.match(listEl.innerHTML, /제목 미확인/);
  assert.match(listEl.innerHTML, /btn-edit-session-title/);
  assert.doesNotMatch(listEl.innerHTML, /광고 후 계속됩니다/);

  item.title = '나는 솔로 185화 - 2025-01-22';
  await sandbox._refreshSessionListOnce();
  assert.match(listEl.innerHTML, /나는 솔로 185화 - 2025-01-22/);
  assert.doesNotMatch(listEl.innerHTML, /btn-edit-session-title/);
});

test('중간 녹음 폐기 확인창에서 취소하면 녹음을 유지하고 확인하면 같은 회차에만 요청한다', async () => {
  const calls = [];
  const button = element();
  let accept = false;
  const env = load(['stopRecordingFlow', '_manualStopConfirmMessage'], {
    document: {getElementById: () => button},
    sendMessage: async message => {
      calls.push(message);
      return {action: 'discard', sessionId: 'ep', watchedRatio: 0.5};
    },
    confirm: text => {
      assert.match(text, /50%/);
      assert.match(text, /폐기/);
      assert.match(text, /되돌릴 수 없습니다/);
      return accept;
    },
    _showPopupToast() {},
  });
  await env.stopRecordingFlow({currentSessionId: 'ep'});
  assert.equal(calls.length, 1);
  accept = true;
  await env.stopRecordingFlow({currentSessionId: 'other'});
  assert.equal(calls.length, 2);
  await env.stopRecordingFlow({currentSessionId: 'ep'});
  assert.deepEqual({...calls.at(-1)}, {target: 'background', type: 'STOP_RECORDING', action: 'discard', sessionId: 'ep'});
  assert.equal(button.disabled, false);
});
