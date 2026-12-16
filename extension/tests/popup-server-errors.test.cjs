const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const SOURCE = fs.readFileSync(path.join(__dirname, '..', 'popup.js'), 'utf8');

function extractFunction(name) {
  const match = new RegExp(`(?:async )?function ${name}\\(`).exec(SOURCE);
  assert.ok(match, name);
  let index = match.index + match[0].length;
  let parens = 1;
  while (parens > 0) {
    if (SOURCE[index] === '(') parens += 1;
    if (SOURCE[index] === ')') parens -= 1;
    index += 1;
  }
  const start = SOURCE.indexOf('{', index);
  let depth = 0;
  for (let cursor = start; cursor < SOURCE.length; cursor += 1) {
    if (SOURCE[cursor] === '{') depth += 1;
    if (SOURCE[cursor] === '}') {
      depth -= 1;
      if (depth === 0) return SOURCE.slice(match.index, cursor + 1);
    }
  }
  throw new Error(name);
}

function runHelper(name, ...args) {
  const sandbox = {};
  vm.createContext(sandbox);
  return vm.runInContext(
    `${extractFunction(name)}; ${name}(${args.map((a) => JSON.stringify(a)).join(', ')});`,
    sandbox,
  );
}

test('서버 다운 시 원문 영어 오류 대신 한글 안내를 씁니다', () => {
  const message = runHelper('_serverErrorMessage', { message: 'Failed to fetch' });
  assert.ok(!/failed to fetch/i.test(message), '원문 영어 오류가 그대로 나가면 안 됩니다');
  assert.match(message, /서버/);
});

test('네트워크 net 오류도 한글 안내로 바뀝니다', () => {
  assert.match(runHelper('_serverErrorMessage', { message: 'net::ERR_CONNECTION_REFUSED' }), /서버/);
});

test('서버가 준 오류 문구는 그대로 씁니다', () => {
  assert.equal(
    runHelper('_serverErrorMessage', { message: '백그라운드 작업 조회 실패 (500)' }, '대체 문구'),
    '백그라운드 작업 조회 실패 (500)',
  );
});

test('빈 오류는 대체 문구를 씁니다', () => {
  assert.equal(runHelper('_serverErrorMessage', {}, '대체 문구'), '대체 문구');
});

test('세션 목록·백그라운드 목록 조회 실패에 한글 매핑을 씁니다', () => {
  const sessions = extractFunction('_refreshSessionListOnce');
  const jobs = extractFunction('_refreshBackgroundJobsOnce');
  assert.ok(sessions.includes('_serverErrorMessage('), '세션 목록 catch에 매핑이 필요합니다');
  assert.ok(jobs.includes('_serverErrorMessage('), '백그라운드 목록 catch에 매핑이 필요합니다');
});

test('세션 상태 텍스트는 이스케이프하고 진행률은 숫자로 클램프합니다', () => {
  const sessions = extractFunction('_refreshSessionListOnce');
  assert.ok(sessions.includes('escapeHtml(statusText)'), '서버가 준 status 원문 삽입을 막아야 합니다');
  assert.ok(sessions.includes('Math.min(100'), '진행률에 이상 문자열이 style에 들어가면 안 됩니다');
});

test('실패 기록에 오류 원인을 안전하게 표시합니다', () => {
  const sandbox = { escapeHtml: value => String(value).replaceAll('<', '&lt;').replaceAll('>', '&gt;') };
  vm.createContext(sandbox);
  vm.runInContext(`${extractFunction('_sessionErrorDetailHtml')}`, sandbox);
  assert.match(sandbox._sessionErrorDetailHtml({ status: 'error', detail: '<원인>' }), /&lt;원인&gt;/);
  assert.equal(sandbox._sessionErrorDetailHtml({ status: 'done', detail: '완료' }), '');
  assert.equal(sandbox._sessionErrorDetailHtml({ status: 'error', detail: '' }), '');
  assert.ok(extractFunction('_refreshSessionListOnce').includes('_sessionErrorDetailHtml(item)'));
});

test('content 주입 폴백에는 video-state.js가 함께 들어갑니다', () => {
  const alone = SOURCE.match(/files: \["content\.js"\]/g) || [];
  assert.equal(alone.length, 0, 'video-state.js 없이 content.js만 주입하면 영상종료 감지가 깨집니다');
  const together = SOURCE.match(/files: \["video-state\.js", "cc-sync\.js", "content\.js"\]/g) || [];
  assert.ok(together.length >= 2, '팝업 폴백 2곳 모두 video-state.js를 포함해야 합니다');
});

test('서버 오프라인 배너 함수가 DOM과 상태 뱃지를 올바르게 제어합니다', () => {
  const fnCode = `let _serverOfflineLock = false;\n${extractFunction('_applyServerOfflineLock')}\n${extractFunction('_setServerOfflineBanner')}`;
  assert.ok(fnCode.includes('serverOfflineBanner'), 'serverOfflineBanner 요소를 조작해야 합니다');
  assert.ok(fnCode.includes('서버 꺼짐'), '서버 오프라인 시 뱃지를 서버 꺼짐으로 설정해야 합니다');

  const bannerEl = { hidden: true, querySelector: () => ({ textContent: '' }) };
  const badgeEl = { textContent: '대기 중', className: 'status-badge' };
  const elements = {
    serverOfflineBanner: bannerEl,
    statusBadge: badgeEl,
  };

  const sandbox = {
    document: {
      getElementById: (id) => elements[id] || null,
    },
    _latestRecordingState: { isRecording: false },
    _getActiveBackgroundJob: () => null,
  };
  vm.createContext(sandbox);
  vm.runInContext(`${fnCode}; _setServerOfflineBanner(true, "테스트 에러");`, sandbox);

  assert.equal(bannerEl.hidden, false, '서버 오프라인 시 배너가 표시되어야 합니다');
  assert.equal(badgeEl.textContent, '서버 꺼짐', '뱃지가 서버 꺼짐으로 변경되어야 합니다');
  assert.equal(badgeEl.className, 'status-badge error', '뱃지 클래스가 error로 변경되어야 합니다');

  vm.runInContext('_setServerOfflineBanner(false);', sandbox);
  assert.equal(bannerEl.hidden, true, '서버 온라인 시 배너가 숨겨져야 합니다');
  assert.equal(badgeEl.textContent, '대기 중', '뱃지가 대기 중으로 복원되어야 합니다');
});

test('라이브 번역 실패 시 서버 미연결이면 배너를 표시하고 토스트를 띄웁니다', () => {
  assert.ok(SOURCE.includes('_setServerOfflineBanner(true)'), '번역 에러 시 배너 활성화가 연결되어야 합니다');
  assert.ok(SOURCE.includes('_showPopupToast('), '토스트 안내가 연결되어야 합니다');
});

