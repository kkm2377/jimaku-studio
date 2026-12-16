const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const EXT_DIR = path.join(__dirname, '..');
const POPUP = fs.readFileSync(path.join(EXT_DIR, 'popup.js'), 'utf8');
const BACKGROUND = fs.readFileSync(path.join(EXT_DIR, 'background.js'), 'utf8');
const CSS = fs.readFileSync(path.join(EXT_DIR, 'popup.css'), 'utf8');

function extractFunction(name, source) {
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

function extractConst(name, source) {
  const match = new RegExp(`const ${name} = [\\s\\S]*?;\\n`).exec(source);
  assert.ok(match, `${name} 상수를 찾지 못했습니다`);
  return match[0];
}

// ─── C-1: canceled 상태 ───

function loadDisplay(extra = {}) {
  const sb = { _backgroundJobsLoaded: true, _latestBackgroundJobs: [], ...extra };
  vm.createContext(sb);
  vm.runInContext([
    extractConst('STATUS_TEXT_MAP', POPUP),
    extractConst('PROCESSING_STATUSES', POPUP).replace('const ', 'var '),
    extractFunction('_formatStatusText', POPUP),
    extractFunction('_isSessionReportedActive', POPUP),
    extractFunction('_isQueuedSession', POPUP),
    extractFunction('_getSessionDisplayState', POPUP),
  ].join('\n').replace('const STATUS_TEXT_MAP', 'var STATUS_TEXT_MAP'), sb);
  return sb;
}

test('C-1: canceled 세션은 진행 중이 아니고 문구가 취소됨이며 오류 색이 아닙니다', () => {
  const sb = loadDisplay();
  const state = sb._getSessionDisplayState({ session_id: 's1', status: 'canceled' });
  assert.equal(state.isProcessing, false);
  assert.equal(state.statusText, '취소됨');
  assert.notEqual(state.statusClass, 'error');
  assert.notEqual(state.statusClass, 'processing');
});

test('C-1: unknown 은 옛 서버 호환으로 그대로 오류 표시입니다', () => {
  const sb = loadDisplay();
  const state = sb._getSessionDisplayState({ session_id: 's1', status: 'unknown' });
  assert.equal(state.statusClass, 'error');
  assert.equal(state.statusText, '상태 확인 필요');
});

test('C-1: canceled 항목에는 이어서 다시 시도 버튼이 붙지 않습니다(unknown 과 동일)', () => {
  const gate = /item\.status === "error" \|\| item\.status === "incomplete"[^)]*\)/.exec(POPUP);
  assert.ok(gate, '재시도 조건을 찾지 못했습니다');
  assert.ok(!gate[0].includes('canceled'));
});

test('C-1: 감시 중이던 canceled 세션은 알림 없이 감시가 끝납니다', async () => {
  const notifications = [];
  let stored = { jimakuPipelineWatch: { s1: { addedAt: Date.now(), title: 't' } } };
  let alarmCleared = false;
  const sb = {
    Date, Object, Number, Set, Promise, console,
    chrome: {
      storage: {
        local: {
          get: async () => JSON.parse(JSON.stringify(stored)),
          set: async (v) => { stored = v; },
        },
      },
      alarms: { clear: async () => { alarmCleared = true; } },
    },
    _fetchPipelineStatus: async () => ({ status: 'canceled', detail: '' }),
    _showNotification: (...args) => notifications.push(args),
  };
  vm.createContext(sb);
  vm.runInContext([
    extractConst('PIPELINE_WATCH_ALARM', BACKGROUND),
    extractConst('PIPELINE_WATCH_STORAGE_KEY', BACKGROUND),
    extractConst('PIPELINE_WATCH_MAX_AGE_MS', BACKGROUND),
    extractConst('PIPELINE_WATCH_DONE_STATUSES', BACKGROUND),
    extractConst('PIPELINE_WATCH_IDLE_STATUSES', BACKGROUND),
    extractFunction('checkWatchedPipelines', BACKGROUND),
  ].join('\n'), sb);
  await vm.runInContext('checkWatchedPipelines()', sb);
  assert.deepEqual(stored.jimakuPipelineWatch, {});
  assert.equal(notifications.length, 0);
  assert.equal(alarmCleared, true);
});

// ─── C-2: 꺼진 스위치 대비 ───

function parseColor(hex) {
  const h = hex.replace('#', '');
  return [0, 2, 4].map((i) => parseInt(h.slice(i, i + 2), 16));
}
function luminance(hex) {
  const [r, g, b] = parseColor(hex).map((v) => {
    const c = v / 255;
    return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
  });
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}
function contrast(a, b) {
  const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x);
  return (hi + 0.05) / (lo + 0.05);
}
// light-dark(밝은값, 어두운값) 에서 밝은 모드 값을 읽고, var() 는 따라갑니다.
function lightValue(value, depth = 0) {
  assert.ok(depth < 6, '변수 순환');
  value = value.trim();
  const v = /^var\((--[\w-]+)\)$/.exec(value);
  if (v) {
    const def = new RegExp(`${v[1]}:\\s*([^;]+);`).exec(CSS);
    assert.ok(def, `${v[1]} 정의 없음`);
    return lightValue(def[1], depth + 1);
  }
  const ld = /^light-dark\(\s*([^,]+?)\s*,/.exec(value);
  if (ld) return lightValue(ld[1], depth + 1);
  assert.match(value, /^#[0-9a-f]{6}$/i, `해석할 수 없는 색: ${value}`);
  return value;
}
function ruleBody(selector) {
  const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  const m = new RegExp(`(?:^|\\n)${escaped} \\{([^}]*)\\}`).exec(CSS);
  assert.ok(m, `${selector} 규칙 없음`);
  return m[1];
}
function prop(body, name) {
  const m = new RegExp(`(?:^|;|\\s)${name}:\\s*([^;]+);`).exec(body);
  assert.ok(m, `${name} 없음`);
  return m[1];
}

test('C-2: 밝은 모드에서 꺼진 트랙은 배경과 3:1 이상 대비입니다', () => {
  const body = ruleBody('.toggle-slider');
  const track = lightValue(prop(body, 'background'));
  for (const bg of ['--canvas', '--surface']) {
    const bgColor = lightValue(`var(${bg})`);
    assert.ok(contrast(track, bgColor) >= 3, `${bg} 대비 ${contrast(track, bgColor).toFixed(2)}`);
  }
});

test('C-2: 꺼진 손잡이는 트랙과 3:1 이상 구분됩니다', () => {
  const track = lightValue(prop(ruleBody('.toggle-slider'), 'background'));
  const thumb = lightValue(prop(ruleBody('.toggle-slider::before'), 'background'));
  assert.ok(contrast(track, thumb) >= 3, `대비 ${contrast(track, thumb).toFixed(2)}`);
});
