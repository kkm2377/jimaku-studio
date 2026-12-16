const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

function extractFunction(source, name) {
  const marker = `function ${name}(`;
  const start = source.indexOf(marker);
  assert.notEqual(start, -1, `${name} 함수를 찾지 못했습니다`);
  let depth = 0;
  for (let index = start; index < source.length; index += 1) {
    if (source[index] === '{') depth += 1;
    else if (source[index] === '}') {
      depth -= 1;
      if (depth === 0) return source.slice(start, index + 1);
    }
  }
  throw new Error(`${name} 함수의 끝을 찾지 못했습니다`);
}

test('GET_STATE는 녹음 상태만 반환하고 내부 키를 노출하지 않습니다', () => {
  const source = fs.readFileSync(path.join(__dirname, '..', 'background.js'), 'utf8');
  const body = extractFunction(source, '_publicRecordingState');
  const sandbox = {
    state: {
      isRecording: true,
      currentSessionId: 'session-1',
      currentTabId: 42,
      currentUrl: 'https://example.test/watch/1',
      chunkIndex: 3,
      recordingStartTime: 123456789,
      recordingError: { message: 'boom' },
      _selectiveLanguageEnabled: true,
      _turboSttEnabled: true,
      _turboApiKey: 'secret-key',
      _streamId: 'stream-secret',
      _title: '제목',
    },
  };
  vm.createContext(sandbox);
  const actual = vm.runInContext(`${body}; _publicRecordingState();`, sandbox);
  assert.deepEqual(Object.keys(actual).sort(), [
    'chunkIndex',
    'currentSessionId',
    'currentTabId',
    'currentUrl',
    'isAdPaused',
    'isRecording',
    'recordingError',
    'recordingStartTime',
    'skippedAdCount',
    'skippedAdDurationSeconds',
  ]);
  assert.equal(actual.isRecording, true);
  assert.equal(actual.isAdPaused, false);
  assert.equal(actual.skippedAdCount, 0);
  assert.equal(actual.skippedAdDurationSeconds, 0);
  assert.equal(actual.currentSessionId, 'session-1');
});

test('녹음 오류 해제는 모두 동일한 백그라운드 메시지 규격을 사용합니다', () => {
  const source = fs.readFileSync(path.join(__dirname, '..', 'popup.js'), 'utf8');
  const expected = /\{\s*target:\s*"background",\s*type:\s*"CLEAR_RECORDING_ERROR"\s*\}/g;
  const legacy = /\{\s*action:\s*"CLEAR_RECORDING_ERROR"\s*\}/g;
  assert.equal((source.match(expected) || []).length, 3);
  assert.equal(source.match(legacy), null);
});

