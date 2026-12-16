const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const EXT_DIR = path.join(__dirname, '..');
const POPUP = fs.readFileSync(path.join(EXT_DIR, 'popup.js'), 'utf8');
const ENGINE = fs.readFileSync(path.join(EXT_DIR, 'engine-settings.js'), 'utf8');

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

function load(names, globals = {}) {
  const sandbox = { ...globals };
  vm.createContext(sandbox);
  vm.runInContext(names.map((n) => extractFunction(n)).join('\n'), sandbox);
  return sandbox;
}

function classList(initial = []) {
  const set = new Set(initial);
  return { contains: (c) => set.has(c), add: (c) => set.add(c), remove: (c) => set.delete(c) };
}

test('H-1: 서버가 돌아오면 잠겼던 자막 번역 버튼이 다시 켜집니다', () => {
  const live = { disabled: false, dataset: {}, classList: classList() };
  const els = {
    btnLiveTranslate: live,
    btnRecord: { disabled: false },
    offlineActionNote: { hidden: true },
    serverOfflineBanner: { hidden: true, querySelector: () => ({ textContent: '' }) },
    statusBadge: { textContent: '', className: '' },
  };
  const sb = {
    _latestRecordingState: { isRecording: false },
    _recordingActionBusy: false,
    _getActiveBackgroundJob: () => null,
    document: { getElementById: (id) => els[id] || null },
  };
  vm.createContext(sb);
  vm.runInContext('let _serverOfflineLock=false;' + extractFunction('_applyServerOfflineLock') + extractFunction('_setServerOfflineBanner'), sb);
  sb._setServerOfflineBanner(true, 'x');
  assert.equal(live.disabled, true);
  sb._setServerOfflineBanner(false);
  assert.equal(live.disabled, false);
  assert.equal(els.btnRecord.disabled, false);
});

test('H-1: 다른 이유로 잠긴 번역 버튼과 진행 중(.stop) 버튼은 풀지 않습니다', () => {
  const make = (extra) => ({ disabled: false, dataset: {}, classList: classList(), ...extra });
  for (const live of [make({ disabled: true }), make({ classList: classList(['stop']) })]) {
    const wasDisabled = live.disabled;
    const els = { btnLiveTranslate: live, btnRecord: {}, offlineActionNote: { hidden: true }, serverOfflineBanner: null, statusBadge: null };
    const sb = {
      _latestRecordingState: {}, _recordingActionBusy: false, _getActiveBackgroundJob: () => null,
      document: { getElementById: (id) => els[id] || null },
    };
    vm.createContext(sb);
    vm.runInContext('let _serverOfflineLock=false;' + extractFunction('_applyServerOfflineLock') + extractFunction('_setServerOfflineBanner'), sb);
    sb._setServerOfflineBanner(true);
    sb._setServerOfflineBanner(false);
    assert.equal(live.disabled, wasDisabled);
  }
});

test('H-2: 통신 실패로 시작이 끝나면 버튼이 시작 중에 남지 않습니다', async () => {
  const btn = { disabled: true, innerHTML: '시작 중...', textContent: '', classList: classList() };
  const sb = load(['refreshState'], {
    _latestRecordingState: { isRecording: false },
    _recordingActionBusy: false,
    getState: async () => ({ error: 'x', errorCode: 'extension_message_failed' }),
    document: { getElementById: () => btn },
  });
  await sb.refreshState();
  assert.equal(btn.disabled, false);
  assert.match(btn.innerHTML, /녹음 시작/);
});

test('H-3: 재시도 요청은 30초, 사용량 강제 갱신은 15초 제한을 씁니다', async () => {
  assert.match(POPUP, /RETRY_REQUEST_TIMEOUT_MS = 30000/);
  assert.match(POPUP, /\/api\/recording\/retry[\s\S]{0,250}RETRY_REQUEST_TIMEOUT_MS\)/);
  assert.match(ENGINE, /force_refresh=true[^\n]*force \? 15000 : undefined/);
});

test('H-4: 완료 처리 중 중지(skipped)는 오류 토스트가 아닙니다', () => {
  const body = extractFunction('stopRecordingFlow');
  const idx = body.indexOf('result?.skipped');
  assert.ok(idx > body.indexOf('result?.error'));
  assert.match(body.slice(idx, idx + 200), /_showPopupToast\("이미 녹음을 마무리하는 중입니다\."\)/);
});

test('H-5: Drive 메타데이터 탐색이 실패해도 로컬 자막 목록을 그립니다', async () => {
  const lists = [];
  const sb = {
    console, Promise, Date,
    _loadWatchHistory: async () => {},
    _getGDriveState: async () => ({ connected: true, folderId: 'f', metadataUrl: '' }),
    jimakuGDrive: {
      findMetadataInFolder: async () => { throw new Error('timeout'); },
      scanSubtitleFiles: async () => { throw new Error('x'); },
    },
    chrome: { storage: { local: { set() {} } } },
    getApiBase: async () => 'http://x',
    fetchWithTimeout: async () => ({ ok: true, json: async () => ({ subtitles: [{ filename: 'a.srt' }] }) }),
    _catalogMetaBySessionId: new Map(),
    _getSubtitleCatalog: () => ({ title: 't' }),
    _subtitleDataCache: null, _subtitleDataCachedAt: 0, _subtitleListSeq: 0,
    _subtitleFilter: 'all', _subtitleViewMode: 'grouped', _subtitleSearchQuery: '',
    _filterSubtitleBySearch: (x) => x,
    _getWatchRecordForSubtitle: () => null,
    _renderSubtitleItems: (_el, items) => lists.push(items.length),
    _restoreActiveSubtitleMarker: async () => {},
    _renderRecentWatchPanel: async () => {},
    _renderWatchCardResume: async () => {},
    document: { getElementById: () => ({ innerHTML: '' }) },
  };
  vm.createContext(sb);
  vm.runInContext(extractFunction('refreshSubtitleList'), sb);
  await sb.refreshSubtitleList();
  assert.ok(lists.length > 0 && lists.every((n) => n === 1), '로컬 자막이 그려져야 합니다');
});

test('H-6: 시청 기록 초기화는 확인을 받고 취소하면 지우지 않습니다', async () => {
  let answer = false;
  let touched = 0;
  const sb = load(['_resetWatchHistoryForSession'], {
    WATCH_HISTORY_STORAGE_KEY: 'k',
    _watchHistoryCache: {},
    confirm: () => answer,
    chrome: {
      storage: { local: { get: async () => { touched += 1; return {}; }, set: async () => { touched += 1; } } },
      tabs: { query: async () => [], sendMessage: async () => {} },
    },
    _showPopupToast() {},
    refreshSubtitleList: async () => {},
  });
  await sb._resetWatchHistoryForSession('abc');
  assert.equal(touched, 0);
  answer = true;
  await sb._resetWatchHistoryForSession('abc');
  assert.ok(touched > 0);
});
