// 팝업 UI 2단계: 문구·표시 변경의 회귀 테스트
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const EXT = path.join(__dirname, '..');
const ENGINE = fs.readFileSync(path.join(EXT, 'engine-settings.js'), 'utf8');
const POPUP = fs.readFileSync(path.join(EXT, 'popup.js'), 'utf8');

function engine(expr) {
  return vm.runInNewContext(`${ENGINE}\n${expr}`, {});
}

test('OpenCode Go 리셋 시각이 읽을 수 없는 값이면 "Invalid Date" 를 보이지 않습니다', () => {
  const tip = engine(`formatOpenCodeGoUsageTooltip({ available: true,
    rolling: { percent: 20, resets_at: '5시간 뒤' }, weekly: { percent: 13, resets_at: 'soon' } })`);
  assert.ok(!/Invalid Date/.test(tip), tip);
  assert.match(tip, /5시간 잔여: 80%/);
  const line = engine(`formatOpenCodeGoUsage({ available: true, rolling: { percent: 20, resets_at: 'x' } })`);
  assert.equal(line, 'OpenCode Go 잔여 · 5h 80%');
});

test('리셋 시각이 에포크 초 숫자여도 읽습니다', () => {
  const tip = engine(`formatOpenCodeGoUsageTooltip({ available: true,
    rolling: { percent: 20, resets_at: 1790000000 } })`);
  assert.ok(!/Invalid Date/.test(tip), tip);
  assert.match(tip, /리셋: /);
});

test('라이브 번역 폴링은 시작 요청이 진행 중이면 화면을 건드리지 않습니다', async () => {
  const start = POPUP.indexOf('let _liveActionBusy');
  assert.ok(start >= 0, '_liveActionBusy 가 있어야 합니다');
  const end = POPUP.indexOf('\n}\n', POPUP.indexOf('function _pollLiveTranslationTick')) + 3;
  let refreshed = 0;
  const sandbox = { _refreshLiveTranslation: async () => { refreshed += 1; return null; } };
  vm.createContext(sandbox);
  vm.runInContext(`${POPUP.slice(start, end)}\nglobalThis.busy = (v) => { _liveActionBusy = v; };`, sandbox);
  sandbox.busy(true);
  await sandbox._pollLiveTranslationTick({ id: 1 });
  assert.equal(refreshed, 0);
  sandbox.busy(false);
  await sandbox._pollLiveTranslationTick({ id: 1 });
  assert.equal(refreshed, 1);
});

test('크레딧 가드 안내는 서버가 stop 을 알리면 호출 중단으로, 필드가 없으면 로컬 전환으로 보입니다', () => {
  assert.match(ENGINE, /gcp_speech_guard_action === "stop"/);
  assert.match(ENGINE, /Cloud Speech 호출을 멈춥니다\. 녹음은 보관됩니다\./);
  assert.match(ENGINE, /자동으로 로컬 MLX로 전환됩니다/);
});

test('상태 문구는 대시보드와 같은 용어를 씁니다', () => {
  const m = vm.runInNewContext(POPUP.slice(POPUP.indexOf('const STATUS_TEXT_MAP'), POPUP.indexOf('};', POPUP.indexOf('const STATUS_TEXT_MAP')) + 2) + '\nSTATUS_TEXT_MAP', {});
  assert.equal(m.waiting_stt, '음성 인식 대기');
  assert.equal(m.stt_processing, '음성 인식 중');
  assert.equal(m.waiting_ko_correction, '한국어 교정 대기');
  assert.equal(m.reviewing_ko, '한국어 교정 중');
  assert.equal(m.reviewing, '일본어 교정 중');
  assert.equal(m.ready, '자동 처리 꺼짐');
});

test('팝업은 alert() 를 쓰지 않고, 되돌릴 수 없는 동작에는 confirm() 을 남깁니다', () => {
  assert.ok(!/(?<![\w.])alert\(/.test(POPUP.replace(/\/\/.*$/gm, '')));
  assert.ok((POPUP.match(/(?<![\w.])confirm\(/g) || []).length >= 3);
});