test('handleAdStateChanged는 녹음 탭의 광고 진입/종료 시 offscreen 일시정지·재개와 프리롤 알람을 제어합니다', async () => {
  const source = fs.readFileSync(path.join(__dirname, '..', 'background.js'), 'utf8');
  const body = `async ${extractFunction(source, 'handleAdStateChanged')}`;
  const sentMessages = [];
  const clearedAlarms = [];
  const createdAlarms = [];
  let adSkipSyncEnabled = true;

  const sandbox = {
    FIRST_CHUNK_WATCHDOG_ALARM: 'firstChunkWatchdog',
    FIRST_CHUNK_TIMEOUT_MINUTES: 0.75,
    state: {
      isRecording: true,
      isAdPaused: false,
      skippedAdCount: 0,
      skippedAdDurationSeconds: 0,
      currentSessionId: 'session-ad-1',
      currentTabId: 77,
      chunkIndex: 0,
    },
    cancelPendingVideoEndFinalize() {},
    _needsRecordingTitleRefresh: () => false,
    _updateTitleWhenReady() {},
    chrome: {
      storage: {
        local: {
          get: async () => ({ adSkipSyncEnabled }),
          set: async () => {},
        },
      },
      alarms: {
        clear: async (name) => { clearedAlarms.push(name); },
        create: (name, opts) => { createdAlarms.push({ name, opts }); },
      },
      runtime: {
        sendMessage: async (msg) => { sentMessages.push(msg); return { ok: true }; },
      },
    },
  };
  vm.createContext(sandbox);
  vm.runInContext(body, sandbox);

  // 다른 탭에서 온 신호는 무시
  const ignored = await sandbox.handleAdStateChanged({ isAdPlaying: true }, 99);
  assert.equal(ignored.skipped, true);

  // 광고 진입 -> 일시정지 및 첫 청크 워치독 알람 해제
  const entered = await sandbox.handleAdStateChanged({ isAdPlaying: true, transition: 'AD_ENTERED' }, 77);
  assert.equal(entered.ok, true);
  assert.equal(entered.isAdPaused, true);
  assert.deepEqual(clearedAlarms, ['firstChunkWatchdog']);
  assert.equal(sentMessages[0].type, 'PAUSE_RECORDING_FOR_AD');

  // 광고 종료 -> 재개, 누적 통계 반영, 첫 청크 워치독 알람 재설정
  const exited = await sandbox.handleAdStateChanged({
    isAdPlaying: false,
    transition: 'AD_EXITED',
    skippedAdCount: 1,
    skippedAdDurationSeconds: 15,
  }, 77);
  assert.equal(exited.ok, true);
  assert.equal(exited.isAdPaused, false);
  assert.equal(exited.skippedAdCount, 1);
  assert.equal(exited.skippedAdDurationSeconds, 15);
  assert.equal(sentMessages[1].type, 'RESUME_RECORDING_FROM_AD');
  assert.equal(createdAlarms.length, 1);
  assert.equal(createdAlarms[0].name, 'firstChunkWatchdog');

  // 사용자가 토글을 끈 경우 새 광고 진입은 무시하지만, 이미 광고 일시정지 중이던 세션의 재개는 허용
  adSkipSyncEnabled = false;
  const disabledResult = await sandbox.handleAdStateChanged({ isAdPlaying: true }, 77);
  assert.equal(disabledResult.skipped, true);
  assert.equal(disabledResult.reason, 'ad_skip_disabled');

  sandbox.state.isAdPaused = true;
  const resumeWhenDisabled = await sandbox.handleAdStateChanged({ isAdPlaying: false, transition: 'AD_EXITED' }, 77);
  assert.equal(resumeWhenDisabled.ok, true);
  assert.equal(sandbox.state.isAdPaused, false);
});

test('팝업 refreshState는 광고 일시정지 배지와 광고 제외 통계를 표시합니다', async () => {
  const source = fs.readFileSync(path.join(__dirname, '..', 'popup.js'), 'utf8');
  const body = `async ${extractFunction(source, 'refreshState')}`;
  const elements = {
    btnRecord: { disabled: false, innerHTML: '', classList: { add() {}, remove() {} } },
    recordingInfo: { style: { display: 'none' } },
    statusBadge: { textContent: '', className: '' },
    recordingErrorBanner: { hidden: true },
    recordingErrorBannerText: { textContent: '' },
    sessionId: { textContent: '' },
    chunkCount: { textContent: '' },
    currentUrl: { textContent: '' },
    adSkipStatsRow: { style: { display: 'none' } },
    adSkipStatsValue: { textContent: '' },
  };
  let mockState = {
    isRecording: true,
    isAdPaused: true,
    skippedAdCount: 1,
    skippedAdDurationSeconds: 15,
    currentSessionId: 'session-1',
    chunkIndex: 2,
    currentUrl: 'https://www.netflix.com/watch/81234567',
    recordingStartTime: Date.now() - 60000,
  };
  const sandbox = {
    _latestRecordingState: {},
    _recordingActionBusy: false,
    _serverOfflineLock: false,
    document: {
      getElementById: (id) => elements[id] || null,
    },
    getState: async () => mockState,
    startRecordingTimer() {},
    stopRecordingTimer() {},
    _syncWatchCardWithRecordingState() {},
    _syncPipelineActivityUI() {},
  };
  vm.createContext(sandbox);
  vm.runInContext(body, sandbox);

  await sandbox.refreshState();
  assert.equal(elements.statusBadge.textContent, '광고 대기 중');
  assert.equal(elements.statusBadge.className, 'status-badge ad-paused');
  assert.equal(elements.adSkipStatsRow.style.display, '');
  assert.match(elements.adSkipStatsValue.textContent, /광고 재생 중/);

  mockState = { ...mockState, isAdPaused: false, skippedAdCount: 2, skippedAdDurationSeconds: 30 };
  await sandbox.refreshState();
  assert.equal(elements.statusBadge.textContent, '녹음 중');
  assert.equal(elements.statusBadge.className, 'status-badge recording');
  assert.equal(elements.adSkipStatsValue.textContent, '광고 2회 자동 제외 (30초)');
});

