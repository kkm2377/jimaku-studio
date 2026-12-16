const JimakuVideoState = require("../video-state.js");
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(require('node:path').join(__dirname, '../background.js'), 'utf8');
function setup() {
  const ctx = {
    URL, console, AbortSignal, RECORDING_CONTROL_TIMEOUT_MS: 1000,
    state: { isRecording: true, currentSessionId: 's1', currentTabId: 1, currentUrl: 'https://www.netflix.com/watch/116', _title: 'Netflix' },
    liveTranslations: new Map(),
    _activeTitleRefreshes: new Set(),
    patches: [], reads: 0,
    setTimeout: (fn) => { fn(); },
    _ensureCurrentContentScriptVersion: async () => {},
    _isNetflixRecordingUrl: (url) => new URL(url).hostname.endsWith('netflix.com'),
    _resolveRecordingTitle: async () => ++ctx.reads < 18 ? 'Netflix' : '작품 116화',
    serverFetch: async (url, options) => { ctx.patches.push(JSON.parse(options.body)); return { ok: true }; },
    requireOk: async (r) => { if (!r.ok) throw Error('HTTP 오류'); },
    chrome: { tabs: { get: async () => ({ url: ctx.state.currentUrl, title: 'Netflix', status: 'complete' }) }, storage: { local: { set: async () => {} } } },
  };
  vm.createContext(Object.assign(ctx, { JimakuVideoState }));
  for (const [start, end] of [
    ['function _normalizeRecordingTitle(', 'function _inferNextEpisodeTitle('],
    ['function _liveVideoFromUrl(', 'function _normalizeLanguage('],
    ['async function _publishRecordingTitle(', '// ─── 메시지 핸들러'],
  ]) vm.runInContext(source.slice(source.indexOf(start), source.indexOf(end, source.indexOf(start))), ctx);
  return ctx;
}
test('첫 녹음에서도 제목 재확인을 시작한다', () => {
  const start = source.slice(source.indexOf('async function startRecording('), source.indexOf('async function planManualStop('));
  assert.match(start, /_updateTitleWhenReady\(tabId, sessionId,/);
});
test('페이지 로딩 완료 후 늦게 나타난 제목도 갱신한다', async () => {
  const ctx = setup();
  await ctx._updateTitleWhenReady(1, 's1', ctx.state.currentUrl);
  assert.equal(ctx.state._title, '작품 116화');
  assert.equal(ctx.patches.length, 1);
});
test('회차 전환 뒤 이전 세션의 제목 요청은 무시한다', async () => {
  const ctx = setup();
  ctx.state.currentSessionId = 's2';
  ctx._resolveRecordingTitle = async () => '작품 117화';
  await ctx._updateTitleWhenReady(1, 's1', 'https://www.netflix.com/watch/116');
  assert.equal(ctx.patches.length, 0);
});
test('제목 응답을 기다리는 동안 영상이 바뀌면 저장하지 않는다', async () => {
  const ctx = setup();
  ctx._resolveRecordingTitle = async () => { ctx.state.currentUrl = 'https://www.netflix.com/watch/117'; return '작품 117화'; };
  await ctx._updateTitleWhenReady(1, 's1', ctx.state.currentUrl);
  assert.equal(ctx.patches.length, 0);
});
test('제목 저장 HTTP 실패는 성공으로 기록하지 않는다', async () => {
  const ctx = setup();
  ctx.serverFetch = async () => ({ ok: false });
  await assert.rejects(ctx._publishRecordingTitle('s1', '작품 116화'));
  assert.equal(ctx.state._title, 'Netflix');
});
test('실시간 제목은 같은 영상의 일반 제목만 복구한다', async () => {
  const ctx = setup();
  await ctx._refreshRecordingTitleFromLive(1, { service: 'netflix', videoId: '117' }, '작품 117화');
  assert.equal(ctx.patches.length, 0);
  await ctx._refreshRecordingTitleFromLive(1, { service: 'netflix', videoId: '116' }, '작품 116화');
  assert.equal(ctx.state._title, '작품 116화');
  await ctx._refreshRecordingTitleFromLive(1, { service: 'netflix', videoId: '116' }, '다른 제목');
  assert.equal(ctx.patches.length, 1);
});
test('제목 저장 중 다음 세션으로 전환해도 새 세션 상태를 덮지 않는다', async () => {
  const ctx = setup();
  ctx.serverFetch = async () => { ctx.state.currentSessionId = 's2'; ctx.state._title = '작품 117화'; return { ok: true }; };
  await ctx._publishRecordingTitle('s1', '작품 116화');
  assert.equal(ctx.state._title, '작품 117화');
});
test('일시적인 제목 조회 실패 후 재시도한다', async () => {
  const ctx = setup();
  let count = 0;
  ctx._resolveRecordingTitle = async () => { if (++count === 1) throw Error('일시 오류'); return '작품 116화'; };
  await ctx._updateTitleWhenReady(1, 's1', ctx.state.currentUrl);
  assert.equal(ctx.patches.length, 1);
});
test('작품명만 나온 넷플릭스 녹음은 뒤늦은 회차 제목을 기다린다', async () => {
  const ctx = setup();
  ctx.state._title = '私はSOLO';
  let count = 0;
  ctx._resolveRecordingTitle = async () => ++count < 3 ? '私はSOLO' : '私はSOLOエ ピ ソ ー ド 35 : 2022-03-09';
  await ctx._updateTitleWhenReady(1, 's1', ctx.state.currentUrl);
  assert.equal(ctx.state._title, '私はSOLOエ ピ ソ ー ド 35 : 2022-03-09');
  assert.equal(ctx.patches.length, 1);
});
test('넷플릭스 작품명만 있으면 재확인하고 회차 제목이 있으면 중단한다', () => {
  const ctx = setup();
  assert.equal(ctx._needsRecordingTitleRefresh('私はSOLO', ctx.state.currentUrl), true);
  assert.equal(ctx._needsRecordingTitleRefresh('私はSOLOエ ピ ソ ー ド 35 : 2022-03-09', ctx.state.currentUrl), false);
  assert.equal(ctx._needsRecordingTitleRefresh('영화 제목', 'https://www.tving.com/player/E1'), true);
});
test('다른 서비스에서도 뒤늦게 나타난 같은 작품의 회차 제목을 반영한다', async () => {
  for (const url of ['https://www.tving.com/player/E1', 'https://www.primevideo.com/detail/123']) {
    const ctx = setup();
    ctx.state.currentUrl = url;
    ctx.state._title = '새로운 작품';
    let count = 0;
    ctx._resolveRecordingTitle = async () => ++count < 3 ? '새로운 작품' : '새로운 작품 E03';
    await ctx._updateTitleWhenReady(1, 's1', url);
    assert.equal(ctx.state._title, '새로운 작품 E03');
  }
});
test('일반적인 회차 표기를 인식하고 제목 없는 영화는 바꾸지 않는다', async () => {
  const ctx = setup();
  for (const title of ['작품 제3회', '作品 第３話', 'Series E03', 'Series S02E04']) {
    assert.equal(ctx._recordingTitleHasEpisode(title), true, title);
  }
  ctx.state._title = '단편 영화';
  ctx._resolveRecordingTitle = async () => '단편 영화';
  await ctx._updateTitleWhenReady(1, 's1', ctx.state.currentUrl);
  assert.equal(ctx.state._title, '단편 영화');
  assert.equal(ctx.patches.length, 0);
});
test('다른 서비스에서도 페이지의 상세 제목을 조회하고 더 나은 탭 제목은 보존한다', async () => {
  const ctx = setup();
  const start = source.indexOf('async function _resolveRecordingTitle(');
  const end = source.indexOf('async function _storeActiveSubtitleForTab(', start);
  ctx._sendMessageToMainFrame = async () => ({ title: '다른 작품 제3회', source: 'player' });
  vm.runInContext(source.slice(start, end), ctx);
  assert.equal(await ctx._resolveRecordingTitle(1, '다른 작품', '다른 작품', 'https://www.tving.com/player/E1'), '다른 작품 제3회');
  ctx._sendMessageToMainFrame = async () => ({ title: '다른 작품', source: 'player' });
  assert.equal(await ctx._resolveRecordingTitle(1, '다른 작품 제3회', '다른 작품 제3회', 'https://www.tving.com/player/E1'), '다른 작품 제3회');
});
test('같은 영상의 실시간 제목에 회차가 있으면 작품명만 있던 녹음 제목을 보완한다', async () => {
  const ctx = setup();
  ctx.state._title = '私はSOLO';
  await ctx._refreshRecordingTitleFromLive(1, { service: 'netflix', videoId: '116' }, '私はSOLOエ ピ ソ ー ド 35 : 2022-03-09');
  assert.equal(ctx.state._title, '私はSOLOエ ピ ソ ー ド 35 : 2022-03-09');
});
test('다른 작품 제목에 기존 작품명이 포함돼도 바꾸지 않는다', async () => {
  const ctx = setup();
  ctx.state._title = '작품';
  await ctx._refreshRecordingTitleFromLive(1, { service: 'netflix', videoId: '116' }, '다른 작품 2화');
  assert.equal(ctx.state._title, '작품');
  assert.equal(ctx.patches.length, 0);
});
test('상세 회차 제목을 작품명만으로 덮어쓰지 않는다', async () => {
  const ctx = setup();
  ctx.state._title = '私はSOLOエ ピ ソ ー ド 35 : 2022-03-09';
  assert.equal(await ctx._publishRecordingTitle('s1', '私はSOLO'), false);
  assert.equal(ctx.patches.length, 0);
});
test('회차 전환에서 추정한 제목을 실제 회차 제목으로 바로잡는다', async () => {
  const ctx = setup();
  ctx.state._title = '작품 에피소드 36';
  ctx.state._titleInferred = true;
  ctx._resolveRecordingTitle = async () => '작품 에피소드 36 : 상세 제목';
  await ctx._updateTitleWhenReady(1, 's1', ctx.state.currentUrl);
  assert.equal(ctx.state._title, '작품 에피소드 36 : 상세 제목');
});
test('추정 회차 제목이 반복돼도 나중에 나온 실제 상세 제목을 기다린다', async () => {
  const ctx = setup();
  ctx.state._title = '작품 에피소드 38';
  ctx.state._titleInferred = true;
  let count = 0;
  ctx._resolveRecordingTitle = async () => ++count < 4 ? '작품 에피소드 38' : '작품エ ピ ソ ー ド 38 : 2022-03-30';
  await ctx._updateTitleWhenReady(1, 's1', ctx.state.currentUrl);
  assert.equal(ctx.state._title, '작품エ ピ ソ ー ド 38 : 2022-03-30');
  assert.equal(ctx.state._titleInferred, false);
  assert.equal(ctx.patches.length, 1);
});
test('회차만 있는 중간 제목이 나와도 뒤늦은 상세 제목을 기다린다', async () => {
  const ctx = setup();
  ctx.state._title = '작품 에피소드 38';
  ctx.state._titleInferred = true;
  let count = 0;
  ctx._resolveRecordingTitle = async () => ++count < 3 ? '작품エ ピ ソ ー ド 38' : '작품エ ピ ソ ー ド 38 : 2022-03-30';
  await ctx._updateTitleWhenReady(1, 's1', ctx.state.currentUrl);
  assert.equal(ctx.state._title, '작품エ ピ ソ ー ド 38 : 2022-03-30');
  assert.equal(ctx.state._titleInferred, false);
});
test('추정 제목은 이전 회차의 늦은 페이지 제목으로 바뀌지 않는다', async () => {
  const ctx = setup();
  ctx.state._title = '작품 에피소드 38';
  ctx.state._titleInferred = true;
  let count = 0;
  ctx._resolveRecordingTitle = async () => ++count < 4 ? '작품エピソード 37 : 이전 회차' : '작품エピソード 38 : 실제 회차';
  await ctx._updateTitleWhenReady(1, 's1', ctx.state.currentUrl);
  assert.equal(ctx.state._title, '작품エピソード 38 : 실제 회차');
  assert.equal(ctx.patches.length, 1);
});
test('같은 영상에 이미 확보한 실시간 제목을 추정 제목에 반영한다', async () => {
  const ctx = setup();
  ctx.state._title = '작품 에피소드 38';
  ctx.state._titleInferred = true;
  ctx.liveTranslations.set(1, { service: 'netflix', videoId: '116', title: '작품エピソード 38 : 실제 회차' });
  await ctx._refreshRecordingTitleFromCurrentLive(1);
  assert.equal(ctx.state._title, '작품エピソード 38 : 실제 회차');
  assert.equal(ctx.state._titleInferred, false);
});
test('다른 영상의 실시간 제목은 추정 제목에 적용하지 않는다', async () => {
  const ctx = setup();
  ctx.state._title = '작품 에피소드 38';
  ctx.state._titleInferred = true;
  ctx.liveTranslations.set(1, { service: 'netflix', videoId: '117', title: '작품エピソード 38 : 다른 영상' });
  await ctx._refreshRecordingTitleFromCurrentLive(1);
  assert.equal(ctx.state._title, '작품 에피소드 38');
  assert.equal(ctx.patches.length, 0);
});
test('종료 직전에도 추정 제목을 같은 회차의 상세 제목으로 보완한다', async () => {
  const ctx = setup();
  ctx.state._title = '작품 에피소드 38';
  ctx.state._titleInferred = true;
  ctx._resolveRecordingTitle = async () => '작품エピソード 38 : 실제 회차';
  assert.equal(await ctx._repairRecordingTitleBeforeFinalize('s1', 1), '작품エピソード 38 : 실제 회차');
  assert.equal(ctx.state._titleInferred, false);
});
test('회차 없이 계승된 작품명도 실제 회차 제목을 얻으면 추정 상태가 해제된다', async () => {
  const ctx = setup();
  ctx.state._title = '작품';
  ctx.state._titleInferred = true;
  ctx._resolveRecordingTitle = async () => '작품 4화';
  await ctx._updateTitleWhenReady(1, 's1', ctx.state.currentUrl);
  assert.equal(ctx.state._title, '작품 4화');
  assert.equal(ctx.state._titleInferred, false);
});
test('광고 건너뛰기가 꺼져 있어도 광고 종료 후 추정 제목을 재확인한다', async () => {
  const ctx = setup();
  ctx.state._title = '작품 에피소드 38';
  ctx.state._titleInferred = true;
  ctx.chrome.storage.local.get = async () => ({ adSkipSyncEnabled: false });
  let refreshed = 0;
  ctx._updateTitleWhenReady = async () => { refreshed++; };
  const start = source.indexOf('async function handleAdStateChanged(');
  const end = source.indexOf('chrome.runtime.onMessage.addListener', start);
  vm.runInContext(source.slice(start, end), ctx);
  await ctx.handleAdStateChanged({ transition: 'AD_EXITED', isAdPlaying: false }, 1);
  assert.equal(refreshed, 1);
});
test('같은 세션의 제목 재확인은 중복 실행하지 않고 종료 후 정리한다', async () => {
  const ctx = setup();
  let resume;
  ctx.setTimeout = fn => { resume = fn; };
  const pending = ctx._updateTitleWhenReady(1, 's1', ctx.state.currentUrl);
  await ctx._updateTitleWhenReady(1, 's1', ctx.state.currentUrl);
  assert.equal(ctx._activeTitleRefreshes.size, 1);
  ctx.state.isRecording = false;
  resume();
  await pending;
  assert.equal(ctx._activeTitleRefreshes.size, 0);
});
test('서비스 워커가 녹음 상태를 복원하면 추정 제목의 재확인도 복원한다', () => {
  const ctx = setup();
  const saved = { ...ctx.state, _title: '작품 에피소드 38', _titleInferred: true };
  ctx.JIMAKU_PENDING_VIDEO_END_KEY = 'pending';
  ctx.chrome.storage.local.get = (key, callback) => callback(key === 'jimakuState' ? { jimakuState: saved } : {});
  ctx.performHealthCheck = () => {};
  let refreshed = 0;
  ctx._updateTitleWhenReady = () => { refreshed++; };
  const start = source.indexOf('chrome.storage.local.get("jimakuState", (result) => {');
  vm.runInContext(source.slice(start), ctx);
  assert.equal(ctx.state._titleInferred, true);
  assert.equal(refreshed, 1);
});
test('회차 전환의 제목 재확인이 다른 작품으로 기존 제목을 덮지 않는다', async () => {
  const ctx = setup();
  ctx.state._title = '첫 작품 에피소드 2';
  ctx._resolveRecordingTitle = async () => '다른 작품 에피소드 3';
  await ctx._updateTitleWhenReady(1, 's1', ctx.state.currentUrl);
  assert.equal(ctx.state._title, '첫 작품 에피소드 2');
  assert.equal(ctx.patches.length, 0);
});
test('이미 확인한 회차 제목을 남아 있는 이전 회차 제목으로 바꾸지 않는다', async () => {
  const ctx = setup();
  ctx.state._title = '작품エピソード 38 : 실제 회차';
  ctx._resolveRecordingTitle = async () => '작품エピソード 37 : 이전 회차';
  await ctx._updateTitleWhenReady(1, 's1', ctx.state.currentUrl);
  assert.equal(ctx.state._title, '작품エピソード 38 : 실제 회차');
  assert.equal(ctx.patches.length, 0);
});
test('이미 확인한 상세 제목을 같은 회차의 다른 긴 문구로 바꾸지 않는다', async () => {
  const ctx = setup();
  ctx.state._title = '작품エピソード 38 : 원래 제목';
  ctx._resolveRecordingTitle = async () => '작품エピソード 38 : 관계없는 아주 긴 문구';
  await ctx._updateTitleWhenReady(1, 's1', ctx.state.currentUrl);
  assert.equal(ctx.state._title, '작품エピソード 38 : 원래 제목');
  assert.equal(ctx.patches.length, 0);
});
test('다른 영상에서 발견된 상세 제목은 녹음에 적용하지 않는다', async () => {
  const ctx = setup();
  ctx.state._title = '私はSOLO';
  ctx.chrome.tabs.get = async () => ({ url: 'https://www.netflix.com/watch/117', title: '나는 SOLO 36화' });
  await ctx._repairRecordingTitleBeforeFinalize('s1', 1);
  assert.equal(ctx.state._title, '私はSOLO');
  assert.equal(ctx.patches.length, 0);
});
test('프리롤 광고 대기 문구는 작품명으로 취급하지 않는다', () => {
  const ctx = setup();
  assert.equal(ctx._isGenericRecordingTitle('「 私はSOLO 」 は広 告 の後 に始 ま り ま す'), true);
  assert.equal(ctx._isGenericRecordingTitle('광고 후 시작됩니다'), true);
  assert.equal(ctx._isGenericRecordingTitle('This video will start after the ad'), true);
  assert.equal(ctx._isGenericRecordingTitle('私はSOLOエ ピ ソ ー ド 32 : 2022-02-16'), false);
});
test('광고 중 시작한 세션은 종료 직전 실제 작품명으로 복구한다', async () => {
  const ctx = setup();
  ctx.state._title = '「 私はSOLO 」 は広 告 の後 に始 ま り ま す';
  ctx._resolveRecordingTitle = async () => '私はSOLOエ ピ ソ ー ド 32 : 2022-02-16';
  const repaired = await ctx._repairRecordingTitleBeforeFinalize('s1', 1);
  assert.equal(repaired, '私はSOLOエ ピ ソ ー ド 32 : 2022-02-16');
  assert.equal(ctx.state._title, '私はSOLOエ ピ ソ ー ド 32 : 2022-02-16');
  assert.equal(ctx.patches.length, 1);
});
test('finalize 는 광고 제목을 복구한 뒤 세션을 닫는다', () => {
  assert.match(source, /_repairRecordingTitleBeforeFinalize\(sessionId, tabId\)/);
});

test('한글 서비스 이름은 실제 회차 제목으로 교체한다', async () => {
  const ctx = setup();
  ctx.state._title = '넷플릭스';
  await ctx._refreshRecordingTitleFromLive(1, { service: 'netflix', videoId: '116' }, '작품 116화');
  assert.equal(ctx.state._title, '작품 116화');
});

test('광고 후 계속됩니다 제목은 같은 영상의 종료 직전에 실제 회차명으로 복구한다', async () => {
  const ctx = setup();
  ctx.state._title = '나는 솔로 - 광고 후 계속됩니다';
  ctx._resolveRecordingTitle = async () => '나는 솔로 185화 - 2025-01-22';
  assert.equal(await ctx._repairRecordingTitleBeforeFinalize('s1', 1), '나는 솔로 185화 - 2025-01-22');
  assert.deepEqual(ctx.patches, [{ title: '나는 솔로 185화 - 2025-01-22' }]);
});

test('플레이어와 탭에 광고 제목만 있어도 세션 시작에 넘기지 않는다', async () => {
  const ctx = setup();
  const title = '나는 솔로 - 광고 후 계속됩니다';
  ctx._sendMessageToMainFrame = async () => ({ title });
  const start = source.indexOf('async function _resolveRecordingTitle(');
  vm.runInContext(source.slice(start, source.indexOf('async function _storeActiveSubtitleForTab(', start)), ctx);
  assert.equal(await ctx._resolveRecordingTitle(1, title, title, ctx.state.currentUrl), '');
  assert.equal(await ctx._resolveRecordingTitle(1, title, '나는 솔로 185화', ctx.state.currentUrl), '나는 솔로 185화');
});
