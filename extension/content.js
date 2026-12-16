/**
 * Jimaku - Content Script
 *
 * 웹 페이지 위에 자막 오버레이를 렌더링.
 * SRT 파싱 → 영상 재생 시간 추적 → 타임코드 기반 자막 표시
 * URL 기반 자막 자동 로드 지원
 */

// ─── 중복 실행 방지 ───
// manifest content_scripts + popup의 동적 주입으로 2중 실행 방지
var __jimakuExpectedContentVersion = chrome.runtime.getManifest().version;
if (window.__jimakuContentVersion === __jimakuExpectedContentVersion) {
  // 이미 로드됨 — 중복 실행 차단
} else {
if (typeof window.__jimakuContentCleanup === "function") {
  try {
    window.__jimakuContentCleanup();
  } catch (_error) {
    // 구버전 확장 컨텍스트가 이미 무효화된 경우 정리 실패는 무시합니다.
  }
}
window.__jimakuContentVersion = __jimakuExpectedContentVersion;

// ─── 상태 ───

let subtitles = [];       // 파싱된 자막 배열
let currentSubIndex = -1; // 현재 표시 중인 자막 인덱스
let dualSubtitles = [];   // 이중 자막용 보조 자막 배열
let currentDualSubIndex = -1;
let overlayEl = null;     // 자막 오버레이 DOM 요소
let speechLayerEl = null; // 음성 자막 레이어 래퍼
let prevTextEl = null;    // 이전 자막 텍스트 요소 (윗줄, 반투명)
let currTextEl = null;    // 현재 자막 텍스트 요소 (아랫줄, 선명)
let videoEl = null;       // 추적 중인 비디오 요소
let syncInterval = null;  // 동기화 인터벌
let renderPollTimer = null; // timeupdate 누락 보완용 폴링 타이머
let prevFadeTimer = null; // 이전 자막 페이드아웃 타이머
let prevClearTimer = null; // 이전 자막 DOM 비우기 타이머
let currClearTimer = null; // 현재 자막 페이드아웃 후 비우기 타이머
let toastEl = null;       // 토스트 알림 요소
let toastFadeTimer = null;
let toastRemoveTimer = null;
let osdEl = null;         // 오프셋 OSD 표시 요소
let osdTimeout = null;    // OSD 자동 숨김 타이머
let _fullscreenTimers = []; // 전체화면 전환 재부착 타이머 목록
let _lastRenderedVideoTime = NaN; // 일시정지 중 불필요한 재렌더 방지
let _lastAdDomScanMs = 0;
let _cachedAdUiScan = { hasAdUiElement: false, adBadgeText: "", mainVideoPausedWithSecondaryPlaying: false };
const AD_DOM_SCAN_TTL_MS = 450;
// 광고 표시가 나타나거나 사라진 순간에 잰 영상 시각입니다. 주기 확인보다 정확한 광고 경계로 씁니다.
let _adUiTransitionHint = null;
let _adUiPresent = false;
let _adUiObserver = null;
let _adUiRescanTimers = [];
const AD_UI_RESCAN_DELAYS_MS = [60, 150, 300, 500];
// 광고 앞뒤 싱크를 점검할 수 있게 최근 광고 전환 기록을 남깁니다(숫자만, 주소·제목 없음).
const AD_SYNC_TRACE_STORAGE_KEY = "adSyncTrace";
const AD_SYNC_TRACE_LIMIT = 40;
let _adSyncTrace = [];
let overlayHiddenByUser = false; // 단축키로 잠시 숨긴 상태 (자막 데이터는 유지)
let lastCheckedUrl = "";  // 마지막으로 자동 체크한 URL (중복 방지)
let lastObservedUrl = location.href; // SPA 내비게이션 감지용 마지막 URL
const autoCheckedVideoElements = new WeakSet(); // 비디오 시작 시 최신 자막 재확인은 요소당 1회
let autoSubtitleCheckInFlight = false;
let subtitleBaseOffset = 0; // 녹음 시 계산된 자동 싱크 기준값
let subtitleOffset = 0;   // 현재 자막의 사용자 조절값. 첫 로드 0, 재방문 시 마지막 값 복원
let activeSubtitleKey = ""; // 영상 URL·언어·세션별 사용자 오프셋 저장 키
let appliedSubtitleKey = ""; // 파싱까지 끝나 실제로 화면에 적용된 자막의 키
let _previewShown = false; // 영상이 없을 때 첫 대사 미리보기를 띄운 상태
let subtitleLoadGeneration = 0; // 저장값 복원 중 더 최신 로드가 오면 이전 요청 무효화
let activeWatchSession = null; // 현재 표시 중인 자막의 시청 진행률·시간 추적 상태
const WATCH_HISTORY_STORAGE_KEY = "subtitleWatchHistory";
const WATCH_HISTORY_FLUSH_INTERVAL_MS = 10000;
const WATCH_HISTORY_MAX_ITEMS = 500;
let settings = {
  fontSize: 24,
  bgOpacity: 70,
  position: "bottom",
  offset: 0,
  showDualSubtitles: false,
};
const SUBTITLE_POLL_MS = 100;
const SUBTITLE_TIME_EPSILON = 0.18; // timeupdate 간격으로 경계 자막이 누락되는 현상 완화
const _netflixTracksByMovie = new Map(); // netflix-subtitles.js(MAIN world)가 매니페스트에서 모은 자막 트랙
const _primeTracksByVideo = new Map(); // prime-subtitles.js(MAIN world)가 재생 응답에서 모은 자막 트랙
// 페이지 훅(MAIN world)이 보낸 상태. 트랙 수집이 실패했을 때 원인을 구분하는 데 씁니다.
const _trackHookStatus = {
  netflix: { seen: false, knownIds: [] },
  prime: { seen: false, knownIds: [] },
};
const _primeSubtitleDownloads = new Map(); // requestId → 선택한 프라임 자막 수신 대기
let _primeSubtitleDownloadSeq = 0;
const PRIME_SUBTITLE_DOWNLOAD_TIMEOUT_MS = 60000;
let _autoLiveTranslationTimer = null;
// 녹음 자막 자동 로드(페이지 로드 1.5초 후)가 먼저 끝나야 이미 있는 자막을 번역으로 덮지 않습니다.
const AUTO_LIVE_TRANSLATION_DELAY_MS = 4000;
let adSkipSyncEnabled = true;
const adTimelineTracker = globalThis.JimakuVideoState.createAdTimelineTracker();
let lastAdPlaybackState = {
  isAdPlaying: false,
  transition: "NONE",
  reason: "content_playing",
  effectiveContentTimeSeconds: 0,
  skippedAdCount: 0,
  skippedAdDurationSeconds: 0,
  stitchedAdOffsetSeconds: 0,
};

// ─── 한국어 CC 실시간 싱크 상태 ───
let activeSubtitleMeta = null; // 현재 표시 중인 자막의 메타데이터(언어·파일명·세션)
let cachedRecordedKoCues = null; // 일본어 자막용으로 가져온 한국어 원문 자막 큐 캐시
let cachedRecordedKoKey = "";
let _liveCcObservations = []; // 화면에 보인 한국어 CC 관찰 기록(최대 15개)
const LIVE_CC_OBSERVATION_LIMIT = 15;
const LIVE_CC_SAMPLE_INTERVAL_MS = 350;
const LIVE_CC_RECENT_WINDOW_MS = 90000;
const LIVE_CC_REPEAT_GAP_SECONDS = 8;
let _lastLiveCcSampleAtMs = 0;
let _ccSyncInFlight = false;
// 사용자가 직접 싱크를 만진 시각. 광고 뒤 자동 보정이 방금 한 수동 조절을 덮지 않게 합니다.
let lastManualOffsetAdjustAtMs = 0;
const MANUAL_OFFSET_GRACE_MS = 10000;
const AUTO_SYNC_MIN_DELTA_SECONDS = 0.8;
let _initialCcSyncTimer = null;
let _postAdSyncTimers = [];
const POST_AD_SYNC_DELAYS_MS = [3500, 9000];

chrome.storage?.local?.get({ adSkipSyncEnabled: true }, (stored) => {
  if (stored && typeof stored.adSkipSyncEnabled === "boolean") {
    adSkipSyncEnabled = stored.adSkipSyncEnabled;
  }
});

// 확장을 재로드·업데이트하면 열려 있던 탭의 옛 콘텐츠 스크립트가 고아로 남습니다.
// 이때 chrome.runtime.id 가 사라지므로, 주기 콜백 맨 앞에서 확인해 스스로 정리하고 멈춥니다.
function _isExtensionAlive() {
  try {
    return Boolean(chrome.runtime?.id);
  } catch (_error) {
    return false;
  }
}

function _stopIfOrphaned() {
  if (_isExtensionAlive()) return false;
  try {
    _cleanupContentScript();
  } catch (_error) {
    // 이미 무효화된 컨텍스트라 정리 중 예외가 나도 더 할 일이 없습니다.
  }
  return true;
}

function _onAdSkipStorageChanged(changes, areaName) {
  if (areaName === "local" && changes.adSkipSyncEnabled) {
    adSkipSyncEnabled = changes.adSkipSyncEnabled.newValue !== false;
    _lastAdDomScanMs = 0;
    _adUiTransitionHint = null;
    _liveCcObservations = [];
    if (!adSkipSyncEnabled) _cancelPostAdSyncTimers();
    if (videoEl) onTimeUpdate();
  }
}
chrome.storage?.onChanged?.addListener(_onAdSkipStorageChanged);

function _isElementVisiblyRendered(el) {
  if (!el || !el.isConnected) return false;
  const style = window.getComputedStyle(el);
  if (style.display === "none" || style.visibility === "hidden" || parseFloat(style.opacity || "1") <= 0.01) {
    return false;
  }
  const rect = el.getBoundingClientRect();
  return rect.width > 0 && rect.height > 0;
}

// referenceVideo(본편 비디오)가 재생 중이면 그대로 쓰고, 일시정지/부재 시에만 다른 재생 비디오를 찾습니다.
function _pickAdStateVideo(referenceVideo = null) {
  if (referenceVideo && !referenceVideo.paused && !referenceVideo.ended) {
    return referenceVideo;
  }
  const currentlyPlaying = Array.from(document.querySelectorAll("video")).find((v) => !v.paused && !v.ended);
  return currentlyPlaying || referenceVideo || videoEl || pickPlaybackVideo();
}

// 넷플릭스 탐색 막대는 작품 전체의 위치와 길이를 밀리초로 표시합니다.
function _readNetflixMovieClock() {
  if (location.hostname !== "www.netflix.com") return null;
  const slider = document.querySelector('[data-uia="timeline-knob"][role="slider"]');
  const now = slider?.getAttribute("aria-valuenow");
  const max = slider?.getAttribute("aria-valuemax");
  if (!now?.trim() || !max?.trim()) return null;
  const position = Number(now) / 1000;
  const duration = Number(max) / 1000;
  if (!Number.isFinite(position) || !Number.isFinite(duration)
      || duration <= 0 || position < 0 || position > duration) return null;
  return { position, duration };
}

function _recordAdSyncTrace(state, rawCurrentTime, rawDuration) {
  const entry = {
    at: new Date().toISOString(),
    transition: state.transition,
    reason: state.reason,
    rawTime: Math.round(rawCurrentTime * 1000) / 1000,
    duration: Math.round(rawDuration * 1000) / 1000,
    contentTime: Math.round((Number(state.effectiveContentTimeSeconds) || 0) * 1000) / 1000,
    offset: Number(state.stitchedAdOffsetSeconds) || 0,
    subtitlesShown: subtitles.length > 0,
  };
  if (state.adBreak) entry.adBreak = state.adBreak;
  _adSyncTrace.push(entry);
  if (_adSyncTrace.length > AD_SYNC_TRACE_LIMIT) {
    _adSyncTrace = _adSyncTrace.slice(-AD_SYNC_TRACE_LIMIT);
  }
  console.info("[Jimaku] 광고 싱크 기록", JSON.stringify(entry));
  try {
    chrome.storage?.local?.set({
      [AD_SYNC_TRACE_STORAGE_KEY]: { host: location.hostname, entries: _adSyncTrace },
    });
  } catch (_error) {
    // 확장 컨텍스트가 무효화됐으면 기록을 저장할 수 없습니다.
  }
}

function _observeAdPlaybackState(referenceVideo = null, forceDomScan = false) {
  const url = location.href;
  const isSupportedService = globalThis.JimakuVideoState.isAdSupportedStreamingUrl(url);
  const activeVideo = _pickAdStateVideo(referenceVideo);
  const rawCurrentTime = Math.max(0, Number(activeVideo?.currentTime) || 0);
  const rawDuration = Number(activeVideo?.duration) || 0;
  const activePaused = Boolean(activeVideo?.paused);

  if (!isSupportedService || !adSkipSyncEnabled) {
    lastAdPlaybackState = adTimelineTracker.update({
      url,
      adSkipEnabled: adSkipSyncEnabled,
      hasAdUiElement: false,
      adBadgeText: "",
      duration: rawDuration,
      currentTime: rawCurrentTime,
      mainVideoPausedWithSecondaryPlaying: false,
    });
    if (lastAdPlaybackState.transition === "AD_EXITED") {
      _rearmVideoEndAfterAd();
      chrome.runtime.sendMessage({
        target: "background",
        type: "AD_STATE_CHANGED",
        isAdPlaying: false,
        transition: "AD_EXITED",
        reason: lastAdPlaybackState.reason,
        skippedAdCount: lastAdPlaybackState.skippedAdCount,
        skippedAdDurationSeconds: lastAdPlaybackState.skippedAdDurationSeconds,
        effectiveContentTimeSeconds: lastAdPlaybackState.effectiveContentTimeSeconds,
      }).catch(() => {});
    }
    return lastAdPlaybackState;
  }

  const nowMs = Date.now();
  // 100ms 자막 폴링마다 getComputedStyle/getBoundingClientRect를 강제 실행하지 않도록 DOM 광고 스캔을 캐시합니다.
  if (forceDomScan || nowMs - _lastAdDomScanMs >= AD_DOM_SCAN_TTL_MS) {
    let hasAdUiElement = false;
    let adBadgeText = "";
    const selectors = globalThis.JimakuVideoState.AD_UI_SELECTORS || [];
    for (const selector of selectors) {
      const elements = document.querySelectorAll(selector);
      for (const el of elements) {
        if (!_isElementVisiblyRendered(el)) continue;
        hasAdUiElement = true;
        const text = String(el.textContent || "").replace(/\s+/g, " ").trim();
        if (text && !adBadgeText) {
          adBadgeText = text;
        }
      }
    }

    let mainVideoPausedWithSecondaryPlaying = false;
    const allVideos = Array.from(document.querySelectorAll("video"));
    if (allVideos.length > 1) {
      const mainCandidate = _findMainVideo();
      if (mainCandidate && mainCandidate.paused) {
        mainVideoPausedWithSecondaryPlaying = allVideos.some(
          (v) => v !== mainCandidate && !v.paused && !v.ended && v.currentTime > 0,
        );
      }
    }
    _cachedAdUiScan = { hasAdUiElement, adBadgeText, mainVideoPausedWithSecondaryPlaying, movieClock: _readNetflixMovieClock() };
    _lastAdDomScanMs = nowMs;
  }

  const { hasAdUiElement, adBadgeText, mainVideoPausedWithSecondaryPlaying } = _cachedAdUiScan;

  const nextState = adTimelineTracker.update({
    url,
    adSkipEnabled: adSkipSyncEnabled,
    hasAdUiElement,
    adBadgeText,
    duration: rawDuration,
    currentTime: rawCurrentTime,
    paused: activePaused,
    transitionHint: _adUiTransitionHint,
    movieClock: _cachedAdUiScan.movieClock,
    mainVideoPausedWithSecondaryPlaying,
  });
  lastAdPlaybackState = nextState;
  if (nextState.transition === "AD_ENTERED" || nextState.transition === "AD_EXITED") {
    _recordAdSyncTrace(nextState, rawCurrentTime, rawDuration);
  }

  if (nextState.transition === "AD_EXITED") {
    _rearmVideoEndAfterAd();
    _lastAdDomScanMs = 0;
    // 광고 전에 본 CC 는 광고 뒤 시계와 맞는지 알 수 없으므로 버립니다.
    _liveCcObservations = [];
    if (subtitles.length > 0) {
      // 광고 종료 직후 최대 3초 대기 없이 본편 비디오 요소로 즉시 재연결합니다.
      syncTrackedVideo("ad_exit", false);
      if (typeof _schedulePostAdCcSync === "function") _schedulePostAdCcSync();
    }
  } else if (nextState.transition === "AD_ENTERED") {
    _lastAdDomScanMs = 0;
    if (typeof _cancelPostAdSyncTimers === "function") _cancelPostAdSyncTimers();
    _liveCcObservations = [];
  }
  if (nextState.transition === "AD_ENTERED" || nextState.transition === "AD_EXITED") {
    chrome.runtime.sendMessage({
      target: "background",
      type: "AD_STATE_CHANGED",
      isAdPlaying: nextState.isAdPlaying,
      transition: nextState.transition,
      reason: nextState.reason,
      skippedAdCount: nextState.skippedAdCount,
      skippedAdDurationSeconds: nextState.skippedAdDurationSeconds,
      effectiveContentTimeSeconds: nextState.effectiveContentTimeSeconds,
    }).catch(() => {});

    if (subtitles.length > 0 && overlayEl) {
      if (nextState.transition === "AD_ENTERED") {
        if (prevFadeTimer) {
          clearTimeout(prevFadeTimer);
          prevFadeTimer = null;
        }
        if (prevClearTimer) {
          clearTimeout(prevClearTimer);
          prevClearTimer = null;
        }
        if (currClearTimer) {
          clearTimeout(currClearTimer);
          currClearTimer = null;
        }
        if (currTextEl) {
          currTextEl.innerHTML = "";
          currTextEl.style.opacity = "0";
        }
        if (prevTextEl) {
          prevTextEl.innerHTML = "";
          prevTextEl.style.opacity = "0";
        }
        currentSubIndex = -1;
        currentDualSubIndex = -1;
        showToast("字幕 광고 재생 중 · 본편이 시작되면 자막이 자동으로 이어집니다");
      } else if (nextState.transition === "AD_EXITED") {
        currentSubIndex = -1;
        currentDualSubIndex = -1;
        _clearPrevLine();
        showToast("字幕 본편 자막 재개");
      }
    }
  }

  return nextState;
}

// ─── 메시지 핸들러 ───

function _handleJimakuRuntimeMessage(message, sender, sendResponse) {
  switch (message.type) {
    case "GET_CONTENT_SCRIPT_VERSION":
      sendResponse({ version: window.__jimakuContentVersion });
      break;

    case "GET_PAGE_MEDIA_METADATA":
      sendResponse(_extractPageVideoMetadata());
      break;

    case "LOAD_SUBTITLE":
      loadSubtitle(
        message.content,
        message.settings,
        message.dualContent || "",
        message.syncOffsetSeconds,
        message.subtitleKey || "",
        message.legacySubtitleKey || "",
        message.subtitleMeta || null,
      ).then((loaded) => {
        if (!loaded) {
          sendResponse({ status: "superseded" });
          return;
        }
        const resumeHint = _getResumeToastSuffix();
        showToast(`字幕 자막 ${subtitles.length}개 로드됨${resumeHint}`);
        sendResponse({
          status: "ok",
          subtitleCount: subtitles.length,
          watchProgress: _buildWatchHistorySnapshot(),
        });
      }).catch((error) => sendResponse({ status: "error", error: error.message }));
      return true;

    case "UPDATE_SUBTITLE_SETTINGS":
      settings = { ...settings, ...message.settings };
      if (message.settings.offset !== undefined) {
        subtitleOffset = message.settings.offset;
        lastManualOffsetAdjustAtMs = Date.now();
        showOffsetOSD();
        currentSubIndex = -1;
        currentDualSubIndex = -1;
        _clearPrevLine();
        saveOffset();
        onTimeUpdate(); // 즉시 반영
      } else if (message.settings.showDualSubtitles !== undefined) {
        currentSubIndex = -1;
        currentDualSubIndex = -1;
        onTimeUpdate();
      }
      applySettings();
      sendResponse({ status: "ok" });
      break;

    case "UPDATE_OFFSET":
      subtitleOffset = message.offset;
      settings.offset = message.offset;
      lastManualOffsetAdjustAtMs = Date.now();
      showOffsetOSD();
      currentSubIndex = -1;
      currentDualSubIndex = -1;
      _clearPrevLine();
      saveOffset();
      onTimeUpdate(); // 즉시 반영
      sendResponse({ status: "ok", offset: subtitleOffset });
      break;

    case "GET_ACTIVE_SUBTITLE_STATE":
      _flushWatchProgress();
      sendResponse({
        loaded: subtitles.length > 0 && Boolean(overlayEl),
        subtitleKey: activeSubtitleKey,
        subtitleCount: subtitles.length,
        watchProgress: _buildWatchHistorySnapshot(),
      });
      break;

    case "SEEK_VIDEO_TO": {
      const targetVideo = videoEl || pickPlaybackVideo();
      const targetSec = Math.max(0, Number(message.positionSeconds) || 0);
      if (!targetVideo) {
        sendResponse({ status: "error", error: "재생 중인 비디오 요소를 찾을 수 없습니다." });
        break;
      }
      try {
        // 저장된 위치는 광고를 뺀 본편 시각이므로, 광고가 이어 붙은 스트림에서는 그만큼 더해야 합니다.
        const adOffset = Math.max(0, Number(lastAdPlaybackState?.stitchedAdOffsetSeconds) || 0);
        targetVideo.currentTime = targetSec + adOffset;
        onTimeUpdate();
        showToast(`字幕 ${_formatWatchSeconds(targetSec)} 위치로 이동했습니다`);
        sendResponse({ status: "ok", currentTime: targetVideo.currentTime });
      } catch (err) {
        sendResponse({ status: "error", error: err.message });
      }
      break;
    }

    case "RESET_WATCH_HISTORY_SESSION": {
      const targetId = String(message.sessionId || "").trim().replace(/\.srt$/i, "");
      if (activeWatchSession && (!targetId || activeWatchSession.id === targetId || activeWatchSession.sessionId === targetId)) {
        const nowIso = new Date().toISOString();
        activeWatchSession.seenCueIndices.clear();
        activeWatchSession.baseDisplayedCueCount = 0;
        activeWatchSession.maxCueIndex = -1;
        activeWatchSession.lastCueIndex = -1;
        activeWatchSession.lastCueText = "";
        activeWatchSession.lastPositionSeconds = 0;
        activeWatchSession.maxPositionSeconds = 0;
        activeWatchSession.totalDisplayedSeconds = 0;
        activeWatchSession.completed = false;
        activeWatchSession.prevSavedPositionSeconds = 0;
        activeWatchSession.prevCompleted = false;
        activeWatchSession.firstWatchedAt = nowIso;
        activeWatchSession.lastWatchedAt = nowIso;
        activeWatchSession.dirty = false;
      }
      sendResponse({ status: "ok" });
      break;
    }

    case "GET_VIDEO_END_STATE":
      sendResponse(_getVideoEndState());
      break;

    case "START_VIDEO_FOR_RECORDING":
      _startVideoForRecording(
        message.sessionId,
        message.recorderStartedAtEpochMs,
      ).then(sendResponse);
      return true;

    case "SUBTITLE_COMMAND":
      sendResponse({ handled: handleSubtitleCommand(message.command) });
      break;

    case "GET_AUDIO_SYNC_STATE":
      sendResponse(_audioSyncState());
      break;

    case "APPLY_AUDIO_SYNC":
      sendResponse(_applyAudioSync(message.snapshot, message.offset));
      break;

    case "AUTO_SYNC_SUBTITLE_NOW":
      triggerRealtimeCcSync({ trigger: "manual" })
        .then(sendResponse)
        .catch((error) => sendResponse({ ok: false, error: error?.message || String(error) }));
      return true;

    case "GET_NETFLIX_SUBTITLE_TRACKS":
      _getNetflixSubtitleTracks().then(sendResponse);
      return true;

    case "GET_PRIME_SUBTITLE_TRACKS":
      _getPrimeSubtitleTracks().then(sendResponse);
      return true;

    case "GET_TVING_SUBTITLES":
      // 모든 프레임에 물을 때는 자막 트랙이 있는 프레임만 답합니다. 트랙 없는 광고
      // iframe 의 빈 응답이 실제 플레이어 프레임의 응답을 이기지 않게 하기 위해서입니다.
      if (message.allFrames && !_pickTvingTextTrack(pickPlaybackVideo())) return false;
      _getTvingSubtitles().then(sendResponse);
      return true;

    case "FETCH_PRIME_SUBTITLE":
      _fetchPrimeSubtitleDocument(message.url, message.language).then(sendResponse);
      return true;

    case "GET_PLAYBACK_POSITION":
      sendResponse({
        ..._currentLiveVideo(),
        positionSeconds: _currentPlaybackSeconds(),
        subtitleCueCount: _isTvingPage() ? _tvingCueCount() : null,
      });
      break;

    case "LIVE_TRANSLATION_UPDATE":
      _applyLiveTranslation(message)
        .then(sendResponse)
        .catch((error) => sendResponse({ status: "error", error: error.message }));
      return true;

    case "HIDE_SUBTITLE":
      hideOverlay();
      sendResponse({ status: "ok" });
      break;

    case "AUTO_LOAD_SUBTITLE":
      loadSubtitle(
        message.content,
        message.settings,
        message.dualContent || "",
        message.syncOffsetSeconds,
        message.subtitleKey || "",
        message.legacySubtitleKey || "",
        message.subtitleMeta || {
          title: message.title || "",
          sessionId: message.sessionId || "",
          filename: message.legacySubtitleKey || "",
          language: message.language || "",
          source: message.source || "",
          url: location.href,
        },
      ).then((loaded) => {
        if (!loaded) {
          sendResponse({ status: "superseded" });
          return;
        }
        const title = message.title || "";
        const resumeHint = _getResumeToastSuffix();
        const toastMsg = title
          ? `字幕 해당 영상은 자막이 존재하기 때문에 "${title}" 자막을 불러왔습니다${resumeHint}`
          : `字幕 해당 영상은 자막이 존재하기 때문에 자막을 불러왔습니다${resumeHint}`;
        showToast(toastMsg);
        sendResponse({ status: "ok", watchProgress: _buildWatchHistorySnapshot() });
      }).catch((error) => sendResponse({ status: "error", error: error.message }));
      return true;

    case "SESSION_CHANGED":
      // 세션 변경 시 자막 초기화
      _flushWatchProgress(true);
      subtitleLoadGeneration += 1;
      subtitles = [];
      currentSubIndex = -1;
      dualSubtitles = [];
      currentDualSubIndex = -1;
      activeSubtitleKey = "";
      _resetRealtimeCcSyncState();
      if (prevTextEl) { prevTextEl.textContent = ""; prevTextEl.style.opacity = "0"; }
      if (currTextEl) { currTextEl.textContent = ""; currTextEl.style.opacity = "0"; }
      // 영상 종료 감지 상태 리셋 (새 세션이므로)
      _resetVideoEndState();
      sendResponse({ status: "ok" });
      break;
  }
}
chrome.runtime.onMessage.addListener(_handleJimakuRuntimeMessage);

// ─── SRT 파싱 ───

function parseSRT(srtContent) {
  const normalized = String(srtContent || "").replace(/^\uFEFF/, "").replace(/\r\n?/g, "\n");
  const lines = normalized.split("\n");
  const timeRe = /^\s*(\d{1,3}):(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*(\d{1,3}):(\d{2}):(\d{2})[,.](\d{3})/;
  // 번호가 없거나 구분 줄에 공백이 있어도 읽도록, 구분 줄이 아니라 타임코드 줄을 기준으로 나눕니다.
  const timeLineIndexes = [];
  for (let i = 0; i < lines.length; i += 1) {
    if (timeRe.test(lines[i])) timeLineIndexes.push(i);
  }
  const numberLineRe = /^\s*\d+\s*$/;
  // 첫 대사 바로 위에 번호 줄이 있으면 번호를 쓰는 파일입니다.
  const fileHasNumberLines = timeLineIndexes.length > 0 && timeLineIndexes[0] > 0
    && numberLineRe.test(lines[timeLineIndexes[0] - 1]);

  const parsed = [];
  timeLineIndexes.forEach((lineIndex, order) => {
    const timeMatch = lines[lineIndex].match(timeRe);
    const start = parseTimeCode(timeMatch[1], timeMatch[2], timeMatch[3], timeMatch[4]);
    const end = parseTimeCode(timeMatch[5], timeMatch[6], timeMatch[7], timeMatch[8]);
    const nextIndex = order + 1 < timeLineIndexes.length ? timeLineIndexes[order + 1] : lines.length;
    const body = lines.slice(lineIndex + 1, nextIndex);
    // 다음 대사의 번호 줄은 다음 타임코드 바로 윗줄에 있고 그 앞이 빈 줄일 때만 떼어 냅니다.
    // 본문이 숫자 한 줄뿐이면 번호를 쓰는 파일에서만 번호로 봅니다. 대사 본문의 숫자 줄은 남깁니다.
    if (order + 1 < timeLineIndexes.length && body.length > 0) {
      const last = body.length - 1;
      const afterBlankLine = last > 0 && body[last - 1].trim() === "";
      if (numberLineRe.test(body[last]) && (afterBlankLine || (last === 0 && fileHasNumberLines))) {
        body.pop();
      }
    }
    while (body.length > 0 && body[body.length - 1].trim() === "") body.pop();
    const text = body.join("\n").trim();
    if (!text) return;
    parsed.push({ start, end, text });
  });

  // 이진 탐색이 정렬을 전제하므로 시작 시각 순으로 맞춥니다. 같은 시각은 입력 순서를 유지합니다.
  parsed.sort((x, y) => x.start - y.start);
  return parsed;
}

function parseTimeCode(h, m, s, ms) {
  return parseInt(h) * 3600 + parseInt(m) * 60 + parseInt(s) + parseInt(ms) / 1000;
}

async function _startVideoForRecording(sessionId, recorderStartedAtEpochMs) {
  const main = _findMainVideo();
  if (!main) {
    return { ok: false, error: "재생할 비디오 요소를 찾지 못했습니다." };
  }

  const wasPaused = main.paused;
  const snapshot = (syncMethod) => {
    // 재생 시와 동일한 본편 시계로 시작 위치와 길이를 기록합니다.
    const clock = _observeAdPlaybackState(main, true);
    const movieDuration = adSkipSyncEnabled ? _cachedAdUiScan.movieClock?.duration : null;
    return {
      ok: true,
      sessionId,
      recorderStartedAtEpochMs,
      videoStartTimeSeconds: clock.effectiveContentTimeSeconds,
      videoDurationSeconds: clock.isAdPlaying ? null : (movieDuration || main.duration),
      videoStartedAtEpochMs: Date.now(),
      videoWasPaused: wasPaused,
      playbackRate: Math.max(0.1, Number(main.playbackRate) || 1),
      playStarted: true,
      syncMethod,
    };
  };

  if (!wasPaused) {
    return snapshot("already_playing");
  }

  let playingListener = null;
  const actualPlayback = new Promise((resolve) => {
    playingListener = () => resolve(snapshot("recording_started_video"));
    main.addEventListener("playing", playingListener, { once: true });
  });

  try {
    await main.play();
    const timeout = new Promise((_, reject) => {
      setTimeout(() => reject(new Error("영상 재생 시작을 확인하지 못했습니다.")), 3000);
    });
    return await Promise.race([actualPlayback, timeout]);
  } catch (error) {
    if (playingListener) {
      main.removeEventListener("playing", playingListener);
    }
    // 사이트가 비동기 play()를 차단하면 다음 실제 재생 이벤트를 기준점으로 삼습니다.
    main.addEventListener("playing", () => {
      chrome.runtime.sendMessage({
        target: "background",
        type: "VIDEO_RECORDING_STARTED",
        anchor: snapshot("manual_play_after_recording"),
      }, () => void chrome.runtime.lastError);
    }, { once: true });
    return {
      ok: false,
      sessionId,
      pendingManualPlay: true,
      error: error?.message || "영상 자동 재생이 차단되었습니다.",
    };
  }
}

// ─── 자막 로드 ───

async function loadSubtitle(
  srtContent,
  newSettings,
  dualContent = null,
  syncOffsetSeconds = null,
  subtitleKey = "",
  legacySubtitleKey = "",
  subtitleMeta = null,
) {
  _flushWatchProgress(true);
  const loadGeneration = ++subtitleLoadGeneration;
  if (newSettings) {
    settings = { ...settings, ...newSettings };
  }

  const hasAutomaticSync = syncOffsetSeconds !== null
    && syncOffsetSeconds !== undefined
    && Number.isFinite(Number(syncOffsetSeconds));
  const nextSubtitleKey = String(subtitleKey || "");
  // 중단된 로드가 키를 먼저 바꿔 두어도 판정이 틀어지지 않도록, 실제로 적용을 마친
  // 자막의 키(appliedSubtitleKey)와 비교합니다.
  const isNewSubtitle = !nextSubtitleKey
    || subtitles.length === 0
    || nextSubtitleKey !== appliedSubtitleKey;
  activeSubtitleKey = nextSubtitleKey;

  // 자동 싱크는 내부 기준값으로 유지합니다. 처음 보는 자막은 ±0초로 시작하고,
  // 이전에 본 정확히 같은 자막은 마지막 사용자 조절값을 복원합니다.
  subtitleBaseOffset = hasAutomaticSync ? Number(syncOffsetSeconds) : 0;
  if (isNewSubtitle) {
    _cancelPostAdSyncTimers();
    const result = await chrome.storage.local.get("subtitleOffsets");
    if (loadGeneration !== subtitleLoadGeneration) return false;

    const subtitleOffsets = result.subtitleOffsets || {};
    const preferenceKeys = [nextSubtitleKey, String(legacySubtitleKey || "")]
      .filter(Boolean);
    let restoredOffset = 0;
    for (const key of preferenceKeys) {
      if (!Object.prototype.hasOwnProperty.call(subtitleOffsets, key)) continue;
      const candidate = Number(subtitleOffsets[key]);
      if (Number.isFinite(candidate)) {
        restoredOffset = candidate;
        break;
      }
    }

    subtitleOffset = restoredOffset;
    settings.offset = restoredOffset;
    if (activeSubtitleKey) {
      // 파일명 기반 구버전 값을 영상·언어·세션 기반 키로 자동 이전합니다.
      subtitleOffsets[activeSubtitleKey] = restoredOffset;
    }
    await chrome.storage.local.set({
      subtitleOffset: restoredOffset,
      subtitleOffsets,
    });
    if (loadGeneration !== subtitleLoadGeneration) return false;
  } else {
    settings.offset = subtitleOffset;
  }

  subtitles = parseSRT(srtContent);
  appliedSubtitleKey = nextSubtitleKey;
  // 실시간 번역 갱신처럼 같은 자막을 다시 받을 때는 메타데이터가 비어 오면 기존 값을 유지합니다.
  if (subtitleMeta || isNewSubtitle) activeSubtitleMeta = subtitleMeta || null;
  if (isNewSubtitle) _resetRealtimeCcSyncState();
  currentSubIndex = -1;
  // dualContent가 null이면 같은 자막의 갱신일 때만 이전 이중자막을 유지합니다.
  // 실시간 번역 갱신은 매번 원문을 다시 보내지 않아도 되기 때문입니다.
  // 다른 자막으로 바뀐 경우에는 옛 영상의 원문이 남지 않게 비웁니다. 빈 문자열도 지웁니다.
  if (dualContent !== null || isNewSubtitle) {
    dualSubtitles = dualContent ? parseSRT(dualContent) : [];
    currentDualSubIndex = -1;
  }

  console.log(
    `[Jimaku] ${subtitles.length}개 자막 로드됨 `
    + `(자동 싱크: ${subtitleBaseOffset}s, 사용자 조절: ${subtitleOffset}s)`,
  );
  if (subtitles.length > 0) {
    console.log(`[Jimaku] 첫 자막: ${subtitles[0].start}s ~ ${subtitles[0].end}s "${subtitles[0].text}"`);
    console.log(`[Jimaku] 마지막 자막: ${subtitles[subtitles.length-1].start}s ~ ${subtitles[subtitles.length-1].end}s`);
  }

  // 오버레이 생성
  createOverlay();
  applySettings();

  await _initWatchSession(subtitleMeta, nextSubtitleKey, legacySubtitleKey);
  if (loadGeneration !== subtitleLoadGeneration) return false;

  console.log(`[Jimaku] 오버레이 생성됨, overlayEl:`, !!overlayEl, "prevTextEl:", !!prevTextEl, "currTextEl:", !!currTextEl);

  // 비디오 요소 찾기 및 동기화 시작
  findVideoAndSync();
  if (isNewSubtitle && subtitleOffset === 0 && activeSubtitleMeta?.sessionId
      && globalThis.JimakuVideoState.isAdSupportedStreamingUrl(location.href)) {
    _scheduleInitialCcSync();
  }
  return true;
}

// ─── 자막 시청 이력(언제·어떤 자막·어디까지) 추적 ───

function _formatWatchSeconds(sec) {
  const s = Math.max(0, Math.floor(Number(sec) || 0));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const r = s % 60;
  if (h > 0) {
    return `${h}:${String(m).padStart(2, "0")}:${String(r).padStart(2, "0")}`;
  }
  return `${m}:${String(r).padStart(2, "0")}`;
}

function _resolveWatchHistoryId(meta, subtitleKey, legacySubtitleKey) {
  const rawSession = String(meta?.sessionId || "").trim().replace(/\.srt$/i, "");
  if (rawSession) return rawSession;
  const rawFile = String(meta?.filename || legacySubtitleKey || "").trim().replace(/\.srt$/i, "");
  if (rawFile) return rawFile;
  const key = String(subtitleKey || "");
  const idMatch = key.match(/\|(?:id|fn):([^|]+)$/);
  if (idMatch?.[1]) return idMatch[1].replace(/\.srt$/i, "");
  return key || "";
}

async function _initWatchSession(meta, subtitleKey, legacySubtitleKey) {
  const historyId = _resolveWatchHistoryId(meta, subtitleKey, legacySubtitleKey);
  if (!historyId || subtitles.length === 0) {
    activeWatchSession = null;
    return;
  }
  let existing = null;
  try {
    const stored = await chrome.storage.local.get(WATCH_HISTORY_STORAGE_KEY);
    const candidate = stored?.[WATCH_HISTORY_STORAGE_KEY]?.[historyId] || null;
    existing = candidate && !candidate.clearedAt ? candidate : null;
  } catch (_err) {}

  const lastCueEnd = subtitles.length > 0 ? Math.ceil(subtitles[subtitles.length - 1].end || 0) : 0;
  const nowIso = new Date().toISOString();

  activeWatchSession = {
    id: historyId,
    sessionId: String(meta?.sessionId || existing?.sessionId || historyId).replace(/\.srt$/i, ""),
    filename: String(meta?.filename || legacySubtitleKey || existing?.filename || `${historyId}.srt`),
    title: String(meta?.title || existing?.title || document.title || "").trim(),
    language: String(meta?.language || existing?.language || ""),
    source: String(meta?.source || existing?.source || ""),
    url: String(meta?.url || existing?.url || location.href),
    subtitleKey: String(subtitleKey || existing?.subtitleKey || ""),
    totalCues: subtitles.length,
    lastCueEndSeconds: lastCueEnd,
    seenCueIndices: new Set(),
    baseDisplayedCueCount: Number(existing?.displayedCueCount) || 0,
    maxCueIndex: Number.isFinite(Number(existing?.maxCueIndex)) ? Number(existing.maxCueIndex) : -1,
    lastCueIndex: Number.isFinite(Number(existing?.lastCueIndex)) ? Number(existing.lastCueIndex) : -1,
    lastCueText: String(existing?.lastCueText || ""),
    lastPositionSeconds: Number(existing?.lastPositionSeconds) || 0,
    maxPositionSeconds: Number(existing?.maxPositionSeconds) || 0,
    durationSeconds: Number(existing?.durationSeconds) || lastCueEnd,
    totalDisplayedSeconds: Number(existing?.totalDisplayedSeconds) || 0,
    firstWatchedAt: existing?.firstWatchedAt || nowIso,
    lastWatchedAt: nowIso,
    completed: Boolean(existing?.completed),
    prevSavedPositionSeconds: Number(existing?.lastPositionSeconds) || 0,
    prevCompleted: Boolean(existing?.completed),
    lastTickPerfMs: null,
    lastSavedPerfMs: 0,
    dirty: true,
  };
  // 자막을 켠 사실 자체를 즉시 기록해 두어 짧은 확인도 이력에 남깁니다.
  _flushWatchProgress();
}

function _getResumeToastSuffix() {
  if (!activeWatchSession) return "";
  const prevSec = Number(activeWatchSession.prevSavedPositionSeconds) || 0;
  if (prevSec < 60 || activeWatchSession.prevCompleted) return "";
  const currentVideo = videoEl || pickPlaybackVideo();
  const curSec = Number(currentVideo?.currentTime) || 0;
  if (curSec + 45 >= prevSec) return "";
  const dur = Number(activeWatchSession.durationSeconds) || 0;
  const pct = dur > 0 ? ` · ${Math.min(99, Math.round((prevSec / dur) * 100))}%` : "";
  return ` (이전 시청: ${_formatWatchSeconds(prevSec)}${pct})`;
}

function _buildWatchHistorySnapshot() {
  if (!activeWatchSession) return null;
  const s = activeWatchSession;
  const duration = Math.max(Number(s.durationSeconds) || 0, Number(s.lastCueEndSeconds) || 0);
  const bestPos = Math.max(Number(s.maxPositionSeconds) || 0, Number(s.lastPositionSeconds) || 0);
  const posRatio = duration > 0 ? Math.min(1, Math.max(0, bestPos / duration)) : 0;
  const cueRatio = s.totalCues > 0 && s.maxCueIndex >= 0
    ? Math.min(1, Math.max(0, (s.maxCueIndex + 1) / s.totalCues))
    : 0;
  const progressRatio = posRatio > 0 ? posRatio : cueRatio;
  const completed = Boolean(
    s.completed
    || progressRatio >= 0.9
    || (s.totalCues > 0 && s.maxCueIndex >= s.totalCues - 2 && progressRatio >= 0.8),
  );
  const displayedCueCount = Math.min(
    s.totalCues,
    Math.max(s.baseDisplayedCueCount, s.seenCueIndices.size),
  );
  return {
    id: s.id,
    sessionId: s.sessionId,
    filename: s.filename,
    title: s.title,
    language: s.language,
    source: s.source,
    url: s.url,
    subtitleKey: s.subtitleKey,
    firstWatchedAt: s.firstWatchedAt,
    lastWatchedAt: s.lastWatchedAt,
    lastPositionSeconds: Math.floor(Number(s.lastPositionSeconds) || 0),
    maxPositionSeconds: Math.floor(bestPos),
    durationSeconds: Math.round(duration),
    progressRatio: Number(progressRatio.toFixed(4)),
    displayedCueCount,
    maxCueIndex: s.maxCueIndex,
    lastCueIndex: s.lastCueIndex,
    totalCues: s.totalCues,
    lastCueText: s.lastCueText,
    totalDisplayedSeconds: Math.round(Number(s.totalDisplayedSeconds) || 0),
    completed,
  };
}

function _flushWatchProgress(resetSession = false) {
  if (!activeWatchSession) return;
  const snapshot = _buildWatchHistorySnapshot();
  if (resetSession) {
    activeWatchSession = null;
  } else {
    activeWatchSession.dirty = false;
    activeWatchSession.lastSavedPerfMs = performance.now();
  }
  if (!snapshot || !snapshot.id) return;
  try {
    chrome.storage?.local?.get(WATCH_HISTORY_STORAGE_KEY, (stored) => {
      const map = { ...(stored?.[WATCH_HISTORY_STORAGE_KEY] || {}) };
      const prev = map[snapshot.id];
      const hasMeaningfulProgress = Number(snapshot.maxPositionSeconds) > 0
        || Number(snapshot.maxCueIndex) >= 0
        || Number(snapshot.totalDisplayedSeconds) > 0
        || Boolean(snapshot.lastCueText);
      // 초기화 직후 RESET 이 firstWatchedAt 을 현재 시각으로 바꾸므로, 시작
      // 시각 비교만으로는 0 진행 스냅샷이 초기화를 되살립니다. 실제 진행이
      // 생기기 전에는 clearedAt 기록을 덮어쓰지 않습니다.
      if (prev?.clearedAt && !hasMeaningfulProgress) {
        return;
      }
      // 초기화 이전에 시작한 세션(다른 탭 등)은 매 틱 lastWatchedAt 이 갱신되므로
      // 시작 시각으로 비교해야 초기화가 되살아나지 않습니다. 초기화를 받은 탭은 시작 시각을 새로 씁니다.
      if (prev?.clearedAt && Date.parse(prev.clearedAt) > Date.parse(snapshot.firstWatchedAt)) {
        return;
      }
      // 모든 프레임에 자막이 로드되므로, 영상이 없는 iframe 의 오래된 값이 본 프레임 기록을 덮지 않게 합니다.
      if (
        prev?.lastWatchedAt && !prev.clearedAt
        && Date.parse(prev.lastWatchedAt) > Date.parse(snapshot.lastWatchedAt)
      ) {
        return;
      }
      map[snapshot.id] = snapshot;
      const keys = Object.keys(map);
      if (keys.length > WATCH_HISTORY_MAX_ITEMS) {
        keys
          .sort((a, b) => (Date.parse(map[a]?.lastWatchedAt || "") || 0) - (Date.parse(map[b]?.lastWatchedAt || "") || 0))
          .slice(0, keys.length - WATCH_HISTORY_MAX_ITEMS)
          .forEach((k) => delete map[k]);
      }
      chrome.storage?.local?.set({ [WATCH_HISTORY_STORAGE_KEY]: map });
    });
  } catch (_err) {}
}

function _updateWatchProgressOnTick(effectiveTime, index) {
  if (!activeWatchSession || overlayHiddenByUser) return;
  const s = activeWatchSession;
  const nowPerf = performance.now();
  const isPlaying = Boolean(videoEl && !videoEl.paused && !videoEl.ended);

  if (isPlaying) {
    if (s.lastTickPerfMs !== null) {
      const delta = (nowPerf - s.lastTickPerfMs) / 1000;
      if (delta > 0 && delta <= 2.5) {
        s.totalDisplayedSeconds += delta;
        s.dirty = true;
      }
    }
    s.lastTickPerfMs = nowPerf;
  } else {
    // 재생 → 일시정지로 바뀐 순간 바로 저장합니다(10초 주기를 기다리지 않음).
    const justPaused = s.lastTickPerfMs !== null;
    s.lastTickPerfMs = null;
    if (justPaused && s.dirty) {
      _flushWatchProgress(false);
    }
  }

  const videoDur = Number(videoEl?.duration);
  if (Number.isFinite(videoDur) && videoDur > 0) {
    s.durationSeconds = Math.max(s.durationSeconds || 0, Math.round(videoDur));
  }

  const posSec = Math.max(0, Number(effectiveTime) || 0);
  // 일시정지 상태에서 자막 없는 구간으로 이동해도 마지막 위치를 저장합니다.
  // 재생 중이거나 자막이 보일 때만 저장하면, 조용한 장면으로 스크럽한 뒤
  // 닫았을 때 예전 위치로 이어보기 됩니다.
  const seekedWhilePaused = !isPlaying
    && Math.abs(Math.floor(posSec) - s.lastPositionSeconds) >= 1;
  if (posSec > 0 && (isPlaying || index >= 0 || seekedWhilePaused)) {
    const floored = Math.floor(posSec);
    if (Math.abs(floored - s.lastPositionSeconds) >= 1) {
      s.lastPositionSeconds = floored;
      if (floored > s.maxPositionSeconds) {
        s.maxPositionSeconds = floored;
      }
      s.lastWatchedAt = new Date().toISOString();
      s.dirty = true;
    }
  }

  if (index >= 0 && subtitles[index]) {
    const prevSeenSize = s.seenCueIndices.size;
    s.seenCueIndices.add(index);
    s.lastCueIndex = index;
    if (index > s.maxCueIndex) {
      s.maxCueIndex = index;
    }
    const cleanText = String(subtitles[index].text || "").replace(/\s+/g, " ").trim();
    if (cleanText && cleanText !== s.lastCueText) {
      s.lastCueText = cleanText.slice(0, 80);
      s.dirty = true;
    }
    if (s.seenCueIndices.size !== prevSeenSize) {
      s.lastWatchedAt = new Date().toISOString();
      s.dirty = true;
    }
  }

  if (s.dirty && (s.lastSavedPerfMs === 0 || nowPerf - s.lastSavedPerfMs >= WATCH_HISTORY_FLUSH_INTERVAL_MS)) {
    _flushWatchProgress(false);
  }
}

// ─── 오버레이 생성 ───

function createOverlay() {
  // 기존 오버레이 제거 (변수 참조 + DOM 직접 탐색 모두)
  if (overlayEl) overlayEl.remove();
  document.querySelectorAll("#jimaku-overlay").forEach(el => el.remove());

  overlayEl = document.createElement("div");
  overlayEl.id = "jimaku-overlay";
  overlayEl.setAttribute("style", "all: initial;"); // 스타일 격리
  overlayHiddenByUser = false;
  _previewShown = false;

  const shadow = overlayEl.attachShadow({ mode: "closed" });

  // Shadow DOM 내부 스타일 — 2줄 자막
  const style = document.createElement("style");
  style.textContent = `
    :host {
      all: initial;
      position: fixed;
      inset: 0;
      z-index: 2147483647;
      pointer-events: none;
    }
    .jimaku-layer {
      position: fixed;
      display: flex;
      justify-content: center;
      align-items: center;
      pointer-events: none;
    }
    .jimaku-speech-layer {
      left: 0;
      right: 0;
    }
    .jimaku-container {
      display: flex;
      flex-direction: column;
      align-items: center;
      gap: 4px;
      max-width: 85%;
    }
    .jimaku-line {
      padding: 6px 18px;
      border-radius: 6px;
      color: white;
      text-align: center;
      text-wrap: balance;
      line-height: 1.4;
      font-family: "Noto Sans JP", "Hiragino Kaku Gothic ProN", "Yu Gothic", "Apple SD Gothic Neo", "Malgun Gothic", sans-serif;
      white-space: pre-wrap;
      word-break: break-word;
      text-shadow: -1.5px -1.5px 0 #000, 1.5px -1.5px 0 #000, -1.5px 1.5px 0 #000, 1.5px 1.5px 0 #000, 0px 2px 4px rgba(0, 0, 0, 0.8);
      transition: opacity 0.25s ease;
    }
    .jimaku-line:empty {
      display: none;
    }
    .jimaku-main-text {
      font-weight: 700;
      color: #ffffff;
      text-shadow: -1.5px -1.5px 0 #000, 1.5px -1.5px 0 #000, -1.5px 1.5px 0 #000, 1.5px 1.5px 0 #000, 0px 2px 6px rgba(0, 0, 0, 0.9);
    }
    .jimaku-dual-text {
      font-size: 0.76em;
      color: rgba(255, 255, 255, 0.88);
      margin-top: 6px;
      border-top: 1px solid rgba(255, 255, 255, 0.25);
      padding-top: 6px;
      text-shadow: -1px -1px 0 #000, 1px -1px 0 #000, -1px 1px 0 #000, 1px 1px 0 #000, 0px 2px 4px rgba(0, 0, 0, 0.8);
    }
    .jimaku-prev {
      opacity: 0;
      font-size: 0.85em;
    }
    .jimaku-curr {
      opacity: 0;
    }
  `;

  speechLayerEl = document.createElement("div");
  speechLayerEl.className = "jimaku-layer jimaku-speech-layer";
  const speechContainer = document.createElement("div");
  speechContainer.className = "jimaku-container";

  prevTextEl = document.createElement("div");
  prevTextEl.className = "jimaku-line jimaku-prev";

  currTextEl = document.createElement("div");
  currTextEl.className = "jimaku-line jimaku-curr";

  speechContainer.appendChild(prevTextEl);
  speechContainer.appendChild(currTextEl);
  speechLayerEl.appendChild(speechContainer);

  shadow.appendChild(style);
  shadow.appendChild(speechLayerEl);
  attachOverlayToHost();

  applySettings();
}

function getOverlayParent() {
  const fsEl = document.fullscreenElement || document.webkitFullscreenElement || document.mozFullScreenElement || document.msFullscreenElement;
  if (fsEl) return fsEl;
  return document.body || document.documentElement;
}

function attachOverlayToHost() {
  const targetParent = getOverlayParent();
  if (!targetParent) return;
  if (overlayEl && overlayEl.parentElement !== targetParent) {
    targetParent.appendChild(overlayEl);
  }
  if (osdEl && osdEl.parentElement !== targetParent) {
    targetParent.appendChild(osdEl);
  }
  if (toastEl && toastEl.parentElement !== targetParent) {
    targetParent.appendChild(toastEl);
  }
}

function applySettings() {
  if (!overlayEl || !currTextEl || !prevTextEl || !speechLayerEl) return;

  // 음성 자막 위치
  if (settings.position === "top") {
    speechLayerEl.style.top = "5%";
    speechLayerEl.style.bottom = "auto";
  } else {
    speechLayerEl.style.bottom = "8%";
    speechLayerEl.style.top = "auto";
  }

  // 글꼴 크기 — 현재 줄에 적용, 이전 줄은 CSS에서 0.85em 비율로 자동 축소
  currTextEl.style.fontSize = `${settings.fontSize}px`;
  prevTextEl.style.fontSize = `${Math.round(settings.fontSize * 0.85)}px`;

  // 배경 투명도
  const opacity = settings.bgOpacity / 100;
  const bgColor = `rgba(0, 0, 0, ${opacity})`;
  currTextEl.style.backgroundColor = bgColor;
  prevTextEl.style.backgroundColor = bgColor;

}

function hideOverlay() {
  // 저장값을 읽는 중 사용자가 숨긴 경우 늦게 도착한 로드가 다시 표시되지 않게 합니다.
  _flushWatchProgress(true);
  subtitleLoadGeneration += 1;
  if (overlayEl) {
    overlayEl.remove();
    overlayEl = null;
    speechLayerEl = null;
    prevTextEl = null;
    currTextEl = null;
  }
  if (prevFadeTimer) {
    clearTimeout(prevFadeTimer);
    prevFadeTimer = null;
  }
  if (prevClearTimer) {
    clearTimeout(prevClearTimer);
    prevClearTimer = null;
  }
  if (currClearTimer) {
    clearTimeout(currClearTimer);
    currClearTimer = null;
  }
  stopSync();
  subtitles = [];
  currentSubIndex = -1;
  dualSubtitles = [];
  currentDualSubIndex = -1;
  activeSubtitleKey = "";
  appliedSubtitleKey = "";
  activeSubtitleMeta = null;
  _resetRealtimeCcSyncState();
}

// ─── 비디오 동기화 ───

function pickPlaybackVideo() {
  return _findMainVideo() || document.querySelector("video");
}

// 윗줄(이전 대사)을 비웁니다. 탐색·오프셋 변경·광고 복귀처럼 시간이 이어지지 않을 때 씁니다.
function _clearPrevLine() {
  if (prevFadeTimer) {
    clearTimeout(prevFadeTimer);
    prevFadeTimer = null;
  }
  if (prevClearTimer) {
    clearTimeout(prevClearTimer);
    prevClearTimer = null;
  }
  if (prevTextEl) {
    prevTextEl.innerHTML = "";
    prevTextEl.style.opacity = "0";
  }
}

// 직전 대사를 윗줄에 올려도 되는지 봅니다. 현재 위치가 그 대사 바로 뒤로 이어질 때만 참입니다.
function _isPrevLineContinuous(prevIndex, index, currentTime) {
  const prevCue = subtitles[prevIndex];
  if (!prevCue) return false;
  if (currentTime < prevCue.start) return false; // 되감기
  if (index >= 0 && (index <= prevIndex || index - prevIndex > 2)) return false; // 건너뛰기
  return currentTime - prevCue.end <= 3;
}

function _onVideoSeeked() {
  _clearPrevLine();
  // 탐색 직후에는 넷플릭스 타임라인 슬라이더(movieClock)를 바로 읽어 시각을 맞춥니다.
  if (videoEl) _observeAdPlaybackState(videoEl, true);
  _onVideoSeekOrPlay();
}

function _onVideoSeekOrPlay() {
  _lastRenderedVideoTime = NaN;
  onTimeUpdate();
}

function syncTrackedVideo(reason = "", force = false) {
  const nextVideo = pickPlaybackVideo();
  if (!force && nextVideo === videoEl) {
    return false;
  }

  if (videoEl) {
    videoEl.removeEventListener("timeupdate", onTimeUpdate);
    videoEl.removeEventListener("play", _onVideoSeekOrPlay);
    videoEl.removeEventListener("seeked", _onVideoSeeked);
  }

  videoEl = nextVideo;
  _lastRenderedVideoTime = NaN;
  if (!videoEl) {
    return false;
  }

  videoEl.addEventListener("timeupdate", onTimeUpdate);
  videoEl.addEventListener("play", _onVideoSeekOrPlay);
  videoEl.addEventListener("seeked", _onVideoSeeked);
  if (_previewShown) {
    // 영상이 없을 때 띄운 첫 대사 미리보기는 영상이 붙으면 현재 위치 기준으로 다시 그립니다.
    _previewShown = false;
    if (currTextEl) {
      currTextEl.innerHTML = "";
      currTextEl.style.opacity = "0";
    }
  }
  startRenderPolling();
  onTimeUpdate();

  const reasonLabel = reason ? ` (${reason})` : "";
  console.log(`[Jimaku] 자막 동기화 대상 비디오 연결${reasonLabel} (currentTime: ${videoEl.currentTime}s)`);
  return true;
}

function findVideoAndSync() {
  stopSync();

  if (syncTrackedVideo("initial", true)) {
    // 비디오가 변경될 수 있으므로 주기적으로 확인
    syncInterval = setInterval(() => {
      if (_stopIfOrphaned()) return;
      if (syncTrackedVideo("swap")) {
        console.log("Jimaku: 메인 비디오 요소 감지, 동기화 재연결");
      }
    }, 3000);
  } else {
    // 비디오가 아직 없을 때만 첫 번째 자막을 미리보기로 표시합니다.
    if (subtitles.length > 0 && currTextEl) {
      currTextEl.innerHTML = `<div class="jimaku-main-text">${_escapeHtml(subtitles[0].text)}</div>`;
      currTextEl.style.opacity = "1";
      _previewShown = true;
      console.log(`[Jimaku] 미리보기 표시: "${subtitles[0].text}"`);
    }
    // 비디오가 아직 없으면 주기적으로 재시도
    console.log("[Jimaku] 비디오 요소 대기 중...");
    syncInterval = setInterval(() => {
      if (_stopIfOrphaned()) return;
      if (syncTrackedVideo("late_discovery", true)) {
        console.log("Jimaku: 비디오 요소 발견, 동기화 시작");
        clearInterval(syncInterval);
        // 비디오 변경 감시용 새 인터벌
        syncInterval = setInterval(() => {
          if (_stopIfOrphaned()) return;
          if (syncTrackedVideo("swap")) {
            console.log("Jimaku: 메인 비디오 요소 감지, 동기화 재연결");
          }
        }, 3000);
      }
    }, 1000);
  }
}

function startRenderPolling() {
  if (renderPollTimer) {
    clearInterval(renderPollTimer);
    renderPollTimer = null;
  }

  renderPollTimer = setInterval(() => {
    if (_stopIfOrphaned()) return;
    if (document.visibilityState === "hidden") return;
    if (videoEl && videoEl.paused && _lastRenderedVideoTime === videoEl.currentTime) {
      return;
    }
    attachOverlayToHost();
    onTimeUpdate();
  }, SUBTITLE_POLL_MS);
}

function _renderSubtitleHtml(mainText, dualText = "") {
  if (dualText) {
    return `<div class="jimaku-main-text">${_escapeHtml(mainText)}</div>`
      + `<div class="jimaku-dual-text">${_escapeHtml(dualText)}</div>`;
  }
  return `<div class="jimaku-main-text">${_escapeHtml(mainText)}</div>`;
}

function onTimeUpdate() {
  if (!videoEl || !currTextEl || !prevTextEl) return;

  const adState = _observeAdPlaybackState(videoEl);
  if (adState.isAdPlaying) {
    return;
  }

  _lastRenderedVideoTime = videoEl.currentTime;

  // 오프셋 적용: 양수 오프셋 = 자막을 앞당김 (영상 시간 기준으로 더 뒤의 자막을 보여줌)
  const effectiveTime = Number.isFinite(adState.effectiveContentTimeSeconds)
    ? adState.effectiveContentTimeSeconds
    : videoEl.currentTime;
  const currentTime = effectiveTime + subtitleBaseOffset + subtitleOffset;

  // 화면에 보이는 한국어 CC 를 가볍게 기록해 둡니다(350ms 간격). 자동 싱크의 근거가 됩니다.
  const sampleNowMs = Date.now();
  if (sampleNowMs - _lastLiveCcSampleAtMs >= LIVE_CC_SAMPLE_INTERVAL_MS) {
    _lastLiveCcSampleAtMs = sampleNowMs;
    try {
      _sampleLiveCcCaption(effectiveTime);
    } catch (_error) {
      // CC 관찰 실패는 자막 표시에 영향을 주지 않습니다.
    }
  }

  // 이진 탐색으로 현재 시간에 해당하는 자막 찾기
  const index = subtitles.length > 0 ? findSubtitleIndex(currentTime, subtitles) : -1;
  const dualEnabled = Boolean(settings.showDualSubtitles && dualSubtitles.length > 0);
  const dualIndex = dualEnabled ? findSubtitleIndex(currentTime, dualSubtitles) : -1;

  if (index !== currentSubIndex || dualIndex !== currentDualSubIndex) {
    const primaryChanged = index !== currentSubIndex;
    const hadPrev = currentSubIndex >= 0 && currentSubIndex < subtitles.length;

    if (index >= 0) {
      // ── 새 자막 등장 또는 이중 자막 갱신 ──
      if (currClearTimer) {
        clearTimeout(currClearTimer);
        currClearTimer = null;
      }
      if (primaryChanged && hadPrev) {
        if (_isPrevLineContinuous(currentSubIndex, index, currentTime)) {
          // 이전 줄에는 주 자막만 간결하게 올려 화면 가림을 줄입니다.
          prevTextEl.innerHTML = _renderSubtitleHtml(subtitles[currentSubIndex].text);
          prevTextEl.style.opacity = "0.55";
        } else {
          // 되감기·건너뛰기 뒤에는 현재 위치와 무관한 대사를 올리지 않습니다.
          _clearPrevLine();
        }
      }
      const mainText = subtitles[index].text;
      const dualText = dualIndex >= 0 ? dualSubtitles[dualIndex].text : "";
      currTextEl.innerHTML = _renderSubtitleHtml(mainText, dualText);
      currTextEl.style.opacity = "1";

      // 이전 줄 페이드아웃 타이머 취소 (새 자막이 들어왔으므로)
      if (prevFadeTimer) {
        clearTimeout(prevFadeTimer);
        prevFadeTimer = null;
      }
      if (prevClearTimer) {
        clearTimeout(prevClearTimer);
        prevClearTimer = null;
      }
    } else if (dualIndex >= 0) {
      // 주 자막 공백 구간이지만 보조 자막이 활성화된 경우
      if (currClearTimer) {
        clearTimeout(currClearTimer);
        currClearTimer = null;
      }
      currTextEl.innerHTML = `<div class="jimaku-dual-text" style="border-top:none;margin-top:0;padding-top:0;">${_escapeHtml(dualSubtitles[dualIndex].text)}</div>`;
      currTextEl.style.opacity = "1";
    } else {
      // ── 자막 없는 구간 (갭) ──
      if (hadPrev) {
        if (_isPrevLineContinuous(currentSubIndex, index, currentTime)) {
          prevTextEl.innerHTML = _renderSubtitleHtml(subtitles[currentSubIndex].text);
          prevTextEl.style.opacity = "0.55";
        } else {
          _clearPrevLine();
        }
      }
      currTextEl.style.opacity = "0";
      if (currClearTimer) clearTimeout(currClearTimer);
      currClearTimer = setTimeout(() => {
        if (currentSubIndex === -1 && currentDualSubIndex === -1 && currTextEl) {
          currTextEl.innerHTML = "";
        }
        currClearTimer = null;
      }, 260);

      // 갭이 지속되면 이전 줄도 서서히 숨긴 뒤 DOM을 비워 상단 위치 밀림을 막습니다 (3초 후)
      if (prevFadeTimer) clearTimeout(prevFadeTimer);
      if (prevClearTimer) {
        clearTimeout(prevClearTimer);
        prevClearTimer = null;
      }
      prevFadeTimer = setTimeout(() => {
        if (currentSubIndex === -1 && prevTextEl) {
          prevTextEl.style.opacity = "0";
          prevClearTimer = setTimeout(() => {
            if (currentSubIndex === -1 && prevTextEl) {
              prevTextEl.innerHTML = "";
            }
            prevClearTimer = null;
          }, 260);
        }
        prevFadeTimer = null;
      }, 3000);
    }

    currentSubIndex = index;
    currentDualSubIndex = dualIndex;
  }

  _updateWatchProgressOnTick(effectiveTime, index);
}

function _escapeHtml(str) {
  if (!str) return "";
  return str
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#039;");
}

function findSubtitleIndex(time, subtitleList = subtitles) {
  if (!subtitleList || subtitleList.length === 0) return -1;

  // 1차: 정확한 구간 포함(sub.start <= time <= sub.end)을 이진 탐색으로 우선 찾습니다.
  // start <= time 인 가장 마지막 자막을 찾은 뒤, 겹친 인접 자막까지 확인합니다.
  let low = 0;
  let high = subtitleList.length - 1;
  let candidate = -1;
  while (low <= high) {
    const mid = Math.floor((low + high) / 2);
    if (subtitleList[mid].start <= time) {
      candidate = mid;
      low = mid + 1;
    } else {
      high = mid - 1;
    }
  }

  if (candidate >= 0) {
    if (time <= subtitleList[candidate].end) {
      return candidate;
    }
    // 이전 자막이 현재 자막을 감싸는(겹침) 경우 최대 3칸 뒤로 확인
    for (let i = candidate - 1; i >= Math.max(0, candidate - 3); i -= 1) {
      if (time >= subtitleList[i].start && time <= subtitleList[i].end) {
        return i;
      }
    }
  }

  // 2차: 정확한 포함 자막이 없을 때만 경계 오차(SUBTITLE_TIME_EPSILON)를 허용합니다.
  if (candidate >= 0 && time <= subtitleList[candidate].end + SUBTITLE_TIME_EPSILON) {
    return candidate;
  }
  const nextIdx = candidate + 1;
  if (
    nextIdx < subtitleList.length
    && time >= subtitleList[nextIdx].start - SUBTITLE_TIME_EPSILON
    && time <= subtitleList[nextIdx].end + SUBTITLE_TIME_EPSILON
  ) {
    return nextIdx;
  }

  return -1; // 해당 시간에 자막 없음
}

function stopSync() {
  if (syncInterval) {
    clearInterval(syncInterval);
    syncInterval = null;
  }
  if (renderPollTimer) {
    clearInterval(renderPollTimer);
    renderPollTimer = null;
  }
  if (videoEl) {
    videoEl.removeEventListener("timeupdate", onTimeUpdate);
    videoEl.removeEventListener("play", _onVideoSeekOrPlay);
    videoEl.removeEventListener("seeked", _onVideoSeeked);
    videoEl = null;
  }
  _lastRenderedVideoTime = NaN;
}

function onFullscreenChange() {
  for (const t of _fullscreenTimers) clearTimeout(t);
  _fullscreenTimers = [];
  attachOverlayToHost();
  for (const delay of [100, 300, 600]) {
    _fullscreenTimers.push(setTimeout(() => {
      attachOverlayToHost();
    }, delay));
  }
}

const _FULLSCREEN_EVENTS = ["fullscreenchange", "webkitfullscreenchange", "mozfullscreenchange", "MSFullscreenChange"];
_FULLSCREEN_EVENTS.forEach((evt) => {
  document.addEventListener(evt, onFullscreenChange, { passive: true });
  window.addEventListener(evt, onFullscreenChange, { passive: true });
});

// ─── 자막 오프셋 키보드 단축키 ───

function _onOffsetShortcutKeyDown(e) {
  // 자막이 없거나 Ctrl/Cmd 조합이면 무시합니다. Alt 는 큰 보폭(±5초)과 자동 싱크에 쓰이므로
  // 예전처럼 e.ctrlKey || e.metaKey || e.altKey 를 한꺼번에 막지 않습니다.
  if (subtitles.length === 0) return;
  if (e.ctrlKey || e.metaKey) return;

  if (e.isComposing) return;

  // 입력 필드(Shadow DOM 포함)에서는 무시
  const activeTarget = (typeof e.composedPath === "function" ? e.composedPath()[0] : null) || e.target;
  const tag = activeTarget?.tagName;
  if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT"
      || activeTarget?.isContentEditable || activeTarget?.getAttribute?.("role") === "textbox") return;

  // 한국어·일본어 IME 가 켜져 있으면 e.key 가 "Process" 가 되므로 e.code 도 함께 봅니다.
  const key = String(e.key || "");
  const code = String(e.code || "");

  // Alt+Shift+A : 한국어 CC 기준 자동 싱크
  if (e.altKey && e.shiftKey && (code === "KeyA" || key.toLowerCase() === "a")) {
    e.preventDefault();
    e.stopPropagation();
    triggerRealtimeCcSync({ trigger: "shortcut" }).catch(() => {});
    return;
  }

  // < , [ : 자막을 뒤로(늦춤). Alt 를 함께 누르면 5초 단위
  const isBackKey = key === "<" || key === "," || key === "[" || code === "Comma" || code === "BracketLeft";
  if (isBackKey) {
    const step = e.altKey ? -5 : -0.5;
    e.preventDefault();
    e.stopPropagation();
    setSubtitleOffset(subtitleOffset + step, { delta: step, source: "shortcut" });
    return;
  }

  // > . ] : 자막을 앞으로(앞당김). Alt 를 함께 누르면 5초 단위
  const isForwardKey = key === ">" || key === "." || key === "]" || code === "Period" || code === "BracketRight";
  if (isForwardKey) {
    const step = e.altKey ? 5 : 0.5;
    e.preventDefault();
    e.stopPropagation();
    setSubtitleOffset(subtitleOffset + step, { delta: step, source: "shortcut" });
    return;
  }

  // \ : 오프셋 초기화
  const isResetKey = !e.altKey && (key === "\\" || code === "Backslash");
  if (isResetKey) {
    e.preventDefault();
    e.stopPropagation();
    setSubtitleOffset(0, { reset: true, source: "shortcut" });
  }
}
// 사이트가 먼저 키를 가로채지 못하도록 window 캡처 단계에서 받습니다.
window.addEventListener("keydown", _onOffsetShortcutKeyDown, true);

function setSubtitleOffset(nextOffset, meta = {}) {
  const safeMeta = meta && typeof meta === "object" ? meta : {};
  if (safeMeta.source !== "cc_auto_sync") {
    lastManualOffsetAdjustAtMs = Date.now();
  }
  subtitleOffset = Math.round(nextOffset * 10) / 10;
  settings.offset = subtitleOffset;
  currentSubIndex = -1;
  currentDualSubIndex = -1;
  _clearPrevLine();
  _lastRenderedVideoTime = NaN;
  showOffsetOSD(safeMeta);
  saveOffset();
  onTimeUpdate(); // 즉시 반영
}

function toggleOverlayVisibility() {
  if (!overlayEl) return;
  overlayHiddenByUser = !overlayHiddenByUser;
  overlayEl.style.visibility = overlayHiddenByUser ? "hidden" : "";
  showToast(overlayHiddenByUser ? "字幕 자막 숨김" : "字幕 자막 표시");
}

// chrome.commands 단축키는 페이지 포커스와 무관하게 background에서 모든 프레임으로 전달됩니다.
function handleSubtitleCommand(command) {
  if (subtitles.length === 0) return false;
  switch (command) {
    case "subtitle-offset-forward":
      setSubtitleOffset(subtitleOffset + 0.5, { delta: 0.5, source: "command" });
      return true;
    case "subtitle-offset-back":
      setSubtitleOffset(subtitleOffset - 0.5, { delta: -0.5, source: "command" });
      return true;
    case "subtitle-offset-reset":
      setSubtitleOffset(0, { reset: true, source: "command" });
      return true;
    case "subtitle-toggle-visibility":
      toggleOverlayVisibility();
      return true;
    default:
      return false;
  }
}

function saveOffset() {
  chrome.storage.local.get("subtitleOffsets", (result) => {
    const subtitleOffsets = result.subtitleOffsets || {};
    if (activeSubtitleKey) {
      subtitleOffsets[activeSubtitleKey] = subtitleOffset;
    }
    chrome.storage.local.set({
      subtitleOffset,
      subtitleOffsets,
    });
  });
}

const OSD_FADE_MS = 2200;
const OSD_STYLE_TEXT = `
  .jimaku-osd-pill {
    display: flex;
    align-items: center;
    gap: 12px;
    padding: 9px 20px 9px 10px;
    border-radius: 999px;
    background: rgba(15, 20, 32, 0.92);
    color: #e8f1ff;
    border: 1.5px solid #64ffda;
    box-shadow: 0 6px 24px rgba(0, 0, 0, 0.5), 0 0 0 1px rgba(100, 255, 218, 0.14);
    -webkit-backdrop-filter: blur(12px) saturate(140%);
    backdrop-filter: blur(12px) saturate(140%);
    font-family: -apple-system, BlinkMacSystemFont, "Apple SD Gothic Neo", "Noto Sans KR", "Hiragino Sans", sans-serif;
    font-size: 15px;
    font-weight: 600;
    line-height: 1.3;
    transform-origin: center;
  }
  .jimaku-osd-badge {
    padding: 4px 11px;
    border-radius: 999px;
    background: #64ffda;
    color: #07202a;
    font-size: 14px;
    font-weight: 800;
    letter-spacing: 0.02em;
    white-space: nowrap;
    font-variant-numeric: tabular-nums;
  }
  .jimaku-osd-badge:empty,
  .jimaku-osd-detail:empty { display: none; }
  .jimaku-osd-text { display: flex; flex-direction: column; gap: 2px; max-width: min(78vw, 560px); }
  .jimaku-osd-value { font-size: 15px; font-weight: 700; }
  .jimaku-osd-detail { font-size: 12px; font-weight: 500; color: rgba(232, 241, 255, 0.72); }
  .jimaku-osd-pill[data-tone="warn"] { border-color: #ffb454; }
  .jimaku-osd-pill[data-tone="warn"] .jimaku-osd-badge { background: #ffb454; }
  .jimaku-osd-pill[data-tone="error"] { border-color: #ff6b6b; }
  .jimaku-osd-pill[data-tone="error"] .jimaku-osd-badge { background: #ff6b6b; }
  @keyframes jimaku-osd-pulse-a { 0% { transform: scale(1.07); } 100% { transform: scale(1); } }
  @keyframes jimaku-osd-pulse-b { 0% { transform: scale(1.07); } 100% { transform: scale(1); } }
  .jimaku-osd-pill[data-pulse="a"] { animation: jimaku-osd-pulse-a 0.28s ease-out; }
  .jimaku-osd-pill[data-pulse="b"] { animation: jimaku-osd-pulse-b 0.28s ease-out; }
  @media (prefers-reduced-motion: reduce) {
    .jimaku-osd-pill[data-pulse] { animation: none; }
  }
`;
let _osdPillEl = null;
let _osdBadgeEl = null;
let _osdValueEl = null;
let _osdDetailEl = null;
let _osdPulseFlip = false;

// OSD 호스트와 Shadow DOM 내용물을 한 번만 만듭니다. 사이트 CSS 가 OSD 모양을 바꾸지 못하게 합니다.
function _ensureOsdElements(parent) {
  if (!parent) return false;
  if (!osdEl) {
    osdEl = document.createElement("div");
    osdEl.id = "jimaku-osd";
    osdEl.setAttribute("role", "status");
    osdEl.setAttribute("aria-live", "polite");
    osdEl.style.cssText = "all: initial; position: fixed; top: 72px; left: 50%; "
      + "transform: translateX(-50%); z-index: 2147483647; pointer-events: none; "
      + "opacity: 0; transition: opacity 0.2s ease;";
    let root = osdEl;
    if (typeof osdEl.attachShadow === "function") {
      try {
        root = osdEl.attachShadow({ mode: "open" }) || osdEl;
      } catch (_error) {
        root = osdEl;
      }
    }
    const style = document.createElement("style");
    style.textContent = OSD_STYLE_TEXT;
    _osdPillEl = document.createElement("div");
    _osdPillEl.className = "jimaku-osd-pill";
    _osdBadgeEl = document.createElement("span");
    _osdBadgeEl.className = "jimaku-osd-badge";
    const textWrap = document.createElement("div");
    textWrap.className = "jimaku-osd-text";
    _osdValueEl = document.createElement("div");
    _osdValueEl.className = "jimaku-osd-value";
    _osdDetailEl = document.createElement("div");
    _osdDetailEl.className = "jimaku-osd-detail";
    textWrap.appendChild(_osdValueEl);
    textWrap.appendChild(_osdDetailEl);
    _osdPillEl.appendChild(_osdBadgeEl);
    _osdPillEl.appendChild(textWrap);
    root.appendChild(style);
    root.appendChild(_osdPillEl);
  }
  if (osdEl.parentElement !== parent) {
    parent.appendChild(osdEl);
  }
  return true;
}

function _renderOsd({ parent, badge = "", main = "", detail = "", tone = "info", durationMs = OSD_FADE_MS }) {
  if (!_ensureOsdElements(parent)) return;
  _osdPillEl.setAttribute("data-tone", tone);
  _osdBadgeEl.textContent = badge;
  _osdValueEl.textContent = main;
  _osdDetailEl.textContent = detail;
  osdEl.setAttribute("aria-label", [badge, main, detail].filter(Boolean).join(" · "));
  // 같은 키를 연달아 눌러도 눈에 띄도록, 서로 다른 애니메이션 이름을 번갈아 써서 펄스를 다시 재생합니다.
  _osdPulseFlip = !_osdPulseFlip;
  _osdPillEl.setAttribute("data-pulse", _osdPulseFlip ? "a" : "b");
  osdEl.style.opacity = "1";

  if (osdTimeout) clearTimeout(osdTimeout);
  osdTimeout = setTimeout(() => {
    if (osdEl) osdEl.style.opacity = "0";
    osdTimeout = null;
  }, durationMs);
}

function _describeOffsetBadge(meta) {
  if (meta.reset) return "↺ 초기화";
  if (meta.source === "cc_auto_sync" || meta.source === "audio_sync") return "✨ 자동 싱크";
  const delta = Number(meta.delta);
  if (Number.isFinite(delta) && delta !== 0) {
    const big = Math.abs(delta) >= 5;
    const arrow = delta > 0 ? (big ? "▶▶" : "▶") : (big ? "◀◀" : "◀");
    return `${arrow} ${delta > 0 ? "+" : "-"}${Math.abs(delta).toFixed(1)}s`;
  }
  return "⏱ 싱크";
}

function showOffsetOSD(meta = null) {
  const parent = getOverlayParent();
  if (!parent) return;
  const safeMeta = meta && typeof meta === "object" ? meta : {};
  const sign = subtitleOffset > 0 ? "+" : "";
  const dirLabel = subtitleOffset === 0
    ? "초기화"
    : (subtitleOffset > 0 ? "앞당김" : "늦춤");
  let detail = String(safeMeta.detail || "");
  if (!detail && safeMeta.source === "cc_auto_sync") detail = "한국어 CC 기준 자동 보정";
  _renderOsd({
    parent,
    badge: _describeOffsetBadge(safeMeta),
    main: `자막 싱크: ${sign}${subtitleOffset.toFixed(1)}초 (${dirLabel})`,
    detail,
    tone: "info",
    durationMs: OSD_FADE_MS,
  });
}

// 자동 싱크의 진행·경고 메시지를 같은 OSD 에 보여 줍니다.
function showSyncStatusOSD(message, tone = "info", durationMs = 2600) {
  const parent = getOverlayParent();
  if (!parent) return;
  const badges = { info: "✨ 자동 싱크", success: "✨ 자동 싱크", warn: "⚠ 싱크", error: "✖ 싱크" };
  _renderOsd({
    parent,
    badge: badges[tone] || badges.info,
    main: String(message || ""),
    detail: "",
    tone,
    durationMs,
  });
}

// 소리 대조 전후에 같은 회차가 정상 속도로 이어졌는지 확인합니다.
function _audioSyncState() {
  const sessionId = activeSubtitleMeta?.sessionId;
  if (!sessionId || !subtitles.length || !videoEl || activeSubtitleKey !== appliedSubtitleKey) {
    return { ok: false, error: "먼저 녹음 자막을 표시해 주세요." };
  }
  const clock = _observeAdPlaybackState(videoEl, true);
  if (clock.isAdPlaying || videoEl.paused || videoEl.seeking || videoEl.playbackRate !== 1) {
    return { ok: false, error: "본편을 1배속으로 재생하면서 눌러 주세요." };
  }
  return {
    ok: true, sessionId, key: activeSubtitleKey, generation: subtitleLoadGeneration,
    time: clock.effectiveContentTimeSeconds, at: Date.now(), base: subtitleBaseOffset,
    offset: subtitleOffset, adjustedAt: lastManualOffsetAdjustAtMs,
  };
}

function _applyAudioSync(snapshot, offset) {
  const now = _audioSyncState();
  if (!now.ok) return now;
  const elapsed = (now.at - snapshot?.at) / 1000;
  if (!snapshot?.ok || !Number.isFinite(offset) || !Number.isFinite(elapsed)
      || elapsed < 6.8 || elapsed > 20 || Math.abs(now.time - snapshot.time - elapsed) > 0.35
      || Math.abs(offset - now.offset) > 50
      || ["sessionId", "key", "generation", "base", "adjustedAt", "offset"].some(k => now[k] !== snapshot[k])) {
    return { ok: false, error: "재생 위치나 자막이 바뀌어 조절값을 유지했습니다. 다시 시도해 주세요." };
  }
  setSubtitleOffset(offset, { source: "audio_sync", detail: "녹음 WAV와 재생 소리 대조" });
  return { ok: true, offset: subtitleOffset };
}

// ─── 한국어 CC 기준 실시간 자동 싱크 ───

function _cancelPostAdSyncTimers() {
  for (const timer of _postAdSyncTimers) clearTimeout(timer);
  _postAdSyncTimers = [];
}

// 새 자막·URL 변경·숨김 때 CC 관찰 기록과 예약된 광고 후 싱크를 모두 비웁니다.
function _resetRealtimeCcSyncState() {
  clearTimeout(_initialCcSyncTimer);
  _initialCcSyncTimer = null;
  _liveCcObservations = [];
  cachedRecordedKoCues = null;
  cachedRecordedKoKey = "";
  // 새 자막을 그리는 첫 동기화에서 화면에 남아 있던 이전 CC 를 바로 기록하지 않습니다.
  _lastLiveCcSampleAtMs = Date.now();
  _cancelPostAdSyncTimers();
}

// 화면에 나타난 한국어 CC 문구를 읽습니다. 자막 오버레이(#jimaku-overlay) 안의 글자는 제외합니다.
function _readLiveCcText() {
  const host = String(location.hostname || "").toLowerCase();
  const isInsideOwnOverlay = (el) => {
    try {
      if (overlayEl && (el === overlayEl || overlayEl.contains?.(el))) return true;
      return Boolean(el.closest?.("#jimaku-overlay"));
    } catch (_error) {
      return false;
    }
  };

  if (host === "netflix.com" || host.endsWith(".netflix.com")) {
    let nodes = Array.from(document.querySelectorAll(".player-timedtext-text-container"));
    if (!nodes.length) nodes = Array.from(document.querySelectorAll(".player-timedtext"));
    const parts = [];
    for (const el of nodes) {
      if (isInsideOwnOverlay(el)) continue;
      const text = String(el.innerText || el.textContent || "").replace(/\s+/g, " ").trim();
      if (text && !parts.includes(text)) parts.push(text);
    }
    return parts.join(" ");
  }

  if (host === "tving.com" || host.endsWith(".tving.com")) {
    const tracks = videoEl?.textTracks;
    if (!tracks) return "";
    const parts = [];
    for (const track of Array.from(tracks)) {
      if (!track || (track.kind !== "subtitles" && track.kind !== "captions")) continue;
      if (track.mode === "disabled") continue;
      const cues = track.activeCues ? Array.from(track.activeCues) : [];
      for (const cue of cues) {
        const text = String(cue?.text || "").replace(/<[^>]+>/g, " ").replace(/\s+/g, " ").trim();
        if (text && !parts.includes(text)) parts.push(text);
      }
    }
    return parts.join(" ");
  }
  return "";
}

// 현재 화면의 CC 를 관찰 기록(최대 15개)에 남깁니다. 광고 중이거나 효과음뿐이면 기록하지 않습니다.
function _sampleLiveCcCaption(effectiveTime) {
  const CcSync = globalThis.JimakuCcSync;
  if (!CcSync || subtitles.length === 0) return null;
  if (!globalThis.JimakuVideoState.isAdSupportedStreamingUrl(location.href)) return null;
  if (lastAdPlaybackState?.isAdPlaying) return null;
  const time = Number(effectiveTime);
  if (!Number.isFinite(time)) return null;

  const text = _readLiveCcText();
  if (!text) return null;
  const normalized = CcSync.normalizeKoreanForSync(text);
  if (!normalized) return null;

  const last = _liveCcObservations[_liveCcObservations.length - 1];
  if (last && last.normalized === normalized
      && Math.abs(time - last.effectiveTime) <= LIVE_CC_REPEAT_GAP_SECONDS) {
    return null;
  }
  const observation = { text, normalized, effectiveTime: time, capturedAtMs: Date.now() };
  _liveCcObservations.push(observation);
  if (_liveCcObservations.length > LIVE_CC_OBSERVATION_LIMIT) {
    _liveCcObservations = _liveCcObservations.slice(-LIVE_CC_OBSERVATION_LIMIT);
  }
  return observation;
}

// 배경 서비스 워커에 메시지를 보내고 응답을 기다립니다. 실패해도 예외 대신 null 을 줍니다.
function _requestBackground(message) {
  try {
    return Promise.resolve(chrome.runtime.sendMessage(message)).then(
      (response) => response || null,
      () => null,
    );
  } catch (_error) {
    return Promise.resolve(null);
  }
}

function _parseRecordedKoContent(content) {
  const text = String(content || "");
  if (!text.trim()) return [];
  try {
    return parseSRT(text);
  } catch (_error) {
    return [];
  }
}

// 이미 메모리에 있는 한국어 원문 큐를 돌려줍니다. 없으면 null.
function _getLocalRecordedKoCues() {
  if (activeSubtitleMeta?.language === "ko" && subtitles.length > 0) return subtitles;
  // 일본어 자막의 이중 자막 트랙이 한국어 원문입니다.
  if (dualSubtitles.length > 0 && activeSubtitleMeta?.language === "ja") return dualSubtitles;
  if (cachedRecordedKoCues && cachedRecordedKoKey === activeSubtitleKey) return cachedRecordedKoCues;
  return null;
}

function _buildCcSyncFailureHint({ recordedKoCues, hadCcSource }) {
  if (!recordedKoCues || recordedKoCues.length === 0) {
    return "이 자막의 한국어 원문 파일이 없어 자동 싱크를 할 수 없습니다.";
  }
  if (!hadCcSource) {
    return "한국어 CC를 찾지 못했습니다. 팝업에서 ‘소리로 맞추기’를 누르거나 한국어 자막(CC)을 잠깐 켠 뒤 다시 눌러 주세요.";
  }
  return "현재 구간에서 일치하는 한국어 대사를 더 찾지 못했습니다. 대사가 나온 직후 다시 시도해 주세요.";
}

// 한국어 CC 와 녹음 한국어 자막을 비교해 자막 오프셋을 맞춥니다.
// 팝업·단축키 외에 처음 불러온 시점과 광고 직후에도 점검합니다.
async function triggerRealtimeCcSync({ trigger = "manual" } = {}) {
  const CcSync = globalThis.JimakuCcSync;
  const afterAd = trigger === "auto_ad_exit";
  const isAuto = afterAd || trigger === "auto_load";
  if (!CcSync) {
    return { ok: false, reason: "cc_sync_unavailable", error: "자동 싱크 모듈을 불러오지 못했습니다." };
  }
  if (subtitles.length === 0 || !videoEl) {
    return { ok: false, reason: "no_subtitles", error: "자막이 표시 중일 때만 자동 싱크를 할 수 있습니다." };
  }
  if (_ccSyncInFlight) {
    return { ok: false, reason: "in_flight", error: "이미 자동 싱크를 확인하는 중입니다." };
  }
  if (activeSubtitleKey !== appliedSubtitleKey) {
    return { ok: false, reason: "subtitle_changed", error: "자막이 바뀌어 자동 싱크를 중단했습니다. 다시 시도해 주세요." };
  }
  if (isAuto) {
    if (afterAd && !adSkipSyncEnabled) return { ok: false, reason: "ad_skip_disabled" };
    if (Date.now() - lastManualOffsetAdjustAtMs < MANUAL_OFFSET_GRACE_MS) {
      return { ok: false, reason: "recent_manual_adjust" };
    }
    if (lastAdPlaybackState?.isAdPlaying) {
      return { ok: false, reason: "ad_playing" };
    }
  }

  _ccSyncInFlight = true;
  const loadGeneration = subtitleLoadGeneration;
  const manualAdjustAtStart = lastManualOffsetAdjustAtMs;
  try {
    if (!isAuto) showSyncStatusOSD("한국어 CC로 싱크 확인 중...", "info", 4000);

    const adState = _observeAdPlaybackState(videoEl, true);
    if (adState?.isAdPlaying) {
      const error = "광고가 끝난 뒤에 자동 싱크를 눌러 주세요.";
      if (!isAuto) showSyncStatusOSD(error, "warn", 3500);
      return { ok: false, reason: "ad_playing", error };
    }
    const effectiveTime = Number.isFinite(adState?.effectiveContentTimeSeconds)
      ? adState.effectiveContentTimeSeconds
      : Number(videoEl.currentTime) || 0;

    // 지금 화면에 떠 있는 CC 를 먼저 기록해 둡니다.
    _sampleLiveCcCaption(effectiveTime);

    let recordedKoCues = _getLocalRecordedKoCues();
    let referenceCcCues = [];
    let result = null;

    const tryLive = () => {
      const nowMs = Date.now();
      const observations = _liveCcObservations
        .filter((obs) => nowMs - obs.capturedAtMs <= LIVE_CC_RECENT_WINDOW_MS)
        .map((obs) => ({ text: obs.text, effectiveTime: obs.effectiveTime }));
      // 화면 CC 는 녹음의 어긋남과 재생 중 광고 시계의 어긋남을 모두 반영하므로 가장 먼저 씁니다.
      return {
        observations,
        result: CcSync.computeLiveDomCcSyncOffset({
          observations,
          recordedKoCues,
          subtitleBaseOffset,
          allowSingleStrongMatch: !isAuto,
        }),
      };
    };

    let liveObservationCount = 0;
    if (recordedKoCues && recordedKoCues.length > 0) {
      const live = tryLive();
      liveObservationCount = live.observations.length;
      if (live.result?.ok) result = live.result;
    }

    // 화면 CC 로 못 맞췄다면 배경 서비스에서 한국어 원문과 매니페스트 CC 를 받아 옵니다.
    if (!result) {
      const response = await _requestBackground({
        target: "background",
        type: "FETCH_REALTIME_CC_SYNC_DATA",
        subtitleMeta: activeSubtitleMeta,
        url: location.href,
        needRecordedKo: !recordedKoCues,
        needReferenceCc: true,
      });
      if (loadGeneration !== subtitleLoadGeneration) {
        return { ok: false, reason: "subtitle_changed", error: "자막이 바뀌어 자동 싱크를 중단했습니다. 다시 시도해 주세요." };
      }
      if (!recordedKoCues) {
        const fetched = _parseRecordedKoContent(response?.recordedKoContent);
        if (fetched.length > 0) {
          recordedKoCues = fetched;
          cachedRecordedKoCues = fetched;
          cachedRecordedKoKey = activeSubtitleKey;
        }
      }
      if (response?.referenceCcContent) {
        try {
          referenceCcCues = CcSync.parseReferenceCcDocument(
            response.referenceCcContent,
            response.referenceCcFormat || "",
          );
        } catch (_error) {
          referenceCcCues = [];
        }
      }

      if (recordedKoCues && recordedKoCues.length > 0) {
        // 방금 받은 한국어 원문으로 화면 CC 를 다시 시도합니다.
        const live = tryLive();
        liveObservationCount = live.observations.length;
        if (live.result?.ok) {
          result = live.result;
        } else if (referenceCcCues.length > 0) {
          const manifest = CcSync.computeLocalCcSyncOffset({
            recordedKoCues,
            referenceCcCues,
            currentVideoTime: effectiveTime,
            subtitleBaseOffset,
          });
          result = manifest;
        } else {
          result = live.result;
        }
      }
    }

    if (loadGeneration !== subtitleLoadGeneration) {
      return { ok: false, reason: "subtitle_changed", error: "자막이 바뀌어 자동 싱크를 중단했습니다. 다시 시도해 주세요." };
    }

    if (result?.ok) {
      if (manualAdjustAtStart !== lastManualOffsetAdjustAtMs) {
        return { ok: false, reason: "recent_manual_adjust", error: "방금 직접 조절한 값을 유지했습니다." };
      }
      if (lastAdPlaybackState?.isAdPlaying) return { ok: false, reason: "ad_playing" };
      if (afterAd && !adSkipSyncEnabled) return { ok: false, reason: "ad_skip_disabled" };
      const deltaFromCurrent = CcSync.roundOffset1(result.suggestedOffset - subtitleOffset);
      if (isAuto && Math.abs(deltaFromCurrent) < AUTO_SYNC_MIN_DELTA_SECONDS) {
        // 이미 맞는 싱크입니다. 조용히 넘어갑니다.
        return {
          ok: true,
          applied: false,
          offset: subtitleOffset,
          delta: deltaFromCurrent,
          method: result.method,
          confidence: result.confidence,
        };
      }
      setSubtitleOffset(result.suggestedOffset, {
        source: "cc_auto_sync",
        delta: deltaFromCurrent,
        detail: afterAd ? "광고 후 한국어 CC 자동 보정" : "한국어 CC 자동 싱크",
      });
      return {
        ok: true,
        applied: true,
        offset: subtitleOffset,
        delta: deltaFromCurrent,
        method: result.method,
        confidence: result.confidence,
      };
    }

    const reason = result?.reason || (recordedKoCues && recordedKoCues.length > 0 ? "no_matches" : "no_recorded_cues");
    if (isAuto) return { ok: false, reason };
    const error = _buildCcSyncFailureHint({
      recordedKoCues,
      hadCcSource: liveObservationCount > 0 || referenceCcCues.length > 0,
    });
    showSyncStatusOSD(error, "warn", 3500);
    return { ok: false, error, reason };
  } finally {
    _ccSyncInFlight = false;
  }
}

// 광고가 없는 회차도 처음 한 번 점검합니다. 이전에 맞춘 값과 로드 후 직접 조절한 값은 보존합니다.
function _scheduleInitialCcSync() {
  const manualAtLoad = lastManualOffsetAdjustAtMs;
  const key = activeSubtitleKey;
  _initialCcSyncTimer = setTimeout(async () => {
    _initialCcSyncTimer = null;
    if (_stopIfOrphaned() || key !== activeSubtitleKey || subtitleOffset !== 0
        || lastManualOffsetAdjustAtMs !== manualAtLoad || _postAdSyncTimers.length) return;
    await triggerRealtimeCcSync({ trigger: "auto_load" }).catch(() => {});
  }, 12000);
}

// 광고가 끝난 뒤 한국어 CC 로 싱크를 한 번 더 확인합니다(3.5초·9초 뒤). 맞췄으면 두 번째는 건너뜁니다.
function _schedulePostAdCcSync() {
  _cancelPostAdSyncTimers();
  if (!globalThis.JimakuCcSync) return;
  let settled = false;
  for (const delay of POST_AD_SYNC_DELAYS_MS) {
    const timer = setTimeout(async () => {
      _postAdSyncTimers = _postAdSyncTimers.filter((t) => t !== timer);
      if (settled || _stopIfOrphaned()) return;
      try {
        const outcome = await triggerRealtimeCcSync({ trigger: "auto_ad_exit" });
        if (outcome?.ok) settled = true;
      } catch (_error) {
        // 자동 보정 실패는 조용히 넘어갑니다.
      }
    }, delay);
    _postAdSyncTimers.push(timer);
  }
}

// ─── 토스트 알림 ───

function showToast(message) {
  const parent = getOverlayParent();
  if (!parent) return;

  if (toastFadeTimer) {
    clearTimeout(toastFadeTimer);
    toastFadeTimer = null;
  }
  if (toastRemoveTimer) {
    clearTimeout(toastRemoveTimer);
    toastRemoveTimer = null;
  }
  if (toastEl) {
    toastEl.remove();
    toastEl = null;
  }

  const currentToast = document.createElement("div");
  currentToast.id = "jimaku-toast";
  currentToast.textContent = message;
  currentToast.style.cssText = `
    all: initial;
    position: fixed;
    top: 20px;
    right: 20px;
    z-index: 2147483647;
    padding: 12px 24px;
    background: rgba(15, 52, 96, 0.95);
    color: #64ffda;
    border: 1px solid #1a5276;
    border-radius: 8px;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    font-size: 14px;
    font-weight: 500;
    box-shadow: 0 4px 20px rgba(0, 0, 0, 0.4);
    pointer-events: none;
    opacity: 0;
    transform: translateY(-10px);
    transition: opacity 0.3s ease, transform 0.3s ease;
  `;

  toastEl = currentToast;
  parent.appendChild(currentToast);

  // 페이드 인
  requestAnimationFrame(() => {
    if (toastEl === currentToast) {
      currentToast.style.opacity = "1";
      currentToast.style.transform = "translateY(0)";
    }
  });

  // 3초 후 페이드 아웃 + 제거
  toastFadeTimer = setTimeout(() => {
    toastFadeTimer = null;
    if (toastEl === currentToast) {
      currentToast.style.opacity = "0";
      currentToast.style.transform = "translateY(-10px)";
      toastRemoveTimer = setTimeout(() => {
        toastRemoveTimer = null;
        if (toastEl === currentToast) {
          currentToast.remove();
          toastEl = null;
        }
      }, 300);
    }
  }, 3000);
}

// ─── URL 기반 자막 자동 로드 ───

function _normalizePageVideoTitle(value) {
  return String(value || "")
    .replace(/\s+/g, " ")
    .replace(/\s+[|｜-]\s+(Netflix|TVING|티빙|Prime Video|Disney\+?)$/i, "")
    // 남은 시간 표기는 앞의 구분자(" - ")까지 함께 지웁니다. "남았습니다" 와 접두형 "残り 42分" 도 지웁니다.
    .replace(/\s*(?:[-|｜:·]\s*)?(?:(?:\d+\s*(?:시간|분|초|時間|分|秒|hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)\s*)+)(?:남음|남았습니다|남았어요|残り|remaining|left)\s*$/i, "")
    .replace(/\s*(?:[-|｜:·]\s*)?(?:残り|remaining)\s*(?:(?:\d+\s*(?:시간|분|초|時間|分|秒|hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)\s*)+)$/i, "")
    .replace(/^(.*?\S)\s*(\d+\s*(?:화|회))\s*["“]?\s*(\d{4}-\d{2}-\d{2})["”]?$/, "$1 $2 - $3")
    .replace(/^(.*?\S)\s+((?:S\d+\s*)?(?:EP\.?|Episode|E)\s*\d+)\s*["“]?\s*(\d{4}-\d{2}-\d{2})["”]?$/i, "$1 $2 - $3")
    .replace(/^(.*?\S)((?:S\d+)?(?:EP\.?|Episode|E)\d+)\s*["“]?\s*(\d{4}-\d{2}-\d{2})["”]?$/, "$1 $2 - $3")
    .trim()
    .slice(0, 160);
}

function _pageTitleHasEpisode(value) {
  const title = _normalizePageVideoTitle(value).normalize("NFKC");
  return /(?:エ\s*ピ\s*ソ\s*ー\s*ド|에피소드|\bepisode|\bep\.?|\be|\bs\d+e)\s*\d+|(?:제|第)\s*\d+\s*(?:화|회|話)|(?:^|\s)\d+\s*(?:화|회|話)/i.test(title);
}

function _isMoreDetailedPageTitle(current, candidate) {
  if (_pageTitleHasEpisode(current) || !_pageTitleHasEpisode(candidate)) return false;
  const compact = value => _normalizePageVideoTitle(value).normalize("NFKC").toLowerCase().replace(/\s+/g, "");
  return Boolean(compact(current)) && compact(candidate).startsWith(compact(current));
}

function _isGenericPageVideoTitle(value) {
  const normalized = _normalizePageVideoTitle(value).toLowerCase();
  if (!normalized) return true;
  // 작품명 없는 파트 설명은 이전 화면의 회차 정보일 수 있습니다.
  if (/^(?:파트|パート|part)\s*\d+\s*[:：]/i.test(normalized)) return true;
  if ([
    "netflix",
    "넷플릭스",
    "tving",
    "티빙",
    "prime video",
    "amazon prime video",
    "disney+",
    "youtube",
  ].includes(normalized)) return true;

  return JimakuVideoState.isAdPlaceholderTitle(normalized);
}

function _extractNetflixTrackingTitle() {
  if (!/(^|\.)netflix\.com$/i.test(location.hostname)) return "";

  try {
    const trackingContext = new URL(location.href).searchParams.get("tctx") || "";
    const encodedContext = trackingContext
      .split(/[|,]/)
      .find(part => /^=?eyJ/.test(part));
    if (!encodedContext) return "";

    const base64 = encodedContext.replace(/^=/, "").replace(/-/g, "+").replace(/_/g, "/");
    const paddedBase64 = base64.padEnd(Math.ceil(base64.length / 4) * 4, "=");
    const bytes = Uint8Array.from(atob(paddedBase64), character => character.charCodeAt(0));
    const metadata = JSON.parse(new TextDecoder().decode(bytes));
    const pageIdParts = String(metadata?.pageId || "").split("/");
    const title = _normalizePageVideoTitle(pageIdParts[3] || "");
    return _isGenericPageVideoTitle(title) ? "" : title;
  } catch (_error) {
    return "";
  }
}

function _titleFromElement(element) {
  if (!element) return "";
  const attrValue = element.getAttribute?.("aria-label")
    || element.getAttribute?.("alt")
    || "";
  if (attrValue) return _normalizePageVideoTitle(attrValue);
  // 넷플릭스 영문 UI처럼 자식 요소(<h4>I am Solo</h4><span>E189</span><span>2025-02-19</span>)로
  // 나뉜 제목은 textContent가 공백 없이 붙으므로, 2글자 이상 조각이 섞인 자식 텍스트를 공백으로 잇습니다.
  if (element.children?.length > 1) {
    const childParts = Array.from(element.children)
      .map(child => String(child?.textContent || "").replace(/\s+/g, " ").trim())
      .filter(Boolean);
    if (childParts.length > 1 && childParts.some(part => part.length > 1)) {
      return _normalizePageVideoTitle(childParts.join(" "));
    }
  }
  return _normalizePageVideoTitle(element.textContent || "");
}

function _isPlaybackChromeLabel(value) {
  const v = String(value || "").replace(/\s+/g, " ").trim();
  if (!v) return true;
  if (/^(?:next\s+episode(?:\s+in\s+\d+\s*(?:seconds?|secs?)?)?|episodes?|play(?:\s+next)?|pause|skip(?:\s+(?:intro|recap))?|back(?:\s+to\s+browse)?|mute|unmute|full\s*screen|settings)$/i.test(v)) {
    return true;
  }
  return /^(?:다음\s*(?:화|회|에피소드)(?:\s*\d+\s*초)?|에피소드(?:\s*및\s*정보)?|재생|일시\s*정지|이어\s*보기|다음\s*콘텐츠(?:\s*재생)?|뒤로\s*가기|음소거(?:\s*해제)?|전체\s*화면|설정)$/.test(v);
}

function _isMetadataBadge(value) {
  const v = String(value || "").trim();
  if (!v) return true;
  if (_isPlaybackChromeLabel(v)) return true;
  if (/^\d{4}$/.test(v)) return true;
  if (/^(?:\d+\+?|ALL|모든\s*연령|전체\s*관람가|PG-?\d*|R|NC-?17|G|TV-?\w+)$/i.test(v)) return true;
  if (/^(?:\d+\s*(?:時間|分|h(?:our)?s?|m(?:in)?s?|초|sec))+\b/i.test(v)) return true;
  if (/^(?:HD|4K|UHD|HDR|Dolby\s*(?:Vision|Atmos)?|5\.1|CC)$/i.test(v)) return true;
  if (v.length > 80 && (v.includes(" ") || v.includes("..."))) return true;
  return false;
}

function _extractNetflixPauseAnchorTitle() {
  if (!/(^|\.)netflix\.com$/i.test(location.hostname)) return "";
  try {
    const anchorPattern = /(?:ご覧になっている作品|시청\s*중인\s*(?:콘텐츠|작품)|You(?:'|’)?re watching|Now watching)/i;
    const elements = document.querySelectorAll([
      ".watch-video [class*='evidence' i]",
      ".watch-video [class*='overlay' i]",
      ".watch-video--player-view",
      ".watch-video [data-uia*='evidence']",
      "[data-uia*='evidence']",
    ].join(", "));
    for (const el of elements) {
      const directText = Array.from(el.childNodes)
        .filter(n => n.nodeType === 3)
        .map(n => n.textContent.trim())
        .join(" ")
        .trim();
      const checkText = directText || (el.children.length <= 2 ? el.textContent.trim() : "");
      if (checkText && anchorPattern.test(checkText)) {
        let sibling = el.nextElementSibling;
        while (sibling) {
          const candidate = _normalizePageVideoTitle(sibling.textContent);
          if (!_isGenericPageVideoTitle(candidate) && !_isMetadataBadge(candidate)) {
            return candidate;
          }
          sibling = sibling.nextElementSibling;
        }
        const parent = el.parentElement;
        if (parent) {
          const subSelectors = "h1, h2, h3, h4, strong, [class*='title' i], [class*='Title' i], [data-uia*='title']";
          for (const item of parent.querySelectorAll(subSelectors)) {
            if (item === el || item.contains(el)) continue;
            const candidate = _normalizePageVideoTitle(item.textContent);
            if (!_isGenericPageVideoTitle(candidate) && !_isMetadataBadge(candidate)) {
              return candidate;
            }
          }
          let parentSibling = parent.nextElementSibling;
          while (parentSibling) {
            const candidate = _normalizePageVideoTitle(parentSibling.textContent);
            if (!_isGenericPageVideoTitle(candidate) && !_isMetadataBadge(candidate)) {
              return candidate;
            }
            parentSibling = parentSibling.nextElementSibling;
          }
        }
      }
    }
  } catch (_error) {}
  return "";
}

function _extractPageVideoMetadata() {
  // 콘텐츠 스크립트가 만든 mousemove는 isTrusted가 아니라서 넷플릭스 컨트롤을 열지 못한다.
  // 제목이 비거나 서비스 이름이면 background의 회차 계승이 이어서 채운다.

  const netflixTrackingTitle = _extractNetflixTrackingTitle();
  let best = netflixTrackingTitle ? { title: netflixTrackingTitle, source: "netflix_tracking_context" } : null;
  if (best && _pageTitleHasEpisode(best.title)) return best;

  const netflixPauseTitle = _extractNetflixPauseAnchorTitle();
  if (netflixPauseTitle && (!best || _isMoreDetailedPageTitle(best.title, netflixPauseTitle))) {
    best = { title: netflixPauseTitle, source: "netflix_pause_anchor" };
  }
  if (best && _pageTitleHasEpisode(best.title)) return best;

  try {
    const selectors = [
      '[data-uia="video-title"]',
      '[data-uia="player-title"]',
      '.player-status-main-title',
      '.ellipsize-text',
      '[class*="playback-title" i]',
      '[class*="playerTitle" i]',
      '[class*="videoTitle" i]',
      '[class*="evidence-overlay" i] h1',
      '[class*="evidence-overlay" i] h2',
      '[class*="evidence-overlay" i] h3',
      '[class*="evidence-overlay" i] [class*="title" i]',
      '[data-uia*="title-info"]',
      '[data-uia*="evidence"]',
      '[data-uia*="title"]',
      '[class*="postplay-metadata" i]',
      '.watch-video--player-view [data-uia*="title"]',
      '.watch-video--player-view [class*="title" i]',
      '.watch-video--player-view img[alt]',
      '[class*="TitleCard" i]',
      '[class*="title-card" i]',
      '[data-automation-id="title"]',
      '.atvwebplayersdk-title-text',
      '.webPlayerUIContainer h1',
      '.webPlayerUIContainer h2',
      '.title-info h1',
      '.video-title',
      'h1[class*="Title"]',
      'h2[class*="Title"]',
    ];
    for (const selector of selectors) {
      for (const element of document.querySelectorAll(selector)) {
        const title = _titleFromElement(element);
        if (!_isGenericPageVideoTitle(title) && !_isMetadataBadge(title)) {
          if (!best || _isMoreDetailedPageTitle(best.title, title)) {
            best = { title, source: `dom:${selector}` };
          }
          if (_pageTitleHasEpisode(best.title)) return best;
        }
      }
    }
    for (const script of document.querySelectorAll('script[type="application/ld+json"]')) {
      try {
        const data = JSON.parse(script.textContent);
        const name = data?.name || data?.headline;
        const normalized = _normalizePageVideoTitle(name);
        if (!_isGenericPageVideoTitle(normalized) && !_isMetadataBadge(normalized) &&
            (!best || _isMoreDetailedPageTitle(best.title, normalized))) {
          best = { title: normalized, source: "ld_json" };
          if (_pageTitleHasEpisode(best.title)) return best;
        }
      } catch (_e) {}
    }

    const metadataSelectors = [
      ['meta[property="og:title"]', "content"],
      ['meta[name="twitter:title"]', "content"],
      ['meta[name="title"]', "content"],
    ];
    for (const [selector, attribute] of metadataSelectors) {
      const title = _normalizePageVideoTitle(
        document.querySelector(selector)?.getAttribute(attribute),
      );
      if (!_isGenericPageVideoTitle(title) && !_isMetadataBadge(title)) {
        if (!best || _isMoreDetailedPageTitle(best.title, title)) {
          best = { title, source: `metadata:${selector}` };
        }
        if (_pageTitleHasEpisode(best.title)) return best;
      }
    }
  } catch (_error) {}

  const documentTitle = _normalizePageVideoTitle(document.title);
  if (!_isGenericPageVideoTitle(documentTitle) && !_isMetadataBadge(documentTitle) &&
      (!best || _isMoreDetailedPageTitle(best.title, documentTitle))) {
    best = { title: documentTitle, source: "document_title" };
  }
  if (best) return best;
  return {
    title: "",
    source: "document_title",
  };
}

function _extractPageVideoTitle() {
  return _extractPageVideoMetadata().title;
}

function _hasCandidatePlaybackTarget() {
  if (typeof document.querySelector === "function" && document.querySelector("video")) {
    return true;
  }
  if (Boolean(_currentLiveVideo().videoId)) {
    return true;
  }
  return /(^|\.)(netflix\.com|tving\.com|youtube\.com|youtu\.be|coupangplay\.com|wavve\.com|watcha\.com|disneyplus\.com|primevideo\.com|amazon\.co\.jp|amazon\.com|laftel\.net|chzzk\.naver\.com|soop\.co\.kr|afreecatv\.com|twitch\.tv)$/i.test(
    location.hostname || "",
  );
}

function checkAutoSubtitle(force = false) {
  const isTopFrame = window.top === window;
  // 일반 페이지 로드/URL 변경 확인은 최상위 프레임에서만 실행합니다.
  // force=true인 영상 재생 신호는 iframe에서도 허용하고 background가 탭 URL을 사용합니다.
  if (!isTopFrame && !force) return;
  if (autoSubtitleCheckInFlight) return;
  const currentUrl = isTopFrame ? location.href : "";
  if (isTopFrame && !/^https?:\/\//i.test(currentUrl)) return;
  if (!force && !_hasCandidatePlaybackTarget()) return;

  // 이미 체크한 URL이면 무시
  if (!force && currentUrl === lastCheckedUrl) return;
  lastCheckedUrl = currentUrl;

  // 이미 자막이 로드되어 있으면 무시
  if (!force && subtitles.length > 0) return;

  const titleHint = _extractPageVideoTitle();

  autoSubtitleCheckInFlight = true;
  chrome.runtime.sendMessage({
    target: "background",
    type: "CHECK_AUTO_SUBTITLE",
    url: currentUrl,
    title: titleHint,
  }).catch(() => {
    // Extension context 무효화 시 무시
  }).finally(() => {
    autoSubtitleCheckInFlight = false;
  });
}

// 페이지 로드 시점뿐 아니라 실제 영상이 처음 재생되는 순간에도 한 번 더 확인합니다.
// 로드 직후 개선본이 교체되었거나 비디오 요소가 늦게 생성되는 OTT 페이지를 처리합니다.
function _onFirstVideoPlaying(event) {
  const target = event.target;
  if (!(target instanceof HTMLVideoElement)) return;
  if (autoCheckedVideoElements.has(target)) return;
  autoCheckedVideoElements.add(target);
  setTimeout(() => checkAutoSubtitle(true), 0);
  if (_isTvingPage()) _scheduleAutoLiveTranslation();
}
document.addEventListener("playing", _onFirstVideoPlaying, true);

function handleSpaNavigation(trigger) {
  const currentUrl = location.href;
  if (currentUrl === lastObservedUrl) return;

  lastObservedUrl = currentUrl;
  lastCheckedUrl = "";
  _resetVideoEndState();

  if (subtitles.length > 0) {
    hideOverlay();
  }

  console.log(`[Jimaku] SPA 내비게이션 감지 [${trigger}]: ${currentUrl}`);
  setTimeout(checkAutoSubtitle, 1000);
  // 넷플릭스는 다음 회차 매니페스트를 미리 받아 두므로 URL이 바뀐 뒤 다시 확인합니다.
  _scheduleAutoLiveTranslation();
}

let _onWindowLoadCheckAuto = null;
// 페이지 로드 시 자동 체크
if (document.readyState === "complete") {
  // 약간 지연 (페이지 리소스 로드 대기)
  setTimeout(checkAutoSubtitle, 1500);
} else {
  _onWindowLoadCheckAuto = () => {
    setTimeout(checkAutoSubtitle, 1500);
  };
  window.addEventListener("load", _onWindowLoadCheckAuto);
}

// SPA 내비게이션 감지: 최상위 프레임에서만 popstate + URL 폴링을 실행합니다.
// 콘텐츠 스크립트는 격리된 실행 환경이라 history.pushState 를 감싸도 페이지의 호출을
// 가로채지 못합니다. 그래서 패치하지 않고 짧은 주기의 URL 비교에 맡깁니다.
let _spaNavigationPollTimer = null;
let _onYtNavigateFinish = null;
let _onPopState = null;
if (window.top === window) {
  _onYtNavigateFinish = () => handleSpaNavigation("yt-navigate-finish");
  _onPopState = () => handleSpaNavigation("popstate");
  window.addEventListener("yt-navigate-finish", _onYtNavigateFinish);
  window.addEventListener("popstate", _onPopState);
  _spaNavigationPollTimer = setInterval(() => {
    if (_stopIfOrphaned()) return;
    handleSpaNavigation("url-poll");
  }, 500);
}

// ─── 넷플릭스·프라임 기존 자막 실시간 번역 ───

function _isNetflixTopFrame() {
  return window.top === window && /(^|\.)netflix\.com$/i.test(location.hostname);
}

function _currentNetflixMovieId() {
  if (!_isNetflixTopFrame()) return "";
  return location.pathname.match(/^\/watch\/(\d{1,20})/)?.[1] || "";
}

function _currentPlaybackSeconds() {
  const video = pickPlaybackVideo();
  return video && Number.isFinite(video.currentTime) ? video.currentTime : null;
}

function _requestNetflixTracks() {
  window.postMessage({ source: "jimaku-content", type: "REQUEST_NETFLIX_TRACKS" }, location.origin);
}

const TRACK_WAIT_ATTEMPTS = 20; // 100ms 간격, 최대 2초
const TRACK_WAIT_STEP_MS = 100;

// 트랙을 못 얻었을 때의 원인. 기존 필드는 그대로 두고 응답에 더해 보냅니다.
function _trackFailureReason(entry, currentId, status, tracksMap) {
  if (entry) return "";
  if (!currentId) return "no_video_id";
  if (!status.seen && tracksMap.size === 0) return "hook_not_responding";
  if (status.knownIds.length > 0 || tracksMap.size > 0) return "movie_not_in_manifests";
  return "no_manifest_seen";
}

async function _getNetflixSubtitleTracks() {
  const movieId = _currentNetflixMovieId();
  let waitedMs = 0;
  if (movieId && !_netflixTracksByMovie.has(movieId)) {
    _requestNetflixTracks();
    for (let attempt = 0; attempt < TRACK_WAIT_ATTEMPTS && !_netflixTracksByMovie.has(movieId); attempt += 1) {
      await new Promise((resolve) => setTimeout(resolve, TRACK_WAIT_STEP_MS));
      waitedMs += TRACK_WAIT_STEP_MS;
    }
  }
  const entry = _netflixTracksByMovie.get(movieId) || null;
  const status = _trackHookStatus.netflix;
  return {
    movieId,
    entry,
    positionSeconds: _currentPlaybackSeconds(),
    title: _extractPageVideoTitle(),
    failureReason: _trackFailureReason(entry, movieId, status, _netflixTracksByMovie),
    hookInstalled: status.seen || _netflixTracksByMovie.size > 0,
    knownMovieIds: Array.from(new Set([...status.knownIds, ..._netflixTracksByMovie.keys()])),
    waitedMs,
  };
}

function _isPrimePage() {
  return /(^|\.)primevideo\.com$/i.test(location.hostname);
}

function _currentPrimeVideoId() {
  if (!_isPrimePage()) return "";
  return location.pathname.match(/(?:^|\/)detail\/([A-Za-z0-9_-]{1,64})/)?.[1] || "";
}

function _requestPrimeTracks() {
  window.postMessage({ source: "jimaku-content", type: "REQUEST_PRIME_TRACKS" }, location.origin);
}

async function _getPrimeSubtitleTracks() {
  const videoId = _currentPrimeVideoId();
  let waitedMs = 0;
  if (videoId && !_primeTracksByVideo.has(videoId)) {
    _requestPrimeTracks();
    for (let attempt = 0; attempt < TRACK_WAIT_ATTEMPTS && !_primeTracksByVideo.has(videoId); attempt += 1) {
      await new Promise((resolve) => setTimeout(resolve, TRACK_WAIT_STEP_MS));
      waitedMs += TRACK_WAIT_STEP_MS;
    }
  }
  const entry = _primeTracksByVideo.get(videoId) || null;
  const status = _trackHookStatus.prime;
  return {
    videoId,
    entry,
    positionSeconds: _currentPlaybackSeconds(),
    title: _extractPageVideoTitle(),
    failureReason: _trackFailureReason(entry, videoId, status, _primeTracksByVideo),
    hookInstalled: status.seen || _primeTracksByVideo.size > 0,
    knownVideoIds: Array.from(new Set([...status.knownIds, ..._primeTracksByVideo.keys()])),
    waitedMs,
  };
}

function _fetchPrimeSubtitleDocument(url, language) {
  return new Promise((resolve) => {
    if (typeof url !== "string" || !url.startsWith("https://")) {
      resolve({ ok: false, error: "프라임 자막 주소를 확인하지 못했습니다." });
      return;
    }
    const requestId = _primeSubtitleDownloadSeq += 1;
    const timer = setTimeout(() => {
      _primeSubtitleDownloads.delete(requestId);
      resolve({ ok: false, error: "프라임 자막 응답이 지연되고 있습니다." });
    }, PRIME_SUBTITLE_DOWNLOAD_TIMEOUT_MS);
    _primeSubtitleDownloads.set(requestId, (result) => {
      clearTimeout(timer);
      resolve(result);
    });
    window.postMessage(
      {
        source: "jimaku-content",
        type: "FETCH_PRIME_SUBTITLE",
        requestId,
        url,
        language: String(language || ""),
        videoId: _currentPrimeVideoId(),
      },
      location.origin,
    );
  });
}

// ─── 티빙 자막 (HTML5 video.textTracks) ───
// 티빙은 에피소드 자막을 <video>의 textTracks에 VTTCue로 넣습니다. 재생 구간마다 나눠 채울 수 있어
// background가 재생 중 큐 개수를 보고 늘어나면 다시 보냅니다(이미 번역한 줄은 서버가 이어 씁니다).

function _isTvingPage() {
  return /(^|\.)tving\.com$/i.test(location.hostname);
}

function _currentTvingVideoId() {
  if (!_isTvingPage()) return "";
  return location.pathname.match(/^\/player\/([A-Za-z0-9_-]{1,40})/)?.[1] || "";
}

function _currentLiveVideo() {
  const netflixId = _currentNetflixMovieId();
  if (netflixId) return { service: "netflix", videoId: netflixId };
  const tvingId = _currentTvingVideoId();
  if (tvingId) return { service: "tving", videoId: tvingId };
  const primeId = _currentPrimeVideoId();
  if (primeId) return { service: "prime", videoId: primeId };
  return { service: "", videoId: "" };
}

function _pickTvingTextTrack(video) {
  // HLS는 자막이 아닌 metadata 트랙도 textTracks에 넣으므로 자막·캡션 종류만 봅니다.
  const tracks = Array.from(video?.textTracks || []).filter(
    (track) => track.kind === "subtitles" || track.kind === "captions",
  );
  return tracks.find((track) => /^(ko|kor)\b|한국/i.test(`${track.language || ""} ${track.label || ""}`))
    || tracks[0]
    || null;
}

function _tvingCueCount() {
  return _pickTvingTextTrack(pickPlaybackVideo())?.cues?.length || 0;
}

function _formatVttTimestamp(seconds) {
  const totalMs = Math.max(0, Math.round(Number(seconds || 0) * 1000));
  const hours = Math.floor(totalMs / 3600000);
  const minutes = Math.floor((totalMs % 3600000) / 60000);
  const secs = Math.floor((totalMs % 60000) / 1000);
  const ms = totalMs % 1000;
  return `${String(hours).padStart(2, "0")}:${String(minutes).padStart(2, "0")}:`
    + `${String(secs).padStart(2, "0")}.${String(ms).padStart(3, "0")}`;
}

async function _getTvingSubtitles() {
  const base = {
    ..._currentLiveVideo(),
    title: _extractPageVideoTitle(),
    positionSeconds: _currentPlaybackSeconds(),
    subtitles: null,
  };
  const track = _pickTvingTextTrack(pickPlaybackVideo());
  if (!track) return base;
  // 꺼진(disabled) 트랙은 cues가 null입니다. 화면에 보이지 않는 hidden으로 바꿔 불러오고,
  // 재생 중 늘어나는 큐를 셀 수 있도록 그대로 둡니다. 사용자가 켠(showing) 트랙은 건드리지 않습니다.
  if (track.mode === "disabled") track.mode = "hidden";
  for (let attempt = 0; attempt < 15 && !track.cues?.length; attempt += 1) {
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
  const cues = Array.from(track.cues || []).filter((cue) => typeof cue.text === "string" && cue.text.trim());
  const blocks = cues.map((cue, index) => {
    // 대사 안의 빈 줄이나 화살표가 WebVTT 블록을 깨지 않게 정리합니다.
    const text = cue.text.replace(/\r/g, "").replace(/\n{2,}/g, "\n").replace(/-->/g, "→").trim();
    return `${index + 1}\n${_formatVttTimestamp(cue.startTime)} --> ${_formatVttTimestamp(cue.endTime)}\n${text}`;
  });
  return {
    ...base,
    subtitles: {
      trackLabel: track.label || track.language || "한국어",
      language: track.language || "ko",
      cueCount: cues.length,
      vttContent: cues.length ? `WEBVTT\n\n${blocks.join("\n\n")}\n` : "",
    },
  };
}

function _scheduleAutoLiveTranslation() {
  if (window.top !== window) return;
  const target = _currentLiveVideo();
  if (!target.videoId) return;
  clearTimeout(_autoLiveTranslationTimer);
  _autoLiveTranslationTimer = setTimeout(() => {
    const current = _currentLiveVideo();
    if (current.videoId !== target.videoId) return;
    if (current.service === "netflix" && !_netflixTracksByMovie.has(current.videoId)) return;
    if (current.service === "prime" && !_primeTracksByVideo.has(current.videoId)) return;
    chrome.runtime.sendMessage({
      target: "background",
      type: "AUTO_LIVE_TRANSLATION",
      service: current.service,
      videoId: current.videoId,
    }).catch(() => {});
  }, AUTO_LIVE_TRANSLATION_DELAY_MS);
}

function _onNetflixTracksMessage(event) {
  if (event.source !== window || event.origin !== location.origin) return;
  const data = event.data;
  if (data?.source !== "jimaku-netflix-subtitles") return;
  if (data.type === "HOOK_STATUS") {
    _trackHookStatus.netflix.seen = true;
    _trackHookStatus.netflix.knownIds = Array.isArray(data.knownMovieIds)
      ? data.knownMovieIds.map(String).filter((id) => /^\d{1,20}$/.test(id))
      : [];
    return;
  }
  if (data.type !== "TRACKS") return;
  const payload = data.payload;
  const movieId = String(payload?.movieId || "");
  if (!/^\d{1,20}$/.test(movieId) || !Array.isArray(payload.tracks)) return;
  _netflixTracksByMovie.set(movieId, payload);
  if (movieId === _currentNetflixMovieId()) {
    _scheduleAutoLiveTranslation();
  }
}

function _onPrimeTracksMessage(event) {
  if (event.source !== window || event.origin !== location.origin) return;
  const data = event.data;
  if (data?.source !== "jimaku-prime-subtitles") return;
  if (data.type === "HOOK_STATUS") {
    _trackHookStatus.prime.seen = true;
    _trackHookStatus.prime.knownIds = Array.isArray(data.knownVideoIds)
      ? data.knownVideoIds.map(String).filter((id) => /^[A-Za-z0-9_-]{1,64}$/.test(id))
      : [];
    return;
  }
  if (data.type === "TRACKS") {
    const payload = data.payload;
    const videoId = String(payload?.videoId || "");
    if (!/^[A-Za-z0-9_-]{1,64}$/.test(videoId) || !Array.isArray(payload.tracks)) return;
    _primeTracksByVideo.set(videoId, payload);
    if (videoId === _currentPrimeVideoId()) {
      _scheduleAutoLiveTranslation();
    }
    return;
  }
  if (data.type === "SUBTITLE_DOCUMENT") {
    const pending = _primeSubtitleDownloads.get(Number(data.requestId));
    if (!pending) return;
    _primeSubtitleDownloads.delete(Number(data.requestId));
    if (data.ok) {
      pending({ ok: true, content: String(data.content || "") });
    } else {
      pending({ ok: false, error: String(data.error || "프라임 자막을 받지 못했습니다.") });
    }
  }
}

async function _applyLiveTranslation(message) {
  const subtitleKey = String(message.subtitleKey || "");
  if (!message.initial && subtitleKey !== activeSubtitleKey) {
    // 사용자가 자막을 끄거나 다른 자막을 불러왔으므로 번역 갱신을 멈춥니다.
    return { status: "replaced" };
  }
  if (!message.initial && subtitles.length > 0 && overlayEl) {
    // 번역이 채워질 때마다 오버레이·싱크 조절값은 그대로 두고 대사만 교체합니다.
    subtitles = parseSRT(message.content);
    currentSubIndex = -1;
    if (activeWatchSession) {
      // 실시간 번역은 대사가 계속 늘어나므로 총 대사 수를 갱신해야
      // 시청 기록의 진행률이 초기값에 고정되거나 조기 완료되지 않습니다.
      activeWatchSession.totalCues = subtitles.length;
      activeWatchSession.lastCueEndSeconds = subtitles.length > 0
        ? Math.ceil(subtitles[subtitles.length - 1].end || 0)
        : 0;
      activeWatchSession.dirty = true;
    }
    onTimeUpdate();
    if (message.final) showToast("字幕 번역 자막이 완성되었습니다");
    return { status: "ok", subtitleCount: subtitles.length };
  }
  const loaded = await loadSubtitle(
    message.content,
    message.settings,
    message.dualContent ?? null,
    null,
    subtitleKey,
    "",
    message.subtitleMeta || {
      title: message.title || "",
      sessionId: message.sessionId || "",
      language: message.language || "",
      source: "live_translation",
      url: location.href,
    },
  );
  if (!loaded) return { status: "superseded" };
  showToast(message.final
    ? `字幕 "${message.title || "번역"}" 자막을 표시합니다`
    : "字幕 번역 자막을 받는 중입니다 · 지금 보는 장면부터 채워집니다");
  return { status: "ok", subtitleCount: subtitles.length };
}

if (_isNetflixTopFrame()) {
  window.addEventListener("message", _onNetflixTracksMessage);
  _requestNetflixTracks();
}

if (_isPrimePage() && window.top === window) {
  window.addEventListener("message", _onPrimeTracksMessage);
  _requestPrimeTracks();
}

// ─── 영상 재생 종료 감지 (마지막 화 자동 finalize) ───

const _MIN_VIDEO_DURATION = 300;  // 5분 미만 영상 무시 (광고/예고편 필터)
const _POLL_INTERVAL = 3000;      // 3초마다 체크
const _REQUIRED_CONSECUTIVE = 3;  // 연속 3회 확인 후 후보 통지 (약 9초)
const _ENABLE_VIDEO_ENDED_AUTO_FINALIZE = true;

let _monitoredVideos = new Set();       // ended 리스너가 붙은 video 요소들
let _nearEndCount = 0;                  // near-end 연속 감지 횟수
let _videoEndNotified = false;          // 중복 알림 방지

// 영상 끝 직후 광고가 나오면 background 가 예약된 마지막 저장을 취소합니다.
// 알림 플래그가 남아 있으면 광고 뒤 실제 종료를 다시 알리지 못해 녹음이 끝나지 않습니다.
function _rearmVideoEndAfterAd() {
  _videoEndNotified = false;
  _nearEndCount = 0;
}
let _videoMissingCount = 0;             // 영상 요소 실종 연속 감지 횟수
let _hasSeenVideoInSession = false;     // 세션 도중 영상을 최소 한 번 이상 보았는지 여부
let _lastKnownIsNearEnd = false;        // 비디오 소멸 전 마지막 재생 위치가 끝부분이었는지 여부
let _hasObservedNearEndInSession = false; // 플레이어가 종료 후 시간을 처음으로 되돌리는 경우 대비

/**
 * 페이지 내 모든 video 요소 중 "메인 영상"을 찾습니다.
 * - duration이 가장 길고
 * - 실제 재생 이력이 있는 (currentTime > 0) 요소 우선
 */
function _findMainVideo() {
  const videos = document.querySelectorAll("video");
  if (videos.length === 0) return null;

  let best = null;
  let bestScore = -1;

  for (const v of videos) {
    // duration이 없거나 Infinity이면 제외 (라이브 스트리밍)
    if (!v.duration || !isFinite(v.duration)) continue;
    // 5분 미만이면 제외 (광고/예고편)
    if (v.duration < _MIN_VIDEO_DURATION) continue;

    // 스코어: duration + 재생 이력 보너스 + 재생 중 보너스
    let score = v.duration;
    if (v.currentTime > 0) score += 10000;   // 재생 이력이 있으면 대폭 우선
    if (!v.paused) score += 5000;             // 현재 재생 중이면 추가 우선

    if (score > bestScore) {
      bestScore = score;
      best = v;
    }
  }

  return best;
}

function _getVideoEndState() {
  const main = _findMainVideo();
  const adState = _observeAdPlaybackState(main);
  if (!main) {
    return {
      hasVideo: false,
      effectiveEnded: false,
      isAdPlaying: Boolean(adState.isAdPlaying),
    };
  }

  const remaining = Math.max(0, main.duration - main.currentTime);
  const ratio = main.duration > 0 ? (main.currentTime / main.duration) : 0;
  const isNearEnd = ratio >= 0.985 || remaining <= 30.0;
  const resetAfterEnd = globalThis.JimakuVideoState.wasResetAfterNearEnd(
    main, _hasObservedNearEndInSession,
  );
  const effectiveEnded = !adState.isAdPlaying && (main.ended || (isNearEnd && main.paused) || resetAfterEnd);
  const visibility = globalThis.JimakuVideoState.describeVideoVisibility(main, {
    getComputedStyle: window.getComputedStyle.bind(window),
    viewportWidth: window.innerWidth,
    viewportHeight: window.innerHeight,
  });

  return {
    hasVideo: true,
    visible: visibility.visible,
    visibilityReason: visibility.reason,
    videoWidth: visibility.width,
    videoHeight: visibility.height,
    effectiveEnded,
    nearEnd: isNearEnd,
    ended: !!main.ended,
    paused: !!main.paused,
    currentTime: main.currentTime,
    duration: main.duration,
    remaining,
    isAdPlaying: Boolean(adState.isAdPlaying),
  };
}

/**
 * video의 ended 이벤트 핸들러 (즉시 트리거)
 */
function _onVideoEnded(e) {
  const video = e.target;
  if (!video || !video.duration || video.duration < _MIN_VIDEO_DURATION) return;
  _nearEndCount = Math.max(_nearEndCount, _REQUIRED_CONSECUTIVE - 1);
  _pollVideoStatus();
}

/**
 * background에 VIDEO_ENDED 메시지 전송 (중복 방지)
 */
function _notifyVideoEnded(video, trigger) {
  if (!_ENABLE_VIDEO_ENDED_AUTO_FINALIZE) {
    return;
  }
  if (_videoEndNotified) return;
  _videoEndNotified = true;

  const durationMin = video ? (video.duration / 60).toFixed(1) : "n/a";
  console.log(`[Jimaku] 영상 재생 종료 감지 [${trigger}] (${durationMin}분)`);

  chrome.runtime.sendMessage({
    target: "background",
    type: "VIDEO_ENDED",
    duration: video ? video.duration : 0,
  }).catch(() => {});
}

/**
 * 3초마다 실행되는 메인 폴링 함수
 * 1) 새 video 요소에 ended 리스너 부착
 * 2) near-end 폴링 체크 (ended 이벤트 미발생 대비)
 * 3) 비디오 요소 실종 감지 (영상이 끝나고 플레이어가 비디오 요소를 소멸시킨 경우)
 */
function _pollVideoStatus() {
  // 종료 통지를 이미 보냈어도 폴링은 계속해야 합니다. 사용자가 되감아
  // 재생을 재개하면 아래 분기에서 VIDEO_RESUMED 를 보내 예약 finalize 를
  // 취소할 수 있습니다. (early return 이 있으면 이 분기가 도달 불가능)

  // 1) 모든 video에 ended 리스너 부착 (새로 추가된 요소 포함)
  const allVideos = document.querySelectorAll("video");
  for (const v of allVideos) {
    if (!_monitoredVideos.has(v)) {
      v.addEventListener("ended", _onVideoEnded);
      _monitoredVideos.add(v);
    }
  }
  // 제거된 video 정리
  for (const v of _monitoredVideos) {
    if (!v.isConnected) {
      v.removeEventListener("ended", _onVideoEnded);
      _monitoredVideos.delete(v);
    }
  }

  // 2) 메인 영상 조회 및 광고 재생 여부 확인
  const main = _findMainVideo();
  const adState = _observeAdPlaybackState(main);
  if (adState.isAdPlaying) {
    _nearEndCount = 0;
    _videoMissingCount = 0;
    return;
  }

  if (!main) {
    _nearEndCount = 0;
    // 영상이 재생된 흔적이 있고, 소멸 직전 마지막 위치가 영상 끝부근이었을 때만 동작 (버퍼링/일시적 중단 오판 방지)
    if (_hasSeenVideoInSession && _lastKnownIsNearEnd && !_videoEndNotified) {
      _videoMissingCount++;
      if (_videoMissingCount >= 5) { // 15초(3초 * 5회) 연속 실종 시
        _notifyVideoEnded(null, "video_element_removed");
      }
    }
    return;
  }

  // 영상이 감지되었으므로 실종 상태 초기화 및 플레이 기록 저장
  _hasSeenVideoInSession = true;
  _videoMissingCount = 0;

  const ratio = main.duration > 0 ? (main.currentTime / main.duration) : 0;
  const remaining = Math.max(0, main.duration - main.currentTime);
  
  // 98.5% 이상 재생되었거나 남은 재생 시간이 30초 이하일 때 끝 부근으로 판정
  const isNearEnd = ratio >= 0.985 || remaining <= 30.0;
  const resetAfterEnd = globalThis.JimakuVideoState.wasResetAfterNearEnd(
    main, _hasObservedNearEndInSession,
  );
  // 리셋은 실제 마지막 10초를 재생 중에 보았거나 ended를 받은 경우만 신뢰합니다.
  if (main.ended || (remaining <= 10 && !main.paused)) {
    _hasObservedNearEndInSession = true;
  }
  _lastKnownIsNearEnd = isNearEnd;

  // 완전히 종료되었거나, 끝 부근에서 일시정지 상태일 때
  const isEffectivelyEnded = main.ended || (isNearEnd && main.paused) || resetAfterEnd;

  if (isEffectivelyEnded) {
    _nearEndCount++;
    if (_nearEndCount >= _REQUIRED_CONSECUTIVE) {
      _notifyVideoEnded(main, resetAfterEnd ? "reset_after_end" : main.ended ? "ended_event" : "near_end+paused");
    }
  } else {
    _nearEndCount = 0;
    // 이전에 이미 종료 통지를 보냈는데 사용자가 수동으로 다시 재생시켰거나 뒤로 탐색한 경우 -> 종료 취소 통지
    if (_videoEndNotified) {
      _videoEndNotified = false;
      console.log("[Jimaku] 영상 재생 재개 또는 재생 시점 변경 감지 -> 종료 예약 취소");
      chrome.runtime.sendMessage({
        target: "background",
        type: "VIDEO_RESUMED",
      }).catch(() => {});
    }
  }
}

// 세션 변경/URL 변경 시 상태 리셋
function _resetVideoEndState() {
  _nearEndCount = 0;
  _videoEndNotified = false;
  _videoMissingCount = 0;
  _hasSeenVideoInSession = false;
  _lastKnownIsNearEnd = false;
  _hasObservedNearEndInSession = false;
  adTimelineTracker.reset();
  _adUiTransitionHint = null;
  lastAdPlaybackState = {
    isAdPlaying: false,
    transition: "NONE",
    reason: "content_playing",
    effectiveContentTimeSeconds: 0,
    skippedAdCount: 0,
    skippedAdDurationSeconds: 0,
    stitchedAdOffsetSeconds: 0,
  };
}

function _onAdMediaEvent(event) {
  if (!(event.target instanceof HTMLVideoElement)) return;
  if (!globalThis.JimakuVideoState.isAdSupportedStreamingUrl(location.href)) return;
  _observeAdPlaybackState(null, true);
}
document.addEventListener("durationchange", _onAdMediaEvent, true);
document.addEventListener("playing", _onAdMediaEvent, true);
document.addEventListener("pause", _onAdMediaEvent, true);

// 광고 표시가 DOM 에 들어오거나 빠지는 순간을 잡아 바로 광고 상태를 다시 봅니다.
// 1초 주기 확인만 쓰면 광고 경계가 최대 1초씩 어긋납니다. 녹음에는 광고 소리가 섞이거나
// 본편 소리가 빠지고, 볼 때는 광고 길이를 잘못 재서 광고 뒤 자막이 밀립니다.
const _AD_UI_PRESENCE_SELECTOR = (globalThis.JimakuVideoState.AD_UI_SELECTORS || []).join(",");

function _isAdUiInDom() {
  if (!_AD_UI_PRESENCE_SELECTOR) return false;
  try {
    return Boolean(document.querySelector(_AD_UI_PRESENCE_SELECTOR));
  } catch (_error) {
    return false;
  }
}

// 바뀐 노드에 광고 표시가 들어 있을 때만 문서를 다시 훑습니다.
function _mutationTouchesAdUi(records) {
  for (const record of records || []) {
    for (const nodes of [record.addedNodes, record.removedNodes]) {
      for (const node of nodes || []) {
        if (!node || node.nodeType !== 1) continue;
        try {
          if (node.matches?.(_AD_UI_PRESENCE_SELECTOR) || node.querySelector?.(_AD_UI_PRESENCE_SELECTOR)) {
            return true;
          }
        } catch (_error) {
          return true;
        }
      }
    }
  }
  return false;
}

function _onAdUiMutation(records) {
  if (_stopIfOrphaned()) return;
  if (!adSkipSyncEnabled || !_AD_UI_PRESENCE_SELECTOR) return;
  if (!globalThis.JimakuVideoState.isAdSupportedStreamingUrl(location.href)) return;
  if (!_mutationTouchesAdUi(records)) return;
  const present = _isAdUiInDom();
  if (present === _adUiPresent) return;
  _adUiPresent = present;
  const video = _pickAdStateVideo(null);
  _adUiTransitionHint = {
    present,
    rawTimeSeconds: Math.max(0, Number(video?.currentTime) || 0),
    durationSeconds: Number(video?.duration) || 0,
    atMs: Date.now(),
  };
  _observeAdPlaybackState(null, true);
  // 표시가 서서히 나타나면 첫 확인에서는 아직 안 보일 수 있어 잠깐 동안 몇 번 더 봅니다.
  for (const timer of _adUiRescanTimers) clearTimeout(timer);
  _adUiRescanTimers = AD_UI_RESCAN_DELAYS_MS.map((delayMs) => setTimeout(() => {
    if (_stopIfOrphaned()) return;
    if (lastAdPlaybackState.isAdPlaying === present) return;
    _observeAdPlaybackState(null, true);
  }, delayMs));
}

function _startAdUiObserver() {
  if (_adUiObserver || typeof MutationObserver !== "function") return;
  if (!_AD_UI_PRESENCE_SELECTOR) return;
  if (!globalThis.JimakuVideoState.isAdSupportedStreamingUrl(location.href)) return;
  const root = document.documentElement;
  if (!root) return;
  _adUiPresent = _isAdUiInDom();
  _adUiObserver = new MutationObserver(_onAdUiMutation);
  _adUiObserver.observe(root, { childList: true, subtree: true });
}

function _stopAdUiObserver() {
  if (_adUiObserver) {
    _adUiObserver.disconnect();
    _adUiObserver = null;
  }
  for (const timer of _adUiRescanTimers) clearTimeout(timer);
  _adUiRescanTimers = [];
}

_startAdUiObserver();
// 새로고침 뒤에도 직전 기록을 이어서 볼 수 있게 저장된 기록을 불러옵니다.
chrome.storage?.local?.get({ [AD_SYNC_TRACE_STORAGE_KEY]: null }, (stored) => {
  const saved = stored?.[AD_SYNC_TRACE_STORAGE_KEY];
  if (saved && saved.host === location.hostname && Array.isArray(saved.entries)) {
    _adSyncTrace = saved.entries.concat(_adSyncTrace).slice(-AD_SYNC_TRACE_LIMIT);
  }
});

// 탭이 가려져 있어도 확인합니다. 다른 탭을 보면서 녹음할 때 광고를 놓치면
// 광고 소리가 녹음에 섞이고 광고 뒤 자막이 그만큼 밀립니다.
function _pollAdState() {
  if (_stopIfOrphaned()) return;
  if (globalThis.JimakuVideoState.isAdSupportedStreamingUrl(location.href)) {
    _observeAdPlaybackState(null, true);
  }
}
const _adStatePollTimer = setInterval(_pollAdState, 1000);

// 3초마다 폴링
const _videoStatusPollTimer = setInterval(() => {
  if (_stopIfOrphaned()) return;
  _pollVideoStatus();
}, _POLL_INTERVAL);
// 즉시 1회 실행
_pollVideoStatus();

function _onVisibilityOrPageHide() {
  if (document.visibilityState === "hidden") {
    _flushWatchProgress(false);
  } else if (subtitles.length > 0 && videoEl) {
    _lastRenderedVideoTime = NaN;
    onTimeUpdate();
  }
}
document.addEventListener("visibilitychange", _onVisibilityOrPageHide);
function _onPageHideFlush() {
  _flushWatchProgress(false);
}
window.addEventListener("pagehide", _onPageHideFlush);

let _contentCleanedUp = false;
function _cleanupContentScript() {
  if (_contentCleanedUp) return;
  _contentCleanedUp = true;
  subtitleLoadGeneration += 1;
  try {
    _flushWatchProgress(true);
  } catch (_error) {
    // 확장 컨텍스트가 무효화됐으면 저장소에 쓸 수 없습니다.
  }
  clearInterval(_spaNavigationPollTimer);
  clearInterval(_videoStatusPollTimer);
  clearInterval(_adStatePollTimer);
  _stopAdUiObserver();
  clearTimeout(_initialCcSyncTimer);
  if (syncInterval) clearInterval(syncInterval);
  if (renderPollTimer) clearInterval(renderPollTimer);
  for (const t of _fullscreenTimers) clearTimeout(t);
  _fullscreenTimers = [];
  _FULLSCREEN_EVENTS.forEach((evt) => {
    document.removeEventListener(evt, onFullscreenChange, { passive: true });
    window.removeEventListener(evt, onFullscreenChange, { passive: true });
  });
  window.removeEventListener("keydown", _onOffsetShortcutKeyDown, true);
  // 이전 버전(document 버블 단계)에서 등록된 리스너가 남아 있을 수 있어 함께 해제합니다.
  document.removeEventListener("keydown", _onOffsetShortcutKeyDown);
  document.removeEventListener("playing", _onFirstVideoPlaying, true);
  if (_onWindowLoadCheckAuto) window.removeEventListener("load", _onWindowLoadCheckAuto);
  document.removeEventListener("durationchange", _onAdMediaEvent, true);
  document.removeEventListener("playing", _onAdMediaEvent, true);
  document.removeEventListener("pause", _onAdMediaEvent, true);
  document.removeEventListener("visibilitychange", _onVisibilityOrPageHide);
  window.removeEventListener("pagehide", _onPageHideFlush);
  if (_onYtNavigateFinish) window.removeEventListener("yt-navigate-finish", _onYtNavigateFinish);
  if (_onPopState) window.removeEventListener("popstate", _onPopState);
  window.removeEventListener("message", _onNetflixTracksMessage);
  window.removeEventListener("message", _onPrimeTracksMessage);
  if (videoEl) {
    videoEl.removeEventListener("timeupdate", onTimeUpdate);
    videoEl.removeEventListener("play", _onVideoSeekOrPlay);
    videoEl.removeEventListener("seeked", _onVideoSeeked);
  }
  stopSync();
  if (prevFadeTimer) clearTimeout(prevFadeTimer);
  if (prevClearTimer) clearTimeout(prevClearTimer);
  if (currClearTimer) clearTimeout(currClearTimer);
  if (toastFadeTimer) clearTimeout(toastFadeTimer);
  if (toastRemoveTimer) clearTimeout(toastRemoveTimer);
  if (osdTimeout) clearTimeout(osdTimeout);
  osdTimeout = null;
  _cancelPostAdSyncTimers();
  _liveCcObservations = [];
  clearTimeout(_autoLiveTranslationTimer);
  for (const video of _monitoredVideos) {
    video.removeEventListener("ended", _onVideoEnded);
  }
  _monitoredVideos.clear();
  try {
    chrome.storage?.onChanged?.removeListener(_onAdSkipStorageChanged);
    chrome.runtime.onMessage.removeListener(_handleJimakuRuntimeMessage);
  } catch (_error) {
    // 확장 업데이트로 이전 컨텍스트가 무효화된 경우입니다.
  }
  // 오버레이·OSD·토스트 DOM 도 지웁니다. 새 스크립트가 자막을 불러오기 전에는 옛 대사가 남기 때문입니다.
  for (const el of [overlayEl, osdEl, toastEl]) {
    try {
      el?.remove();
    } catch (_error) {
      // DOM 이 이미 분리된 경우입니다.
    }
  }
  overlayEl = null;
  speechLayerEl = null;
  prevTextEl = null;
  currTextEl = null;
  osdEl = null;
  _osdPillEl = null;
  _osdBadgeEl = null;
  _osdValueEl = null;
  _osdDetailEl = null;
  toastEl = null;
}
window.__jimakuContentCleanup = _cleanupContentScript;

} // end of __jimakuLoaded guard