test('지금 보는 영상 카드는 완성 자막 유무와 녹음 상태를 혼동 없이 구분해 표시합니다', () => {
  const source = fs.readFileSync(path.join(__dirname, '..', 'popup.js'), 'utf8');
  const setSummaryBody = extractFunction(source, '_setWatchSummary');
  const syncBody = extractFunction(source, '_syncWatchCardWithRecordingState');

  const makeClassList = () => {
    const set = new Set();
    return {
      add: (c) => set.add(c),
      remove: (c) => set.delete(c),
      toggle: (c, force) => (force ? set.add(c) : set.delete(c)),
      has: (c) => set.has(c),
    };
  };
  const elements = {
    watchStatus: { textContent: '', className: '' },
    watchHint: { textContent: '' },
    modeBtnNetflix: { classList: makeClassList() },
    modeBtnRecord: { classList: makeClassList() },
  };
  const sandbox = {
    WATCH_MODE_BUTTONS: { netflix: 'modeBtnNetflix', record: 'modeBtnRecord' },
    _watchCardContext: {
      subtitlesReady: true,
      preview: { available: true, official: false, trackLabel: '한국語' },
      previewTargetLabel: '일본어',
      hasRecordedSubtitleLoaded: false,
      liveState: null,
    },
    _isLiveTranslationRunning: (s) => s?.status === 'translating',
    document: {
      getElementById: (id) => elements[id] || null,
    },
  };
  vm.createContext(sandbox);
  vm.runInContext(`${setSummaryBody}\n${syncBody}`, sandbox);

  // 1) 처음 보는 회차(완성 자막 없음, 넷플릭스 내장 대본 있음): '자막 파일 있음'이 아니라 '완성 자막 없음 · 즉시 번역 가능' 표시
  sandbox._syncWatchCardWithRecordingState({ isRecording: false });
  assert.equal(elements.watchStatus.textContent, '완성 자막 없음 · 즉시 번역 가능');
  assert.equal(elements.watchStatus.className, 'item-status partial');
  assert.match(elements.watchHint.textContent, /아직 제작된 자막 파일이 없습니다/);
  assert.equal(elements.modeBtnNetflix.classList.has('recommended'), true);

  // 2) 녹음 중일 때: '자막 제작 녹음 중' 표시 및 추천 배지 제거
  sandbox._syncWatchCardWithRecordingState({ isRecording: true, isAdPaused: false });
  assert.equal(elements.watchStatus.textContent, '자막 제작 녹음 중');
  assert.equal(elements.watchStatus.className, 'item-status processing');
  assert.match(elements.watchHint.textContent, /아직 완성된 자막이 없어 녹음 중입니다/);
  assert.equal(elements.modeBtnNetflix.classList.has('recommended'), false);

  // 3) 이미 완성된 자막이 로드된 경우: '완성 자막 적용 중' 표시
  sandbox._watchCardContext.hasRecordedSubtitleLoaded = true;
  sandbox._syncWatchCardWithRecordingState({ isRecording: false });
  assert.equal(elements.watchStatus.textContent, '완성 자막 적용 중');
  assert.equal(elements.watchStatus.className, 'item-status done');
  assert.equal(elements.watchHint.textContent, '해당 영상은 자막이 존재하기 때문에 자막을 불러왔습니다.');
});

