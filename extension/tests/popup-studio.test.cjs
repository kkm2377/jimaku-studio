// 팝업 스튜디오: 화면의 버튼과 실제 동작이 엇갈리지 않게 합니다.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const src = fs.readFileSync(path.join(__dirname, '..', 'popup.js'), 'utf8');
const html = fs.readFileSync(path.join(__dirname, '..', 'popup.html'), 'utf8');

function readFn(name) {
  const start = src.search(new RegExp('(?:async )?function ' + name + '\\('));
  assert.ok(start >= 0, name);
  return src.slice(start, src.indexOf('\n}\n', start) + 3);
}

function liveUi(response, stop) {
  const messages = [];
  const listeners = {};
  const ui = {
    dataset: {},
    classList: { contains: key => key === 'stop' && stop },
    addEventListener(name, fn) { listeners[name] = fn; },
  };
  const env = {
    document: { getElementById: () => ui },
    chrome: { storage: { local: { get: async () => ({}), set: async () => {} } } },
    _liveActionBusy: false, _liveRefreshRevision: 0, _serverOfflineLock: false,
    _livePreviewCache: null, _contextHintReady: Promise.resolve(), _watchCardContext: {},
    _currentLiveChoice: () => ({}), _showPopupToast() {}, _setLiveTranslationStatus() {},
    _renderLiveTranslationPreview() {}, _renderLiveTranslationState() {}, setInterval() {},
    _refreshLiveTranslation: async () => null,
    sendMessage: async ({ type }) => {
      messages.push(type);
      return type === 'GET_LIVE_TRANSLATION_STATE' ? response : { ok: true };
    },
  };
  vm.createContext(env);
  vm.runInContext(readFn('_isLiveTranslationRunning') + readFn('_initSubtitleTranslationPanel'), env);
  env._initSubtitleTranslationPanel({ id: 9 }, {});
  return { env, ui, messages, click: () => listeners.click() };
}

test('번역 종료를 누른 사이 작업이 사라져도 새 번역을 시작하지 않습니다', async () => {
  const live = liveUi({ state: null }, true);
  // 시청 중인 프로그램이 바뀌어 다음 영상에는 번역할 대본이 없습니다.
  live.env._renderLiveTranslationPreview = () => {
    live.ui.classList.contains = () => false;
    live.ui.disabled = true;
  };
  await live.click();
  assert.deepEqual(live.messages, ['GET_LIVE_TRANSLATION_STATE']);
  assert.equal(live.ui.disabled, true);
  assert.equal(live.env._liveActionBusy, false);
});

test('작업 상태 조회가 실패하면 요청을 다시 확인할 수 있고 번역을 시작하지 않습니다', async () => {
  const live = liveUi({ error: '응답 없음', errorCode: 'extension_message_failed' }, false);
  await live.click();
  assert.deepEqual(live.messages, ['GET_LIVE_TRANSLATION_STATE']);
  assert.equal(live.ui.disabled, false);
});

test('번역 표시를 누른 사이 다른 작업이 시작되어도 중지하지 않습니다', async () => {
  const live = liveUi({ state: { status: 'running' } }, false);
  await live.click();
  assert.deepEqual(live.messages, ['GET_LIVE_TRANSLATION_STATE']);
});

test('버튼과 실제 작업이 일치하면 기존 시작·중지 메시지를 한 번씩 보냅니다', async () => {
  const start = liveUi({ state: null }, false);
  const stop = liveUi({ state: { status: 'done' } }, true);
  await start.click();
  await stop.click();
  assert.deepEqual(start.messages, ['GET_LIVE_TRANSLATION_STATE', 'START_LIVE_TRANSLATION']);
  assert.deepEqual(stop.messages, ['GET_LIVE_TRANSLATION_STATE', 'STOP_LIVE_TRANSLATION']);
});

test('폴링 응답을 기다리는 동안 불러온 자막 숨기기를 번역 시작으로 바꾸지 않습니다', async () => {
  const { ui, env } = liveUi({}, true);
  ui.dataset.recordedSubtitleActive = '1';
  env._getActiveSubtitleForTab = async () => ({ sessionId: 'session' });
  env._renderRecordedSubtitleActiveInLiveCard = () => {};
  vm.runInContext(readFn('_isRecordedSubtitleActive') + readFn('_refreshLiveTranslation'), env);
  const pending = env._refreshLiveTranslation(9, { tab: { id: 9 } });
  const pendingFlag = ui.dataset.recordedSubtitleActive;
  await pending;
  assert.equal(pendingFlag, '1');
});

test('빠른 이동 대상과 접근성 연결 ID는 모두 유일하고 실재합니다', () => {
  const ids = [...html.matchAll(/\bid="([^"]+)"/g)].map(m => m[1]);
  const targets = [...html.matchAll(/(?:data-jump|aria-controls|aria-labelledby|aria-describedby)="([^"]+)"/g)];
  assert.equal(ids.length, new Set(ids).size);
  assert.ok(targets.some(m => m[0].startsWith('data-jump')));
  for (const match of targets) {
    for (const id of match[1].split(/\s+/)) assert.ok(ids.includes(id), id);
  }
});

test('늦게 끝난 폴링이 새 작업 상태를 덮지 않습니다', async () => {
  const { env } = liveUi({ state: null }, false);
  let finish;
  env._getActiveSubtitleForTab = () => new Promise(resolve => { finish = resolve; });
  env._renderRecordedSubtitleActiveInLiveCard = () => assert.fail('이전 작업 표시');
  vm.runInContext(readFn('_isRecordedSubtitleActive') + readFn('_refreshLiveTranslation'), env);
  const stale = env._refreshLiveTranslation(9, { tab: { id: 9 } });
  env._liveRefreshRevision++;
  finish({ sessionId: 'old' });
  await stale;
});

test('부분 통계가 와도 번역을 끌 수 있고 잘못된 진행률을 노출하지 않습니다', () => {
  const elements = {};
  const env = {
    LIVE_TRANSLATION_STATUS_LABELS: { running: ['처리 중', 'processing'] },
    document: {
      getElementById(id) {
        return elements[id] ||= { style: {}, classList: { toggle() {} }, textContent: '' };
      },
    },
    _serverOfflineLock: true,
    _liveTargetLanguageLabel: () => '일본어',
    _setLiveTranslationStatus() {},
  };
  vm.createContext(env);
  vm.runInContext(readFn('_isLiveTranslationRunning') + readFn('_renderLiveTranslationState'), env);
  env._renderLiveTranslationState({ status: 'running', usage: { requests: 2 }, total: 5, translated: 0, progress: 158 });
  assert.equal(elements.btnLiveTranslate.disabled, false);
  assert.equal(elements.btnLiveTranslate.textContent, '번역 자막 끄기');
  assert.equal(elements.liveTranslationPct.textContent, '100%');
  assert.doesNotMatch(elements.liveTranslationUsage.textContent, /NaN|undefined/);
  env._renderLiveTranslationState({ status: 'running', total: 5, progress: 'NaN' });
  assert.equal(elements.liveTranslationProgress.hidden, true);
});

test('꺼진 서버에서 서비스 워커 응답까지 실패해도 시작 버튼 잠금은 유지됩니다', async () => {
  const btn = { disabled: true };
  const env = {
    _latestRecordingState: { isRecording: false }, _recordingActionBusy: false,
    _serverOfflineLock: true, getState: async () => ({ errorCode: 'extension_message_failed' }),
    document: { getElementById: () => btn },
  };
  vm.createContext(env);
  vm.runInContext(readFn('refreshState'), env);
  await env.refreshState();
  assert.equal(btn.disabled, true);
});
