const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const read = (name) => fs.readFileSync(path.join(__dirname, '..', name), 'utf8');

function extractFunction(source, name) {
  const markers = [`async function ${name}(`, `function ${name}(`];
  const start = markers.map((m) => source.indexOf(m)).find((i) => i !== -1);
  assert.notEqual(start, undefined, `${name} 함수를 찾지 못했습니다`);
  let depth = 0;
  // 기본값 매개변수(data = {})의 중괄호를 건너뛰고 본문 시작부터 셉니다.
  for (let index = source.indexOf(') {', start) + 2; index < source.length; index += 1) {
    if (source[index] === '{') depth += 1;
    else if (source[index] === '}') {
      depth -= 1;
      if (depth === 0) return source.slice(start, index + 1);
    }
  }
  throw new Error(`${name} 함수의 끝을 찾지 못했습니다`);
}

test('팝업 escapeHtml 은 속성값을 깨는 따옴표까지 이스케이프합니다', () => {
  const sandbox = {};
  vm.runInNewContext(`${extractFunction(read('popup.js'), 'escapeHtml')}; this.escapeHtml = escapeHtml;`, sandbox);
  assert.equal(sandbox.escapeHtml(`Show "X" <b>&'`), 'Show &quot;X&quot; &lt;b&gt;&amp;&#039;');
  assert.equal(sandbox.escapeHtml(null), '');
});

test('이어보기는 실제로 존재하는 loadSubtitle 로 자막을 불러옵니다', () => {
  const popup = read('popup.js');
  const body = extractFunction(popup, '_handleWatchSeekAction');
  assert.ok(body.includes('await loadSubtitle('));
  assert.ok(!popup.includes('loadSubtitleToTab'));
});

test('녹음 시작 시각을 모르는 복원 상태에서도 타이머가 비정상 시간을 보여주지 않습니다', () => {
  const timeEl = { textContent: '' };
  const sandbox = {
    document: { getElementById: () => timeEl },
    setInterval: () => 1,
    clearInterval: () => {},
    Date,
    Number,
    Math,
    recordingTimer: null,
    recordingTimerStart: null,
  };
  const popup = read('popup.js');
  vm.runInNewContext(
    `${extractFunction(popup, 'stopRecordingTimer')}\n${extractFunction(popup, 'startRecordingTimer')}\nstartRecordingTimer(null);`,
    sandbox,
  );
  assert.equal(timeEl.textContent, '--:--:--');
});