test('content watch history tracks displayed cues, position, duration, last quote, and completion', () => {
  const source = fs.readFileSync(path.join(__dirname, '..', 'content.js'), 'utf8');
  const resolveBody = extractFunction(source, '_resolveWatchHistoryId');
  const snapshotBody = extractFunction(source, '_buildWatchHistorySnapshot');
  const tickBody = extractFunction(source, '_updateWatchProgressOnTick');

  let perfNow = 1000;
  let flushedCount = 0;
  const sandbox = {
    WATCH_HISTORY_FLUSH_INTERVAL_MS: 10000,
    overlayHiddenByUser: false,
    videoEl: { paused: false, ended: false, duration: 5000 },
    subtitles: [
      { start: 10, end: 14, text: '첫 번째 대사입니다' },
      { start: 2500, end: 2505, text: '중반부 핵심 대사입니다\n두 번째 줄' },
      { start: 4600, end: 4605, text: '마지막 인사 대사입니다' },
    ],
    activeWatchSession: {
      id: '20261017_163210_ep0111',
      sessionId: '20261017_163210_ep0111',
      filename: '20261017_163210_ep0111.srt',
      title: '나는 SOLO 111화',
      language: 'ja',
      source: 'local',
      url: 'https://www.netflix.com/watch/81662821',
      subtitleKey: 'v1|https://www.netflix.com/watch/81662821|ja|id:20261017_163210_ep0111',
      totalCues: 3,
      lastCueEndSeconds: 4605,
      seenCueIndices: new Set(),
      baseDisplayedCueCount: 0,
      maxCueIndex: -1,
      lastCueIndex: -1,
      lastCueText: '',
      lastPositionSeconds: 0,
      maxPositionSeconds: 0,
      durationSeconds: 4605,
      totalDisplayedSeconds: 0,
      firstWatchedAt: '2026-10-18T12:00:00.000Z',
      lastWatchedAt: '2026-10-18T12:00:00.000Z',
      completed: false,
      lastTickPerfMs: null,
      lastSavedPerfMs: 0,
      dirty: false,
    },
    performance: { now: () => perfNow },
    _flushWatchProgress: () => {
      flushedCount += 1;
      sandbox.activeWatchSession.dirty = false;
      sandbox.activeWatchSession.lastSavedPerfMs = perfNow;
    },
  };
  vm.createContext(sandbox);
  vm.runInContext(`${resolveBody}\n${snapshotBody}\n${tickBody}`, sandbox);

  assert.equal(
    sandbox._resolveWatchHistoryId(null, 'v1|https://www.netflix.com/watch/81662821|ja|id:20261017_163210_ep0111', ''),
    '20261017_163210_ep0111',
  );

  // 1) 첫 대사 시청 (12초 지점)
  sandbox._updateWatchProgressOnTick(12.4, 0);
  assert.equal(flushedCount, 1);

  // 2) 1초 뒤 중반부 대사 시청 (2502초 = 41:42 지점, 50%)
  perfNow = 2000;
  sandbox._updateWatchProgressOnTick(2502.8, 1);
  let snap = sandbox._buildWatchHistorySnapshot();
  assert.equal(snap.lastPositionSeconds, 2502);
  assert.equal(snap.maxPositionSeconds, 2502);
  assert.equal(snap.durationSeconds, 5000);
  assert.equal(snap.displayedCueCount, 2);
  assert.equal(snap.lastCueText, '중반부 핵심 대사입니다 두 번째 줄');
  assert.equal(snap.totalDisplayedSeconds, 1);
  assert.equal(snap.completed, false);
  assert.ok(snap.progressRatio >= 0.5 && snap.progressRatio < 0.51);

  // 3) 사용자가 잠깐 앞부분(300초)으로 되감아도 maxPositionSeconds(2502초)는 유지됨
  perfNow = 3000;
  sandbox._updateWatchProgressOnTick(300.0, 0);
  snap = sandbox._buildWatchHistorySnapshot();
  assert.equal(snap.lastPositionSeconds, 300);
  assert.equal(snap.maxPositionSeconds, 2502);

  // 4) 92% 지점(4602초) 도달 시 시청 완료(completed=true)로 자동 전환
  perfNow = 15000;
  sandbox._updateWatchProgressOnTick(4602.0, 2);
  snap = sandbox._buildWatchHistorySnapshot();
  assert.equal(snap.completed, true);
  assert.equal(snap.displayedCueCount, 3);
});

