const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const SOURCE = fs.readFileSync(path.join(__dirname, '..', 'background.js'), 'utf8');

function extractFunction(name) {
  const start = SOURCE.search(new RegExp(`(?:async )?function ${name}\\(`));
  assert.ok(start >= 0, name);
  const rest = SOURCE.slice(start);
  const next = rest.slice(1).search(/\n(?:async )?function /);
  return next < 0 ? rest : rest.slice(0, next + 1);
}

function pollEnvironment({ status = 'running', jobId = 'tving_E1_ko_ko', cueCount = 40,
  grown = 40, responseStatus = 200, restartError = '', replaceDuringFetch = false } = {}) {
  const entry = {
    tabId: 7, videoId: 'E1', service: 'tving', engine: 'local',
    sourceLanguage: 'ko', targetLanguage: 'ko', contextHint: '힌트',
    jobId, cueCount, revision: 3, status, restarted: false,
  };
  const starts = [];
  const schedules = [];
  const replacement = { ...entry, targetLanguage: 'ja', revision: 9 };
  const sandbox = {
    URLSearchParams,
    console: { warn() {} },
    liveTranslations: new Map([[7, entry]]),
    TVING_CUE_GROWTH_RESEND: 20,
    TVING_DONE_RECHECK_MS: 10000,
    chrome: { tabs: { sendMessage: async () => ({ videoId: 'E1', subtitleCueCount: grown }) } },
    stopLiveTranslation: (tabId) => sandbox.liveTranslations.delete(tabId),
    startLiveTranslation: async (tabId, options) => {
      starts.push({ tabId, ...options });
      return restartError ? { error: restartError } : { ok: true };
    },
    serverFetch: async () => {
      if (replaceDuringFetch) sandbox.liveTranslations.set(7, replacement);
      return { ok: responseStatus === 200, status: responseStatus, json: async () => ({ status: 'done' }) };
    },
    _applyLiveTranslationPayload: async (current, data) => { Object.assign(current, data); },
    _scheduleLiveTranslationPoll: (...args) => schedules.push(args),
  };
  vm.createContext(sandbox);
  // 재개 헬퍼가 분리되어 있으면 함께 실행합니다.
  const helpers = SOURCE.includes('function _restartLiveTranslation(')
    ? extractFunction('_restartLiveTranslation') : '';
  vm.runInContext(`${helpers}\n${extractFunction('_pollLiveTranslation')}`, sandbox);
  return { sandbox, entry, replacement, starts, schedules, poll: () => sandbox._pollLiveTranslation(7) };
}

test('티빙 자막 증가 시 선택한 언어로 이어서 번역합니다', async () => {
  const env = pollEnvironment({ grown: 60 });
  await env.poll();
  assert.equal(env.starts[0].sourceLanguage, 'ko');
  assert.equal(env.starts[0].targetLanguage, 'ko');
});

test('서버 재시작 후에도 선택한 언어를 유지합니다', async () => {
  const env = pollEnvironment({ responseStatus: 404 });
  await env.poll();
  assert.equal(env.starts[0].targetLanguage, 'ko');
  assert.equal(env.starts[0].restarted, true);
});

test('완료 뒤 20개 미만의 마지막 티빙 자막도 갱신합니다', async () => {
  const env = pollEnvironment({ status: 'done', grown: 43 });
  await env.poll();
  assert.equal(env.starts.length, 1);
});

test('공식 자막을 그대로 표시할 때도 새 티빙 자막을 갱신합니다', async () => {
  const env = pollEnvironment({ status: 'done', jobId: null, grown: 41 });
  await env.poll();
  assert.equal(env.starts.length, 1);
});

test('공식 티빙 자막에 추가 대사가 없으면 다음 확인을 예약합니다', async () => {
  const env = pollEnvironment({ status: 'done', jobId: null });
  await env.poll();
  assert.equal(env.starts.length, 0);
  assert.equal(env.schedules[0][1], 10000);
});