test('헬스체크와 청크 업로드 감지가 같은 녹음 상태 복원을 씁니다', () => {
  const background = read('background.js');
  const restoreCalls = background.match(/await _restoreRecordingStateFromRecorder\(/g) || [];
  assert.equal(restoreCalls.length, 2);
  const restore = extractFunction(background, '_restoreRecordingStateFromRecorder');
  assert.ok(restore.includes('_ensureRecordingTabId'));
  assert.ok(restore.includes('recordingStartTime'));
});

test('광고가 끝나면 영상 종료 감지를 다시 켭니다', () => {
  const content = read('content.js');
  const observer = extractFunction(content, '_observeAdPlaybackState');
  assert.equal((observer.match(/_rearmVideoEndAfterAd\(\)/g) || []).length, 2);
});

test('시청 기록은 초기화를 세션 시작 시각과 비교하고 오래된 프레임 값으로 덮지 않습니다', () => {
  const flush = extractFunction(read('content.js'), '_flushWatchProgress');
  assert.ok(flush.includes('Date.parse(snapshot.firstWatchedAt)'));
  assert.ok(flush.includes('Date.parse(prev.lastWatchedAt) > Date.parse(snapshot.lastWatchedAt)'));
});

test('자동 실시간 번역은 OTT별로 저장한 언어쌍을 넘깁니다', () => {
  const auto = extractFunction(read('background.js'), '_handleAutoLiveTranslation');
  assert.ok(auto.includes('liveTranslatePrefs'));
  assert.ok(auto.includes('sourceLanguage: prefs.source'));
  assert.ok(auto.includes('targetLanguage: prefs.target'));
});

test('Prime 영상 ID 길이 제한이 파일마다 같습니다', () => {
  assert.ok(read('background.js').includes('detail\\/([A-Za-z0-9_-]{1,64})'));
  assert.ok(!read('background.js').includes('detail\\/([A-Za-z0-9_-]{1,40})'));
});

test('자동 재시작 중 들어온 광고 일시정지 요청을 기억합니다', () => {
  const pause = extractFunction(read('offscreen.js'), 'handlePauseRecordingForAd');
  assert.ok(pause.indexOf('isPausedForAd = true') < pause.indexOf('recorder_inactive'));
});

test('실시간 번역은 항상 로컬 엔진(local)으로 시작합니다', () => {
  assert.ok(read('background.js').includes('const engineMode = "local";'));
  assert.ok(read('popup.js').includes('engine: "local",'));
});

test('프리롤 광고 중 시작한 녹음도 즉시 광고 일시정지를 적용합니다', () => {
  const start = extractFunction(read('background.js'), '_startRecordingOnce');
  assert.ok(start.includes('await _reapplyAdPauseIfPlaying(tabId)'));
});

test('영상 재개 시 종료 예약을 취소할 수 있도록 폴링을 멈추지 않습니다', () => {
  const poll = extractFunction(read('content.js'), '_pollVideoStatus');
  assert.ok(!poll.includes('if (_videoEndNotified) return;'));
  assert.ok(poll.includes('type: "VIDEO_RESUMED"'));
});

test('녹음 탭이 닫히면 세션을 finalize 합니다', () => {
  assert.ok(read('background.js').includes('"tab_closed"'));
  assert.ok(read('background.js').includes('finalizeCurrentSession(state.currentSessionId, tabId, "tab_closed"'));
});

test('같은 영상의 쿼리 변경으로 녹음 세션을 끊지 않습니다', () => {
  assert.ok(read('background.js').includes('oldVideo.service === newVideo.service'));
  assert.ok(read('background.js').includes('String(oldVideo.videoId) === String(newVideo.videoId)'));
});

test('자막 조회 중 다른 영상으로 이동하면 이전 자막을 적용하지 않습니다', () => {
  const auto = extractFunction(read('background.js'), 'handleAutoSubtitle');
  assert.ok(auto.includes('reason: "navigated"'));
});

test('시청 기록 초기화는 0 진행 스냅샷으로 되살아나지 않습니다', () => {
  const flush = extractFunction(read('content.js'), '_flushWatchProgress');
  assert.ok(flush.includes('hasMeaningfulProgress'));
  assert.ok(flush.includes('if (prev?.clearedAt && !hasMeaningfulProgress)'));
  const popup = read('popup.js');
  assert.ok(popup.includes('_watchHistoryCache[contentState.watchProgress.id]?.clearedAt'));
});

test('시청 기록은 공유 URL에서도 회차 제목과 세션으로 구분합니다', () => {
  const body = extractFunction(read('popup.js'), '_matchWatchEntryForTab');
  const sandbox = {
    URL,
    _catalogMetaBySessionId: new Map(),
    JimakuGDrive: {
      normalizeUrl: (value) => {
        const parsed = new URL(value);
        return `${parsed.origin}${parsed.pathname}`;
      },
      extractEpisodeNumber: (value) => {
        const match = String(value || '').match(/(\d+)\s*(?:화|회)/);
        return match ? Number(match[1]) : null;
      },
    },
  };
  vm.runInNewContext(`${body}; this.match = _matchWatchEntryForTab;`, sandbox);
  const entries = [
    { id: 'ep4', url: 'https://example.test/watch/1?t=1', title: '프로그램 4화' },
    { id: 'ep5', url: 'https://example.test/watch/1?t=2', title: '프로그램 5화' },
  ];

  assert.equal(sandbox.match(entries, 'https://example.test/watch/1?t=9', '프로그램 4화', '').id, 'ep4');
  assert.equal(sandbox.match(entries, 'https://example.test/watch/1?t=9', '프로그램 6화', ''), null);
  assert.equal(sandbox.match(entries, 'https://example.test/watch/1?t=9', '', 'ep5').id, 'ep5');
});

test('자동 자막 조회는 비웹 스킴(chrome:// 등)과 비재생 URL을 서버로 보내지 않습니다', async () => {
  const background = read('background.js');
  const isNonPlayback = extractFunction(background, 'isNonPlaybackNavigationUrl');
  const handleAuto = extractFunction(background, 'handleAutoSubtitle');
  let fetchCalled = false;
  const sandbox = {
    URL,
    state: { isRecording: false },
    chrome: {
      storage: {
        local: {
          get: async () => ({ autoSubtitle: true }),
        },
      },
    },
    _hasLiveTranslationForUrl: () => false,
    serverFetch: async () => {
      fetchCalled = true;
      return { ok: false };
    },
  };
  vm.runInNewContext(`${isNonPlayback}\n${handleAuto}\nthis.handleAutoSubtitle = handleAutoSubtitle;`, sandbox);

  const newTabResult = await sandbox.handleAutoSubtitle('chrome://newtab/', 1, 'Warmup Page');
  assert.equal(newTabResult.skipped, true);
  assert.equal(newTabResult.reason, 'unsupported_url');

  const loginResult = await sandbox.handleAutoSubtitle('https://www.netflix.com/login', 1, 'Netflix');
  assert.equal(loginResult.skipped, true);
  assert.equal(loginResult.reason, 'non_playback_url');
  assert.equal(fetchCalled, false);
});

test('실시간 번역 수동 시작 메시지는 사용자가 고른 원본·번역 언어를 전달합니다', () => {
  const background = read('background.js');
  const startCaseIndex = background.indexOf('case "START_LIVE_TRANSLATION":');
  assert.notEqual(startCaseIndex, -1);
  const block = background.slice(startCaseIndex, startCaseIndex + 360);
  assert.ok(block.includes('sourceLanguage: message.sourceLanguage || ""'));
  assert.ok(block.includes('targetLanguage: message.targetLanguage || ""'));
});

test('녹음 상태 복원은 초기화된 메모리 기본값으로 저장된 광고 통계와 언어 설정을 덮어쓰지 않습니다', async () => {
  const background = read('background.js');
  const createIdle = extractFunction(background, '_createIdleRecordingState');
  const restore = extractFunction(background, '_restoreRecordingStateFromRecorder');
  let savedToStorage = null;
  const sandbox = {
    Boolean,
    Number,
    Date,
    Object,
    state: null,
    _ensureRecordingTabId: async () => 77,
    chrome: {
      storage: {
        local: {
          get: async () => ({
            jimakuState: {
              isRecording: true,
              isAdPaused: true,
              skippedAdCount: 3,
              skippedAdDurationSeconds: 90,
              currentSessionId: 'sess-1',
              currentTabId: 42,
              currentUrl: 'https://www.netflix.com/watch/123',
              chunkIndex: 5,
              recordingStartTime: 1000,
              _selectiveLanguageEnabled: true,
              _selectiveSourceLanguage: 'en',
              _selectiveOutputLanguage: 'ko',
            },
          }),
          set: async (payload) => {
            savedToStorage = payload.jimakuState;
          },
        },
      },
    },
  };
  vm.runInNewContext(
    `${createIdle}\nstate = _createIdleRecordingState();\n${restore}\nthis.restore = _restoreRecordingStateFromRecorder;`,
    sandbox,
  );
  await sandbox.restore('sess-1', 5);
  assert.equal(savedToStorage.skippedAdCount, 3);
  assert.equal(savedToStorage.skippedAdDurationSeconds, 90);
  assert.equal(savedToStorage.isAdPaused, true);
  assert.equal(savedToStorage._selectiveLanguageEnabled, true);
  assert.equal(savedToStorage._selectiveSourceLanguage, 'en');
  assert.equal(savedToStorage._selectiveOutputLanguage, 'ko');
});

test('콘텐츠 스크립트 정리 함수는 ReferenceError 없이 SPA·전체화면·단축키 리스너를 해제합니다', () => {
  const content = read('content.js');
  assert.ok(content.includes('let _onYtNavigateFinish = null;'));
  assert.ok(content.includes('let _onPopState = null;'));
  assert.ok(content.includes('if (_onYtNavigateFinish) window.removeEventListener("yt-navigate-finish", _onYtNavigateFinish);'));
  // 격리된 실행 환경에서는 효과가 없는 history 패치는 두지 않는다.
  assert.ok(!content.includes('originalPushState'));
  assert.ok(!content.includes('history.pushState ='));
  assert.ok(content.includes('document.removeEventListener("keydown", _onOffsetShortcutKeyDown);'));
});

test('CHUNK_UPLOADED 는 이미 종료되었거나 실패한 세션을 다시 녹음 중으로 복원하지 않습니다', () => {
  const background = read('background.js');
  const chunkBlockStart = background.indexOf('if (message?.type === "CHUNK_UPLOADED")');
  assert.notEqual(chunkBlockStart, -1);
  const chunkBlock = background.slice(chunkBlockStart, chunkBlockStart + 1200);
  assert.ok(chunkBlock.includes('message.sessionId !== _lastClosedSessionId'));
  assert.ok(chunkBlock.includes('state.recordingError?.sessionId !== message.sessionId'));
  assert.ok(chunkBlock.includes('})().catch('));
});

test('parseSRT 는 CRLF 줄바꿈과 BOM 이 포함된 자막도 정상 파싱한다', () => {
  const content = read('content.js');
  const parseSrt = extractFunction(content, 'parseSRT');
  const parseTc = extractFunction(content, 'parseTimeCode');
  const sandbox = {};
  vm.runInNewContext(`${parseTc}\n${parseSrt}\nthis.parseSRT = parseSRT;`, sandbox);
  const srt = '\uFEFF1\r\n00:00:01,000 --> 00:00:03,000\r\n첫 번째 대사\r\n\r\n2\r\n00:00:04,500 --> 00:00:06,000\r\n두 번째 대사\r\n';
  const parsed = sandbox.parseSRT(srt);
  assert.equal(parsed.length, 2);
  assert.equal(parsed[0].text, '첫 번째 대사');
  assert.equal(parsed[1].start, 4.5);
});

test('findSubtitleIndex 는 인접 자막이 가까울 때 정확한 포함 구간을 오차 허용보다 우선한다', () => {
  const content = read('content.js');
  const findIdx = extractFunction(content, 'findSubtitleIndex');
  const sandbox = { SUBTITLE_TIME_EPSILON: 0.18, subtitles: [] };
  vm.runInNewContext(`${findIdx}\nthis.findSubtitleIndex = findSubtitleIndex;`, sandbox);
  const cues = [
    { start: 1.0, end: 2.0, text: 'A' },
    { start: 2.05, end: 3.0, text: 'B' },
    { start: 5.0, end: 6.0, text: 'C' },
  ];
  assert.equal(sandbox.findSubtitleIndex(1.95, cues), 0);
  assert.equal(sandbox.findSubtitleIndex(2.10, cues), 1);
  assert.equal(sandbox.findSubtitleIndex(2.02, cues), 0);
  assert.equal(sandbox.findSubtitleIndex(4.0, cues), -1);
});

test('전체화면에서도 OSD 와 토스트는 getOverlayParent 에 부착되고 단축키는 수정자 키 조합을 무시한다', () => {
  const content = read('content.js');
  const osd = extractFunction(content, 'showOffsetOSD');
  const toast = extractFunction(content, 'showToast');
  const keydown = extractFunction(content, '_onOffsetShortcutKeyDown');
  assert.ok(osd.includes('getOverlayParent()'));
  assert.ok(toast.includes('getOverlayParent()'));
  assert.ok(keydown.includes('e.ctrlKey || e.metaKey || e.altKey'));
});

test('preset-selection 은 지역 Prime Video 서브도메인도 같은 detail 키로 정규화한다', () => {
  const presetSelection = require('../preset-selection.js');
  const a = presetSelection.targetKeys({ url: 'https://app.primevideo.com/detail/ABC123/ref=atv', title: 'Show 1화' });
  const b = presetSelection.targetKeys({ url: 'https://www.primevideo.com/detail/ABC123', title: 'Show 1화' });
  assert.equal(a.video, 'primevideo.com/detail/ABC123');
  assert.equal(a.video, b.video);
});

test('popup.js 는 bgOpacity=0 복원, 토스트 타이머 정리, 실시간 번역 stop 클래스를 유지한다', () => {
  const popup = read('popup.js');
  assert.ok(popup.includes('s.bgOpacity ?? 70'));
  assert.ok(popup.includes('clearTimeout(_popupToastFadeTimer)'));
  assert.ok(popup.includes('button.classList.toggle("stop", isStoppable)'));
});

test('백엔드에 Google Drive 가 이미 연결돼 있으면 미설정 확장이 자동으로 연결을 복원하고 명시적 해제는 존중한다', async () => {
  const background = read('background.js');
  const hydrate = extractFunction(background, '_hydrateGDriveFromBackendIfUnset');

  let storageState = {};
  const sandbox = {
    encodeURIComponent,
    String,
    console: { log() {} },
    chrome: {
      storage: {
        local: {
          get: async () => ({ ...storageState }),
          set: async (patch) => { storageState = { ...storageState, ...patch }; },
        },
      },
    },
    serverFetch: async (path) => {
      if (path === '/api/config') {
        return { ok: true, json: async () => ({ gdrive_enabled: true, gdrive_folder_id: 'folder-abc' }) };
      }
      if (path.startsWith('/api/gdrive/metadata-url')) {
        return { ok: true, json: async () => ({ url: 'https://drive.google.com/uc?export=download&id=meta1' }) };
      }
      return { ok: false };
    },
  };
  vm.runInNewContext(`${hydrate}\nthis.hydrate = _hydrateGDriveFromBackendIfUnset;`, sandbox);

  const restored = await sandbox.hydrate();
  assert.equal(restored.gdriveConnected, true);
  assert.equal(restored.gdriveFolderId, 'folder-abc');
  assert.equal(restored.gdriveInputUrl, 'https://drive.google.com/drive/folders/folder-abc');
  assert.equal(restored.gdriveMetadataUrl, 'https://drive.google.com/uc?export=download&id=meta1');

  // 사용자가 명시적으로 연결 해제(false)한 경우 자동 재연결하지 않음
  storageState = { gdriveConnected: false };
  const disconnected = await sandbox.hydrate();
  assert.equal(disconnected.gdriveConnected, false);
});