test('popup watch summary and group header format episode progress clearly', () => {
  const source = fs.readFileSync(path.join(__dirname, '..', 'popup.js'), 'utf8');
  const fnNames = [
    '_getWatchRecordForSubtitle',
    '_formatWatchDurationClock',
    '_formatRelativeWatchDate',
    '_formatDisplayedMinutes',
    '_computeWatchSummary',
    '_buildGroupWatchSummary',
  ];
  const code = fnNames.map((n) => extractFunction(source, n)).join('\n');

  const nowMs = Date.parse('2026-10-18T15:00:00.000Z');
  const sandbox = {
    _watchHistoryCache: {
      ep111: {
        id: 'ep111',
        lastWatchedAt: '2026-10-18T14:30:00.000Z',
        lastPositionSeconds: 2535,
        maxPositionSeconds: 2535,
        durationSeconds: 5070,
        progressRatio: 0.5,
        displayedCueCount: 890,
        totalCues: 1796,
        totalDisplayedSeconds: 2280,
        lastCueText: '그니까 나는 영숙님이랑 얘기해보고 싶었어',
        completed: false,
      },
      ep110: {
        id: 'ep110',
        lastWatchedAt: '2026-10-17T13:00:00.000Z',
        lastPositionSeconds: 4950,
        maxPositionSeconds: 4950,
        durationSeconds: 5000,
        progressRatio: 0.99,
        displayedCueCount: 1650,
        totalCues: 1660,
        totalDisplayedSeconds: 4800,
        completed: true,
      },
      clearedEp: {
        id: 'clearedEp',
        clearedAt: '2026-10-18T14:50:00.000Z',
      },
    },
    _getSubtitleCatalog: (item) => ({
      title: item.title,
      programName: '나는 SOLO',
      episodeLabel: item.episode_label,
      labels: [],
    }),
    Date,
  };
  vm.createContext(sandbox);
  vm.runInContext(code, sandbox);

  // 초기화(clearedAt)된 기록은 무시
  assert.equal(sandbox._getWatchRecordForSubtitle({ session_id: 'clearedEp' }), null);

  // 시청 중인 111화 요약 검증
  const s111 = sandbox._computeWatchSummary(sandbox._watchHistoryCache.ep111);
  assert.equal(s111.completed, false);
  assert.equal(s111.pct, 50);
  assert.equal(s111.badgeText, '▶ 42:15 (50%)');
  assert.match(s111.detailLine, /42:15 \/ 1:24:30 \(50%\)/);
  assert.match(s111.detailLine, /대사 890\/1796/);
  assert.match(s111.detailLine, /38분 표시/);
  assert.equal(s111.lastCueText, '그니까 나는 영숙님이랑 얘기해보고 싶었어');

  // 시청 완료된 110화 요약 검증
  const s110 = sandbox._computeWatchSummary(sandbox._watchHistoryCache.ep110);
  assert.equal(s110.completed, true);
  assert.equal(s110.badgeText, '✓ 시청 완료');

  // 앞부분으로 되감은 기록: 이어보기 시각(5:00)과 퍼센트가 같은 위치를 가리키고,
  // 최고 도달률은 별도로 표시합니다.
  sandbox._watchHistoryCache.rewound = {
    id: 'rewound',
    lastWatchedAt: '2026-10-18T14:40:00.000Z',
    lastPositionSeconds: 300,
    maxPositionSeconds: 2502,
    durationSeconds: 5000,
    progressRatio: 0.5,
    displayedCueCount: 890,
    totalCues: 1796,
  };
  const rewound = sandbox._computeWatchSummary(sandbox._watchHistoryCache.rewound);
  assert.equal(rewound.badgeText, '▶ 5:00 (6%)');
  assert.match(rewound.detailLine, /5:00 \/ 1:23:20 \(6%\)/);
  assert.match(rewound.detailLine, /최고 50%/);

  // 프로그램 그룹 헤더 요약 검증 (3개 중 2개 시청, 가장 최근 본 EP111 50% 표시)
  const groupText = sandbox._buildGroupWatchSummary([
    { session_id: 'ep110', title: '나는 SOLO 110화', episode_label: 'EP110' },
    { session_id: 'ep111', title: '나는 SOLO 111화', episode_label: 'EP111' },
    { session_id: 'ep112', title: '나는 SOLO 112화', episode_label: 'EP112' },
  ]);
  assert.equal(groupText, '2/3개 시청 · 최근 EP111 50%');
});