test('자막 재전송 실패를 폴링 재시도 경로에 전달합니다', async () => {
  const env = pollEnvironment({ grown: 60, restartError: '연결 실패' });
  await assert.rejects(env.poll(), /연결 실패/);
});

test('이전 작업의 늦은 응답은 새 작업 상태를 갱신하지 않습니다', async () => {
  const env = pollEnvironment({ replaceDuringFetch: true });
  await env.poll();
  assert.equal(env.entry.status, 'running');
  assert.equal(env.sandbox.liveTranslations.get(7), env.replacement);
  assert.equal(env.schedules.length, 0);
});

test('API 폴백 상태는 서버가 실제 사용하는 엔진으로 표시합니다', async () => {
  const entry = { engine: 'api', status: 'queued' };
  const sandbox = {};
  vm.createContext(sandbox);
  vm.runInContext(extractFunction('_applyLiveTranslationPayload'), sandbox);
  await sandbox._applyLiveTranslationPayload(entry, { engine: 'local', status: 'running' });
  assert.equal(entry.engine, 'local');
});

function applyEnvironment({ replaceBeforeSend = false, replaceDuringSend = false } = {}) {
  const entry = {
    tabId: 7, service: 'tving', videoId: 'E1', title: '제목',
    subtitleKey: 'live:tving:E1:ko:ko', targetLanguage: 'ko',
    revision: -1, status: 'running',
  };
  const replacement = { ...entry, revision: 9 };
  const sent = [];
  const stored = [];
  const sandbox = {
    console: { warn() {} },
    liveTranslations: new Map([[7, entry]]),
    LIVE_SUBTITLE_SERVICES: { tving: { url: () => 'https://www.tving.com/player/E1' } },
    chrome: { storage: { local: { get: async () => {
      if (replaceBeforeSend) sandbox.liveTranslations.set(7, replacement);
      return {};
    } } } },
    _sendMessageToMainFrame: async (_tabId, message) => {
      sent.push(message);
      if (replaceDuringSend) sandbox.liveTranslations.set(7, replacement);
      return { status: 'ok' };
    },
    _storeActiveSubtitleForTab: async () => { stored.push(1); },
    stopLiveTranslation: (tabId) => sandbox.liveTranslations.delete(tabId),
  };
  vm.createContext(sandbox);
  vm.runInContext(extractFunction('_applyLiveTranslationPayload'), sandbox);
  const data = {
    status: 'running', revision: 4, detail: '',
    content: '1\n00:00:01,000 --> 00:00:02,000\n대사\n',
  };
  return { sandbox, entry, sent, stored, data, apply: () => sandbox._applyLiveTranslationPayload(entry, data) };
}

test('이중 자막 원문은 첫 전송에만 포함합니다', async () => {
  const env = applyEnvironment({});
  env.entry.showDualSource = true;
  env.entry.sourceSrt = '원문 자막';
  await env.apply();
  assert.equal(env.sent[0].dualContent, '원문 자막');
  env.data.revision = 5;
  await env.apply();
  assert.equal(Object.hasOwn(env.sent[1], 'dualContent'), false);
});

test('전송 전에 교체된 작업은 화면에 보내지 않습니다', async () => {
  const env = applyEnvironment({ replaceBeforeSend: true });
  await env.apply();
  assert.equal(env.sent.length, 0, '이미 교체됐으면 전송 자체를 하면 안 됩니다');
  assert.equal(env.stored.length, 0);
});

test('전송 중에 교체된 작업은 저장·갱신하지 않습니다', async () => {
  const env = applyEnvironment({ replaceDuringSend: true });
  await env.apply();
  assert.equal(env.sent.length, 1);
  assert.equal(env.stored.length, 0, '교체된 뒤에는 활성 자막 저장을 하면 안 됩니다');
  assert.equal(env.entry.revision, -1, '교체된 항목의 revision을 갱신하면 안 됩니다');
});