test('paused seek into a subtitle gap still saves the resume position', () => {
  const source = fs.readFileSync(path.join(__dirname, '..', 'content.js'), 'utf8');
  const tickBody = extractFunction(source, '_updateWatchProgressOnTick');
  const snapshotBody = extractFunction(source, '_buildWatchHistorySnapshot');
  const sandbox = {
    WATCH_HISTORY_FLUSH_INTERVAL_MS: 10000,
    overlayHiddenByUser: false,
    videoEl: { paused: true, ended: false, duration: 5000 },
    subtitles: [],
    activeWatchSession: {
      id: 'ep111',
      sessionId: 'ep111',
      filename: 'ep111.srt',
      title: '나는 SOLO 111화',
      language: 'ja',
      source: 'local',
      url: 'https://www.netflix.com/watch/1',
      subtitleKey: 'k',
      totalCues: 100,
      lastCueEndSeconds: 5000,
      seenCueIndices: new Set(),
      baseDisplayedCueCount: 0,
      maxCueIndex: 50,
      lastCueIndex: 50,
      lastCueText: '이전 대사',
      lastPositionSeconds: 2502,
      maxPositionSeconds: 2502,
      durationSeconds: 5000,
      totalDisplayedSeconds: 100,
      firstWatchedAt: '2026-10-18T12:00:00.000Z',
      lastWatchedAt: '2026-10-18T12:00:00.000Z',
      completed: false,
      lastTickPerfMs: null,
      lastSavedPerfMs: 0,
      dirty: false,
    },
    performance: { now: () => 1000 },
    _flushWatchProgress: () => {},
  };
  vm.createContext(sandbox);
  vm.runInContext(`${tickBody}\n${snapshotBody}`, sandbox);

  sandbox._updateWatchProgressOnTick(300, -1);
  const snapshot = sandbox._buildWatchHistorySnapshot();
  assert.equal(snapshot.lastPositionSeconds, 300);
  assert.equal(snapshot.maxPositionSeconds, 2502);
});

test('cleared watch history is not resurrected by a zero-progress snapshot', () => {
  const source = fs.readFileSync(path.join(__dirname, '..', 'content.js'), 'utf8');
  const flushBody = extractFunction(source, '_flushWatchProgress');
  let setCalls = 0;
  const zeroSnapshot = {
    id: 'ep111',
    maxPositionSeconds: 0,
    maxCueIndex: -1,
    totalDisplayedSeconds: 0,
    lastCueText: '',
    lastWatchedAt: '2026-10-18T14:51:00.000Z',
    firstWatchedAt: '2026-10-18T14:51:00.000Z',
  };
  const sandbox = {
    WATCH_HISTORY_STORAGE_KEY: 'subtitleWatchHistory',
    WATCH_HISTORY_MAX_ITEMS: 500,
    activeWatchSession: { id: 'ep111', dirty: false, lastSavedPerfMs: 0, seenCueIndices: new Set() },
    _buildWatchHistorySnapshot: () => zeroSnapshot,
    performance: { now: () => 0 },
    chrome: {
      storage: {
        local: {
          get: (_key, callback) => callback({
            subtitleWatchHistory: {
              ep111: { id: 'ep111', clearedAt: '2026-10-18T14:50:00.000Z' },
            },
          }),
          set: () => { setCalls += 1; },
        },
      },
    },
  };
  vm.createContext(sandbox);
  vm.runInContext(flushBody, sandbox);

  sandbox._flushWatchProgress(false);
  assert.equal(setCalls, 0);

  sandbox._buildWatchHistorySnapshot = () => ({
    ...zeroSnapshot,
    maxPositionSeconds: 300,
    maxCueIndex: 2,
    lastCueText: '새로 본 대사',
  });
  sandbox._flushWatchProgress(false);
  assert.equal(setCalls, 1);
});
