/**
 * Jimaku - Service Worker (장시간 안정성 보강 버전)
 *
 * ── 장시간 녹음 안정성 대책 ──
 * 1. Offscreen Document 헬스체크 (1분마다)
 * 2. Offscreen Document 죽으면 자동 복구
 * 3. Service Worker 재시작 시 녹음 상태 복원
 * 4. keep-alive 메커니즘 강화
 */

importScripts("api-base.js", "gdrive.js", "video-state.js");

// 서버 주소는 공유 해석기가 확인합니다. 저장된 주소가 있으면 그 주소를
// 그대로 쓰고, 없을 때만 jimaku.local 과 localhost 를 순서대로 검사합니다.
// Bonjour 이름은 DHCP 로 IP 가 바뀌어도 계속 그대로 통합니다.
const API_BASE_CANDIDATES = JimakuApiBase.DEFAULT_API_BASES.slice();
const RECORDING_SERVER_UNAVAILABLE_MESSAGE = "지마쿠 서버가 실행되지 않았습니다. 서버를 가동한 뒤 다시 시도해 주세요.";
const RECORDING_SERVER_TIMEOUT_MESSAGE = "지마쿠 서버의 녹음 시작 응답이 지연되고 있습니다. 녹음 세션이 시작되지 않았으니 잠시 후 다시 시도해 주세요.";
let API_BASE = API_BASE_CANDIDATES[0];

function readStoredServerBase() {
  return new Promise(resolve => {
    chrome.storage.local.get("serverUrl", result => {
      resolve(result?.serverUrl || "");
    });
  });
}

const serverBaseResolver = JimakuApiBase.createServerBaseResolver({
  readStoredServerBase,
  fetchImpl: (...args) => fetch(...args),
});

async function resolveServerBase() {
  const base = await serverBaseResolver.resolve();
  API_BASE = base;
  return base;
}

// 호출부가 signal 을 주지 않으면 기본 타임아웃을 둡니다. 서버가 연결만 받고
// 응답하지 않을 때 폴링이 영원히 멈추는 것을 막습니다.
const SERVER_FETCH_DEFAULT_TIMEOUT_MS = 30000;

async function serverFetch(path, init = {}) {
  const base = await resolveServerBase();
  const options = init.signal
    ? init
    : { ...init, signal: AbortSignal.timeout(SERVER_FETCH_DEFAULT_TIMEOUT_MS) };
  return fetch(`${base}${path}`, options);
}

chrome.storage.local.get("serverUrl", (result) => {
  if (JimakuApiBase.normalizeServerBase(result?.serverUrl)) {
    API_BASE = JimakuApiBase.normalizeServerBase(result.serverUrl);
    console.log(`[Jimaku] API_BASE 로드: ${API_BASE}`);
  } else {
    console.log(
      `[Jimaku] 서버 주소 미설정 → 첫 요청 때 정상 서버를 확인합니다 ` +
      `(설정 화면에서 변경 가능)`,
    );
  }
});

chrome.storage.onChanged.addListener((changes, areaName) => {
  if (areaName === "local" && changes.serverUrl) {
    serverBaseResolver.invalidate();
    API_BASE = JimakuApiBase.normalizeServerBase(changes.serverUrl.newValue)
      || API_BASE_CANDIDATES[0];
    console.log(`[Jimaku] API_BASE 변경: ${API_BASE}`);
  }
  if (
    areaName === "local"
    && changes.adSkipSyncEnabled?.newValue === false
    && state.isRecording
    && state.isAdPaused
  ) {
    state.isAdPaused = false;
    chrome.storage.local.set({ jimakuState: state });
    chrome.runtime.sendMessage({
      type: "RESUME_RECORDING_FROM_AD",
      target: "offscreen",
      data: { sessionId: state.currentSessionId },
    }).catch(() => {});
  }
});

// ─── 상태 관리 ───

function _createIdleRecordingState(recordingError = null) {
  return {
    isRecording: false,
    isAdPaused: false,
    skippedAdCount: 0,
    skippedAdDurationSeconds: 0,
    currentSessionId: null,
    currentTabId: null,
    currentUrl: null,
    chunkIndex: 0,
    recordingStartTime: null,
    recordingError,
    _selectiveLanguageEnabled: false,
    _selectiveSourceLanguage: "ja",
    _selectiveOutputLanguage: "ja",
  };
}

let state = _createIdleRecordingState();
let _resolveStateReady = null;
const stateReady = new Promise((resolve) => {
  _resolveStateReady = resolve;
});


let _isFinalizing = false; // finalize 중복 실행 방지 플래그
let _lastClosedSessionId = null;
let _storageFailureSessionId = null; // 저장 실패 처리 중복 실행 방지
let _startingRecording = false; // startRecording 이중 진입 방지
let _preparingRecording = false; // prepareRecordingSession 이중 진입 방지
let _stateRestored = false; // storage 에서 상태 복원이 끝났는지
const _activeTitleRefreshes = new Set();
let _pendingVideoEndFinalize = null;
const _VIDEO_END_FINALIZE_DELAY_MS = 20000;
// SW terminate 에서 살아남는 예약 정보. 타이머가 사라져도 finalize 를 잃지 않습니다.
const JIMAKU_PENDING_VIDEO_END_KEY = "jimakuPendingVideoEndFinalize";
const FIRST_CHUNK_WATCHDOG_ALARM = "firstChunkWatchdog";
const FIRST_CHUNK_TIMEOUT_MINUTES = 0.75;
const RECORDING_CONTROL_TIMEOUT_MS = 30000;
// 완료·중단 응답은 서버가 청크 병합과 WAV 변환을 끝낸 뒤 오므로 6시간 녹음도 기다릴 만큼 길게 둡니다.
const RECORDING_MERGE_TIMEOUT_MS = 10 * 60 * 1000;

/**
 * 결제·가입·계정 화면은 회차 전환이 아닙니다.
 * OTT가 재생 종료 직후 이런 주소를 잠깐 거치는 경우 새 녹음 세션을 만들지 않습니다.
 */
function isNonPlaybackNavigationUrl(rawUrl) {
  try {
    const url = new URL(rawUrl);
    const path = url.pathname.toLowerCase();
    return [
      "/signup",
      "/signin",
      "/login",
      "/offers",
      "/checkout",
      "/account",
      "/subscription",
    ].some(marker => path.includes(marker));
  } catch (_error) {
    return true;
  }
}

async function requireOk(response, actionLabel) {
  if (response.ok) return response;
  let detail = "";
  try {
    const body = await response.json();
    detail = body?.detail?.message || body?.detail || body?.message || "";
  } catch (e) {}
  throw new Error(`${actionLabel} 실패 (HTTP ${response.status})${detail ? `: ${detail}` : ""}`);
}

function recordingServerConnectionError(error) {
  if (error?.name === "TimeoutError" || error?.name === "AbortError") {
    return {
      error: RECORDING_SERVER_TIMEOUT_MESSAGE,
      errorCode: "recording_server_timeout",
    };
  }
  return {
    error: RECORDING_SERVER_UNAVAILABLE_MESSAGE,
    errorCode: "recording_server_unavailable",
  };
}

async function requestOffscreenStop() {
  try {
    return await chrome.runtime.sendMessage({
      type: "STOP_RECORDING",
      target: "offscreen",
    });
  } catch (error) {
    return { ok: false, error: { message: error.message } };
  }
}

async function handleRecordingStorageFailure(message) {
  if (!state.isRecording || message.sessionId !== state.currentSessionId) return;
  // 오프스크린 알림, 헬스체크, 첫 청크 감시가 겹쳐도 한 번만 처리합니다.
  if (_storageFailureSessionId === message.sessionId) return;
  _storageFailureSessionId = message.sessionId;
  try {
    await _handleRecordingStorageFailureOnce(message);
  } finally {
    _storageFailureSessionId = null;
  }
}

async function _handleRecordingStorageFailureOnce(message) {
  const failedSessionId = state.currentSessionId;
  _lastClosedSessionId = failedSessionId;
  cancelPendingVideoEndFinalize("recording_storage_failed");
  const errorMessage = message.message || "오디오 청크를 서버에 저장하지 못했습니다.";
  console.error(`[Jimaku] 녹음 저장 실패: ${failedSessionId}: ${errorMessage}`);

  await chrome.alarms.clear(FIRST_CHUNK_WATCHDOG_ALARM);
  await requestOffscreenStop();

  // 이미 저장된 청크가 있다면 incomplete 녹음으로 보존을 시도합니다.
  try {
    const response = await serverFetch(`/api/recording/abort`, {
      method: "POST",
      signal: AbortSignal.timeout(RECORDING_MERGE_TIMEOUT_MS),
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        session_id: failedSessionId,
        trim_trailing_silent_chunks: message.trimTrailingSilentChunks === true,
      }),
    });
    await requireOk(response, "실패 녹음 보존");
  } catch (error) {
    console.warn("[Jimaku] 실패 녹음 보존 요청도 실패:", error.message);
  }

  state = _createIdleRecordingState({
    code: message.code || "recording_storage_failed",
    message: errorMessage,
    sessionId: failedSessionId,
    at: Date.now(),
  });
  await chrome.storage.local.set({ jimakuState: state });
  await closeOffscreenDocument();
  notifyRecordingFailure(failedSessionId, errorMessage);
}

/**
 * 녹음 상태를 초기화합니다.
 *
 * 녹음 상태가 stuck 되면 handleAutoSubtitle 가 "녹음 중" 이라는 이유로 자막 자동
 * 로드를 영구히 건너뜁니다. 화면에는 아무 설명 없이 자막만 안 나오므로, 사용자는
 * 자막이 없는 것으로 오인합니다. 서버에 실제 녹음이 남아 있는지는
 * confirmWithServer 로 따로 확인하고, 여기서는 상태만 확실히 비웁니다.
 */
async function clearRecordingState({ keepError = null } = {}) {
  state = _createIdleRecordingState(keepError);
  await chrome.storage.local.set({ jimakuState: state });
}

function cancelPendingVideoEndFinalize(reason = "cancelled") {
  // 워커가 재시작되어 메모리 예약이 없어도 storage 의 예약은 지웁니다.
  // 남기면 사용자가 재생을 재개한 뒤에 복구된 예약이 발동합니다.
  if (_pendingVideoEndFinalize) {
    clearTimeout(_pendingVideoEndFinalize.timerId);
    console.log(`[Jimaku] 예약된 video ended finalize 취소: ${reason}`);
    _pendingVideoEndFinalize = null;
  }
  chrome.storage.local.remove(JIMAKU_PENDING_VIDEO_END_KEY).catch(() => {});
}

/**
 * 예약된 video ended finalize 타이머를 설정합니다.
 *
 * MV3 서비스 워커는 idle 상태로 방치되면 종료되므로, setTimeout 만으로는
 * videosEnded 이후 20초 창이 그대로 사라집니다. 예약 정보를 storage 에
 * 남겨 두고 워커 시작 시 복구하기 때문에, 이 함수는 워커가 살아 있을 때
 * 실행됩니다(복구 경로에서는 남은 시간만큼만 기다립니다).
 */
function _scheduleVideoEndFinalize(pending, options = {}) {
  const { sessionId, tabId, expectedUrl, videoDuration, scheduledAtMs } = pending;
  const remainingMs = scheduledAtMs
    ? Math.max(0, scheduledAtMs + _VIDEO_END_FINALIZE_DELAY_MS - Date.now())
    : _VIDEO_END_FINALIZE_DELAY_MS;

  const timerId = setTimeout(async () => {
    const current = _pendingVideoEndFinalize;
    if (!current || current.sessionId !== sessionId || current.tabId !== tabId) {
      return;
    }
    _pendingVideoEndFinalize = null;
    await chrome.storage.local.remove(JIMAKU_PENDING_VIDEO_END_KEY).catch(() => {});

    if (!state.isRecording || state.currentSessionId !== sessionId || state.currentTabId !== tabId) {
      console.log("[Jimaku] video ended finalize 취소: 녹음 상태 변경");
      return;
    }
    if (state.currentUrl !== expectedUrl) {
      console.log("[Jimaku] video ended finalize 취소: URL 변경 감지");
      return;
    }

    await finalizeCurrentSession(sessionId, tabId, "video_end", videoDuration);
  }, remainingMs);

  _pendingVideoEndFinalize = {
    timerId,
    sessionId,
    tabId,
    expectedUrl,
    videoDuration,
  };
  if (options.recovered) {
    console.log(
      `[Jimaku] video ended finalize ${Math.round(remainingMs / 1000)}초 후 재예약 (SW 복구)`
    );
  }
  return { remainingMs };
}

async function getVideoEndStateFromTab(tabId) {
  if (!tabId) return null;

  try {
    const response = await _sendMessageToMainFrame(tabId, {
      type: "GET_VIDEO_END_STATE",
    });
    return response || null;
  } catch (e) {
    console.warn("[Jimaku] video end state 조회 실패:", e.message);
    return null;
  }
}

async function finalizeCurrentSession(
  sessionId,
  tabId,
  reason = "video_end",
  videoDuration = 0,
  trimTrailingSilentChunks = false,
) {
  if (_isFinalizing) {
    return { skipped: true, reason: "already_finalizing" };
  }

  _isFinalizing = true;
  let finalizedTitle = state._title || "";
  const durationLabel = videoDuration > 0 ? `${(videoDuration / 60).toFixed(1)}분` : "n/a";
  console.log(`[Jimaku] 세션 finalize 시작 (${reason}, 세션: ${sessionId}, 영상: ${durationLabel})`);

  try {
    const stopResult = await requestOffscreenStop();
    if (!stopResult?.ok) {
      const message = stopResult?.error?.message || "마지막 오디오 청크 저장을 완료하지 못했습니다.";
      throw new Error(message);
    }

    // 광고 중에 녹음이 시작돼 세션 제목이 광고 문구로 굳었을 수 있습니다.
    // 본편이 재생된 뒤 finalize 시점에는 플레이어가 실제 작품명을 노출하므로
    // 여기서 한 번 더 해석해 세션 제목을 바로잡습니다.
    if (state._titleInferred || _needsRecordingTitleRefresh(finalizedTitle, state.currentUrl)) {
      const repairedTitle = await _repairRecordingTitleBeforeFinalize(sessionId, tabId);
      if (repairedTitle) finalizedTitle = repairedTitle;
    }

    const response = await serverFetch(`/api/recording/finalize`, {
      method: "POST",
      signal: AbortSignal.timeout(RECORDING_MERGE_TIMEOUT_MS),
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        session_id: sessionId,
        finalize_reason: reason,
        trim_trailing_silent_chunks: trimTrailingSilentChunks,
      }),
    });
    await requireOk(response, "녹음 완료 처리");
    await chrome.alarms.clear(FIRST_CHUNK_WATCHDOG_ALARM);

    console.log(`[Jimaku] 세션 finalize 완료 (${reason}): ${sessionId}`);
    await watchPipelineSession(sessionId, finalizedTitle);

    if (state.currentSessionId === sessionId) {
      state = _createIdleRecordingState(null);
      await chrome.storage.local.set({ jimakuState: state });

      await closeOffscreenDocument();

      _sendMessageToMainFrame(tabId, {
        type: "SESSION_CHANGED",
        sessionId: null,
        url: null,
      }).catch(() => {});
    }

    return { finalized: true, sessionId };
  } catch (error) {
    console.error(`[Jimaku] 세션 finalize 실패 (${reason}):`, error);
    // finalize 가 실패하면 서버 세션이 recording/finalizing 으로 남아
    // 재시도 경로가 없어집니다. 청크를 incomplete 로 보존하는 abort 를
    // 시도해 사용자가 오디오를 잃지 않게 합니다.
    try {
      const abortResponse = await serverFetch(`/api/recording/abort`, {
        method: "POST",
        signal: AbortSignal.timeout(RECORDING_MERGE_TIMEOUT_MS),
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          session_id: sessionId,
          trim_trailing_silent_chunks: trimTrailingSilentChunks,
        }),
      });
      if (!abortResponse.ok) {
        console.warn(
          `[Jimaku] finalize 실패 후 abort 응답: HTTP ${abortResponse.status}`,
        );
      }
    } catch (abortError) {
      console.warn("[Jimaku] finalize 실패 후 abort 실패:", abortError.message);
    }
    try {
      await closeOffscreenDocument();
    } catch (_closeError) {}
    if (state.currentSessionId === sessionId) {
      state = _createIdleRecordingState({
        code: "recording_finalize_failed",
        message: error.message,
        sessionId,
        at: Date.now(),
      });
      await chrome.storage.local.set({ jimakuState: state });
    }
    notifyRecordingFailure(sessionId, `녹음 완료 처리에 실패했습니다: ${error.message}`);
    return { error: error.message };
  } finally {
    _lastClosedSessionId = sessionId;
    _isFinalizing = false;
  }
}

/**
 * 오프스크린 녹음기는 살아 있는데 서비스 워커 상태가 비었을 때 녹음 상태를 되살립니다.
 * 청크 업로드 감지와 헬스체크가 같은 복원을 써야 어느 쪽이 먼저 와도 탭 ID·시작 시각이 채워집니다.
 */
async function _restoreRecordingStateFromRecorder(sessionId, chunkIndex, isPausedForAd) {
  const stored = await chrome.storage.local.get("jimakuState").catch(() => ({}));
  const saved = stored?.jimakuState;
  if (saved && saved.currentSessionId === sessionId) {
    // 비워진 메모리 상태의 기본값(false/0/null)이 저장된 탭 ID·URL·광고 건너뜀 통계를
    // 덮지 않도록 saved 를 기준으로 복원하고, 현재 메모리가 같은 세션일 때만 유효 필드를 보강합니다.
    const merged = { ..._createIdleRecordingState(), ...saved };
    if (state.currentSessionId === sessionId) {
      for (const [key, value] of Object.entries(state)) {
        if (value !== null && value !== undefined) merged[key] = value;
      }
    } else {
      for (const key of ["currentTabId", "currentUrl", "recordingStartTime", "_title"]) {
        if (state[key] !== null && state[key] !== undefined && !merged[key]) {
          merged[key] = state[key];
        }
      }
    }
    state = merged;
  }
  state.isRecording = true;
  state.currentSessionId = sessionId;
  if (isPausedForAd !== undefined) {
    state.isAdPaused = Boolean(isPausedForAd);
  }
  if (!state.recordingStartTime) {
    state.recordingStartTime = Date.now() - ((Number(chunkIndex) || 0) * 30000);
  }
  if (!state.currentTabId) {
    await _ensureRecordingTabId().catch(() => {});
  }
  await chrome.storage.local.set({ jimakuState: state });
}

async function _ensureRecordingTabId() {
  if (state.currentTabId) return state.currentTabId;
  try {
    const tabs = await chrome.tabs.query({});
    // currentUrl 이 있을 때는 정확히 그 URL 과 일치하는 탭을 우선 찾고,
    // 쿼리 파라미터 변경(예: Netflix ?tctx=)에 대비해 정규화 URL 일치로 폴백합니다.
    const normalizedCurrentUrl = state.currentUrl ? JimakuGDrive.normalizeUrl(state.currentUrl) : "";
    const matched = state.currentUrl
      ? (
        tabs.find(t => t.url && t.url === state.currentUrl)
        || tabs.find(t => t.url && JimakuGDrive.normalizeUrl(t.url) === normalizedCurrentUrl)
      )
      : tabs.find(t => t.url && (
        /^https:\/\/www\.netflix\.com\/watch\//i.test(t.url)
        || /^https:\/\/www\.tving\.com\/player\//i.test(t.url)
      ));
    if (matched?.id) {
      state.currentTabId = matched.id;
      if (!state.currentUrl) state.currentUrl = matched.url;
      await chrome.storage.local.set({ jimakuState: state });
      return matched.id;
    }
  } catch (_error) {}
  return null;
}

async function handleRecordingSilenceTail(message) {
  if (!state.isRecording || message.sessionId !== state.currentSessionId) {
    return { skipped: true, reason: "not_current_recording" };
  }
  if (_isFinalizing) {
    return { skipped: true, reason: "already_finalizing" };
  }
  if (
    Number(message.consecutiveSilentChunks || 0) < 3 ||
    Number(message.chunkIndex || 0) + 1 < 10
  ) {
    return { skipped: true, reason: "silence_not_sustained" };
  }

  const tabId = await _ensureRecordingTabId();
  const videoEndState = await getVideoEndStateFromTab(tabId);
  const shouldFinalize = globalThis.JimakuVideoState
    .shouldFinalizeSustainedSilence(videoEndState);
  const stalled = !shouldFinalize && globalThis.JimakuVideoState.shouldStopStalledRecording(
    videoEndState, { consecutiveSilentChunks: message.consecutiveSilentChunks },
  );
  await persistSilenceWatchdogDiagnostic(message, videoEndState, shouldFinalize, stalled);
  if (!shouldFinalize) {
    if (stalled) {
      await handleRecordingStorageFailure({
        sessionId: state.currentSessionId,
        code: "recording_stalled_after_silence",
        message: "영상이 멈춘 채 10분 이상 무음이어서 녹음을 중단했습니다. 보존된 오디오를 확인한 뒤 다시 녹음해 주세요.",
        trimTrailingSilentChunks: true,
      });
      return { stopped: true, reason: "stalled_after_silence" };
    }
    // 보이는 영상이 중간에 일시정지됐거나 실제로 조용한 장면인 경우입니다.
    return {
      skipped: true,
      reason: videoEndState ? "visible_video_still_active" : "video_state_unavailable",
    };
  }

  cancelPendingVideoEndFinalize("sustained_silence_tail");
  return finalizeCurrentSession(
    state.currentSessionId,
    tabId,
    "sustained_silence_tail",
    Number(videoEndState.duration || 0),
    true,
  );
}

async function persistSilenceWatchdogDiagnostic(message, videoEndState, shouldFinalize, stalled = false) {
  if (!state.currentSessionId) return;
  try {
    await serverFetch(`/api/recording/${state.currentSessionId}/runtime-state`, {
      method: "PATCH",
      signal: AbortSignal.timeout(RECORDING_CONTROL_TIMEOUT_MS),
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        silence_watchdog: {
          checked_at: new Date().toISOString(),
          chunk_index: Number(message.chunkIndex || 0),
          consecutive_silent_chunks: Number(message.consecutiveSilentChunks || 0),
          chunk_size_bytes: Number(message.chunkSizeBytes || 0),
          decision: shouldFinalize ? "finalize" : stalled ? "stop_incomplete" : "keep_recording",
          video_state: videoEndState || null,
        },
      }),
    });
  } catch (_error) {
    // 진단 저장 실패가 녹음 종료 판단을 막아서는 안 됩니다.
  }
}

// ─── Offscreen Document 관리 ───

async function ensureOffscreenDocument() {
  const existingContexts = await chrome.runtime.getContexts({
    contextTypes: ["OFFSCREEN_DOCUMENT"],
    documentUrls: [chrome.runtime.getURL("offscreen.html")],
  });

  if (existingContexts.length > 0) return;

  await chrome.offscreen.createDocument({
    url: "offscreen.html",
    reasons: ["USER_MEDIA"],
    justification: "탭 오디오 녹음을 위한 MediaRecorder 사용",
  });
}

async function closeOffscreenDocument() {
  try {
    await chrome.offscreen.closeDocument();
  } catch (e) {
    // 이미 닫혀있을 수 있음
  }
}

async function isOffscreenAlive() {
  try {
    const contexts = await chrome.runtime.getContexts({
      contextTypes: ["OFFSCREEN_DOCUMENT"],
      documentUrls: [chrome.runtime.getURL("offscreen.html")],
    });
    return contexts.length > 0;
  } catch (e) {
    return false;
  }
}

async function _recorderConfirmsSession(sessionId) {
  if (!(await isOffscreenAlive())) return false;
  try {
    const response = await new Promise((resolve) => {
      const timer = setTimeout(() => resolve(null), 5000);
      chrome.runtime.sendMessage(
        { type: "HEALTH_CHECK", target: "offscreen" },
        (resp) => {
          clearTimeout(timer);
          resolve(resp);
        },
      );
    });
    return Boolean(response?.isRecording) && response.sessionId === sessionId;
  } catch (_error) {
    return false;
  }
}

async function _ensureMainFrameContentScript(tabId) {
  try {
    await chrome.scripting.executeScript({
      target: { tabId, frameIds: [0] },
      files: ["video-state.js", "cc-sync.js", "content.js"],
    });
  } catch (e) {
    // 이미 주입되어 있거나, 사이트 정책상 실패할 수 있음 — 다음 단계에서 다시 판단
  }
  try {
    await chrome.scripting.insertCSS({
      target: { tabId, frameIds: [0] },
      files: ["content.css"],
    });
  } catch (e) {
    // 무시
  }
}

async function _getContentScriptVersion(tabId) {
  try {
    return await chrome.tabs.sendMessage(
      tabId,
      { type: "GET_CONTENT_SCRIPT_VERSION" },
      { frameId: 0 },
    );
  } catch (_error) {
    return null;
  }
}

async function _ensureCurrentContentScriptVersion(tabId) {
  const expectedVersion = chrome.runtime.getManifest().version;
  let response = await _getContentScriptVersion(tabId);
  if (response?.version === expectedVersion) {
    return { version: expectedVersion, refreshed: false };
  }

  console.log(
    `[Jimaku] 탭 내부 코드 갱신: ${response?.version || "legacy/unknown"} → ${expectedVersion}`,
  );
  await chrome.scripting.executeScript({
    target: { tabId, frameIds: [0] },
    func: () => {
      if (typeof window.__jimakuContentCleanup === "function") {
        try {
          window.__jimakuContentCleanup();
        } catch (_error) {}
      }
      window.__jimakuLoaded = false;
      window.__jimakuContentVersion = null;
    },
  });
  await _ensureMainFrameContentScript(tabId);
  await new Promise(resolve => setTimeout(resolve, 250));

  response = await _getContentScriptVersion(tabId);
  if (response?.version !== expectedVersion) {
    throw new Error(
      "현재 영상 탭에 최신 종료 감지 코드를 적용하지 못했습니다. 영상 탭을 새로고침한 뒤 다시 시도해주세요.",
    );
  }
  return { version: expectedVersion, refreshed: true };
}

async function _sendMessageToMainFrame(tabId, message) {
  try {
    return await chrome.tabs.sendMessage(tabId, message, { frameId: 0 });
  } catch (firstError) {
    await _ensureMainFrameContentScript(tabId);
    await new Promise(resolve => setTimeout(resolve, 250));
    return await chrome.tabs.sendMessage(tabId, message, { frameId: 0 });
  }
}

function _normalizeRecordingTitle(value) {
  return String(value || "").replace(/\s+/g, " ")
    .replace(/\s*(?:[-|｜:·]\s*)?(?:(?:\d+\s*(?:시간|분|초|時間|分|秒|hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)\s*)+)(?:남음|남았습니다|남았어요|残り|remaining|left)\s*$/i, "")
    .replace(/\s*(?:[-|｜:·]\s*)?(?:残り|remaining)\s*(?:(?:\d+\s*(?:시간|분|초|時間|分|秒|hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)\s*)+)$/i, "")
    .replace(/^(.*?\S)\s*(\d+\s*(?:화|회))\s*["“]?\s*(\d{4}-\d{2}-\d{2})["”]?$/, "$1 $2 - $3")
    .replace(/^(.*?\S)\s+((?:S\d+\s*)?(?:EP\.?|Episode|E)\s*\d+)\s*["“]?\s*(\d{4}-\d{2}-\d{2})["”]?$/i, "$1 $2 - $3")
    .replace(/^(.*?\S)((?:S\d+)?(?:EP\.?|Episode|E)\d+)\s*["“]?\s*(\d{4}-\d{2}-\d{2})["”]?$/, "$1 $2 - $3")
    .trim().slice(0, 160);
}

function _isGenericRecordingTitle(value) {
  const normalized = _normalizeRecordingTitle(value).toLowerCase();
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

function _recordingTitleEpisodeMatch(value) {
  const title = _normalizeRecordingTitle(value).normalize("NFKC");
  return title.match(/(?:エ\s*ピ\s*ソ\s*ー\s*ド|에피소드|\bepisode|\bep\.?|\be|\bs\d+e)\s*\d+|(?:제|第)\s*\d+\s*(?:화|회|話)|(?:^|\s)\d+\s*(?:화|회|話)/i);
}

function _recordingTitleHasEpisode(value) {
  return Boolean(_recordingTitleEpisodeMatch(value));
}

function _sameRecordingTitleSeries(left, right) {
  const series = value => {
    const title = _normalizeRecordingTitle(value).normalize("NFKC");
    const match = _recordingTitleEpisodeMatch(title);
    return match ? title.slice(0, match.index).toLowerCase().replace(/\s+/g, "") : "";
  };
  const leftSeries = series(left);
  return Boolean(leftSeries) && leftSeries === series(right);
}

function _needsRecordingTitleRefresh(title, url) {
  return _isGenericRecordingTitle(title) || !_recordingTitleHasEpisode(title);
}

function _isRecordingTitleImprovement(current, candidate) {
  const previous = _normalizeRecordingTitle(current);
  const next = _normalizeRecordingTitle(candidate);
  if (_isGenericRecordingTitle(next) || previous === next) return false;
  if (_isGenericRecordingTitle(previous)) return true;
  if (_recordingTitleHasEpisode(previous) || !_recordingTitleHasEpisode(next)) return false;
  const compact = value => value.normalize("NFKC").toLowerCase().replace(/\s+/g, "");
  return compact(next).startsWith(compact(previous));
}

function _inferNextEpisodeTitle(title) {
  if (!title) return "";
  const trimmed = _normalizeRecordingTitle(title);
  if (_isGenericRecordingTitle(trimmed)) return "";

  // Pattern 1: Japanese Netflix format: e.g. 'Punchエ ピ ソ ー ド 3 : エピソード3' or 'Punch エピソード 3'
  const jpMatch = trimmed.match(
    /^(.*?)(?:[\s\u3000]*[エｴ][\s\u3000]*[ピﾋﾟ][\s\u3000]*[ソｿ][\s\u3000]*[ーｰ-][\s\u3000]*[ドﾄﾞ][\s\u3000]*(\d+)(?:\s*:\s*[^\s]+)?)$/i,
  );
  if (jpMatch) {
    const series = jpMatch[1].trim();
    const nextEp = parseInt(jpMatch[2], 10) + 1;
    return series ? `${series} 에피소드 ${nextEp}` : `에피소드 ${nextEp}`;
  }

  // Pattern 2: Korean format: e.g. '제목 3화', '제목 제3회'
  const koMatch = trimmed.match(
    /^(.*?)(?:[\s\u3000]*(?:제\s*)?(\d+)\s*(?:화|회)(?:\s*[-:].*)?)$/i,
  );
  if (koMatch) {
    const series = koMatch[1].trim();
    const nextEp = parseInt(koMatch[2], 10) + 1;
    return series ? `${series} ${nextEp}화` : `${nextEp}화`;
  }

  // Pattern 3: 'Punch EP.3', 'Punch E03', 'Punch Episode 3'.
  // EP/E 앞에 공백이나 제목 시작이 있어야 한다. 없으면 Game, Office, Keep처럼
  // 단어 끝의 e/ep를 회차 기호로 보고 제목을 자른다.
  const epMatch = trimmed.match(
    /^(.*?)(?:^|[\s\u3000])(?:EP\.?|Episode|E)[\s\u3000]*0*(\d+)(?:[\s\u3000]*(?:[-:]|\d{4}-\d{2}-\d{2}).*)?$/i,
  );
  if (epMatch) {
    const series = epMatch[1].trim();
    const nextEp = parseInt(epMatch[2], 10) + 1;
    return series ? `${series} EP${nextEp}` : `EP${nextEp}`;
  }

  // Pattern 4: Trailing number: e.g. 'Punch 3', and the Korean '에피소드 4' form this function writes.
  // 4자리 연도(2024)는 회차가 아니므로 올리지 않는다.
  const numMatch = trimmed.match(/^(.*?)(?:[\s\u3000]+0*(\d+))$/i);
  if (numMatch) {
    const series = numMatch[1].trim();
    const current = parseInt(numMatch[2], 10);
    if (series && current >= 1 && current < 1000) {
      return `${series} ${current + 1}`;
    }
  }

  // Fallback: If no episode number detected, return the base series title
  return trimmed;
}

function _isNetflixRecordingUrl(value) {
  try {
    return /(^|\.)netflix\.com$/i.test(new URL(value).hostname);
  } catch (_error) {
    return false;
  }
}

async function _resolveRecordingTitle(tabId, requestedTitle, tabTitle, tabUrl) {
  const fallbackTitle = [requestedTitle, tabTitle]
    .map(_normalizeRecordingTitle)
    .find(title => !_isGenericRecordingTitle(title)) || "";

  try {
    const metadata = await _sendMessageToMainFrame(tabId, {
      type: "GET_PAGE_MEDIA_METADATA",
    });
    const pageTitle = _normalizeRecordingTitle(metadata?.title);
    if (!_isGenericRecordingTitle(pageTitle)) {
      console.log(`[Jimaku] 작품명 감지 (${metadata?.source || "page"}): ${pageTitle}`);
      if (_isGenericRecordingTitle(fallbackTitle) ||
          _isRecordingTitleImprovement(fallbackTitle, pageTitle)) return pageTitle;
      if (_isRecordingTitleImprovement(pageTitle, fallbackTitle)) return fallbackTitle;
      if (_isNetflixRecordingUrl(tabUrl)) return pageTitle;
      return fallbackTitle;
    }
  } catch (error) {
    console.warn("[Jimaku] 작품명 감지 실패, 탭 제목을 사용합니다:", error.message);
  }

  return fallbackTitle;
}

async function _storeActiveSubtitleForTab(tabId, activeSubtitle) {
  const stored = await chrome.storage.local.get("activeSubtitlesByTab");
  const activeSubtitlesByTab = stored.activeSubtitlesByTab || {};
  activeSubtitlesByTab[String(tabId)] = activeSubtitle;
  await chrome.storage.local.set({ activeSubtitlesByTab, activeSubtitle });
}

async function _getActiveSubtitleForTab(tabId) {
  if (tabId == null) return null;
  try {
    const stored = await chrome.storage.local.get("activeSubtitlesByTab");
    return stored.activeSubtitlesByTab?.[String(tabId)] || null;
  } catch (_error) {
    return null;
  }
}

// 실시간 한국어 CC 자동 싱크에 필요한 데이터를 모아 줍니다.
// - recordedKoContent: 이 자막의 한국어 원문(녹음 STT) SRT
// - referenceCcContent: 넷플릭스 매니페스트·티빙 트랙의 한국어 CC 원문
// 어떤 실패도 예외로 올리지 않고 사유를 담아 돌려줍니다.
async function _fetchRealtimeCcSyncData(message, sender) {
  const tabId = sender?.tab?.id;
  const url = sender?.tab?.url || sender?.url || message?.url || "";
  const response = {
    ok: true,
    recordedKoContent: "",
    referenceCcContent: "",
    referenceCcFormat: "",
    referenceCcError: "",
  };

  if (message?.needRecordedKo) {
    try {
      response.recordedKoContent = await _fetchRecordedKoContent(message.subtitleMeta, tabId, url);
    } catch (error) {
      console.warn("[Jimaku] 한국어 원문 자막 조회 실패:", error?.message || error);
    }
  }

  if (message?.needReferenceCc) {
    try {
      const target = _liveVideoFromUrl(url);
      let source = null;
      if (tabId == null || !target) {
        response.referenceCcError = "unsupported_page";
      } else if (target.service === "netflix") {
        source = await _collectNetflixSource(tabId, "ko", "ko");
      } else if (target.service === "tving") {
        source = await _collectTvingSource(tabId, "ko");
      } else {
        response.referenceCcError = "unsupported_service";
      }
      if (source) {
        if (source.content && !source.error && source.sourceLanguage === "ko") {
          response.referenceCcContent = source.content;
          response.referenceCcFormat = source.format || "";
        } else {
          response.referenceCcError = source.code || source.error || "track_unavailable";
        }
      }
    } catch (error) {
      response.referenceCcError = error?.message || "collection_failed";
    }
  }
  return response;
}

async function _fetchRecordedKoContent(subtitleMeta, tabId, url) {
  let meta = subtitleMeta;
  if (!meta?.filename && !meta?.sessionId) {
    const stored = await _getActiveSubtitleForTab(tabId);
    if (!stored?.url || JimakuGDrive.normalizeUrl(stored.url) !== JimakuGDrive.normalizeUrl(url)) return "";
    meta = stored;
  }
  const filename = meta.filename || (meta.sessionId ? `${meta.sessionId}.srt` : "");
  if (!/^[^/\\]+\.srt$/i.test(filename)) return "";
  const sessionId = meta.sessionId || filename.replace(/\.srt$/i, "");

  const fromLocal = async () => {
    const resp = await serverFetch(`/api/subtitles/ko/${encodeURIComponent(filename)}`);
    return resp.ok ? await resp.text() : "";
  };
  const fromGDrive = async () => {
    const gdriveStorage = await _hydrateGDriveFromBackendIfUnset();
    if (!gdriveStorage?.gdriveConnected) return "";
    // 같은 영상에도 여러 녹음이 있을 수 있으므로 현재 자막의 세션에 맞는 원문을 찾습니다.
    if (gdriveStorage.gdriveMetadataUrl) {
      try {
        const metadata = await jimakuGDrive.fetchMetadata(gdriveStorage.gdriveMetadataUrl);
        const downloadUrl = metadata?.[sessionId]?.files?.ko;
        const content = downloadUrl ? await jimakuGDrive.downloadSubtitle(downloadUrl) : "";
        if (content?.trim()) return content;
      } catch (_error) {
        // 메타데이터로 받을 수 없으면 연결된 폴더에서 파일을 찾습니다.
      }
    }
    if (!gdriveStorage.gdriveFolderId) return "";
    const files = await jimakuGDrive.scanSubtitleFiles(gdriveStorage.gdriveFolderId);
    const match = files?.ko?.find((file) => file.filename === filename);
    return match?.downloadUrl ? await jimakuGDrive.downloadSubtitle(match.downloadUrl) : "";
  };

  const order = meta.source === "gdrive" ? [fromGDrive, fromLocal] : [fromLocal, fromGDrive];
  for (const load of order) {
    try {
      const content = await load();
      if (content && content.trim()) return content;
    } catch (_error) {
      // 한 곳이 실패하면 다음 저장소를 시도합니다.
    }
  }
  return "";
}

function _calculateSubtitleSyncOffset(anchor) {
  const recorderStartedAt = Number(anchor?.recorderStartedAtEpochMs);
  const videoStartedAt = Number(anchor?.videoStartedAtEpochMs);
  const videoTime = Math.max(0, Number(anchor?.videoStartTimeSeconds) || 0);
  const playbackRate = Math.max(0.1, Number(anchor?.playbackRate) || 1);
  if (!Number.isFinite(recorderStartedAt) || !Number.isFinite(videoStartedAt)) {
    return null;
  }

  const elapsedSeconds = Math.max(0, (videoStartedAt - recorderStartedAt) / 1000);
  // 일시정지 상태에서 녹음을 시작했다면 영상 재생 전의 무음 시간도 SRT 시간에 포함됩니다.
  // 이미 재생 중이었다면 녹음 시작 순간의 영상 위치를 재생 속도로 역산합니다.
  return anchor.videoWasPaused
    ? elapsedSeconds - videoTime
    : (elapsedSeconds * playbackRate) - videoTime;
}

async function _persistRecordingSyncAnchor(anchor) {
  if (!anchor?.sessionId || anchor.sessionId !== state.currentSessionId) {
    return { skipped: true, reason: "stale_session" };
  }
  if (
    state._subtitleSyncOffsetSeconds !== null
    && state._subtitleSyncOffsetSeconds !== undefined
    && Number.isFinite(Number(state._subtitleSyncOffsetSeconds))
  ) {
    return { skipped: true, reason: "anchor_already_saved" };
  }
  const syncOffset = _calculateSubtitleSyncOffset(anchor);
  if (!Number.isFinite(syncOffset)) {
    return { skipped: true, reason: "invalid_anchor" };
  }

  const response = await serverFetch(`/api/recording/sync-anchor`, {
    method: "POST",
    signal: AbortSignal.timeout(RECORDING_CONTROL_TIMEOUT_MS),
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      session_id: anchor.sessionId,
      video_start_time_seconds: Math.max(0, Number(anchor.videoStartTimeSeconds) || 0),
      subtitle_sync_offset_seconds: syncOffset,
      video_duration_seconds: Number.isFinite(anchor.videoDurationSeconds) && anchor.videoDurationSeconds > 0
        ? anchor.videoDurationSeconds : null,
      recorder_started_at_ms: Number(anchor.recorderStartedAtEpochMs) || null,
      video_started_at_ms: Number(anchor.videoStartedAtEpochMs) || null,
      video_was_paused: anchor.videoWasPaused === true,
      playback_rate: Math.max(0.1, Number(anchor.playbackRate) || 1),
      sync_method: anchor.syncMethod || "recording_video_handshake",
    }),
  });
  await requireOk(response, "녹음-영상 싱크 저장");

  state._subtitleSyncOffsetSeconds = Math.round(syncOffset * 1000) / 1000;
  state._recordingVideoStartTimeSeconds = Math.max(
    0,
    Number(anchor.videoStartTimeSeconds) || 0,
  );
  await chrome.storage.local.set({ jimakuState: state });
  console.log(
    `[Jimaku] 자동 싱크 저장: offset=${state._subtitleSyncOffsetSeconds}s `
    + `(video=${state._recordingVideoStartTimeSeconds}s)`,
  );
  return { ok: true, syncOffsetSeconds: state._subtitleSyncOffsetSeconds };
}

async function _startVideoForRecording(tabId, sessionId, recorderStartedAtEpochMs) {
  const retryDelaysMs = [0, 400, 800, 1200, 2000, 3000, 4000];
  let lastReason = "video_not_found";
  for (const delayMs of retryDelaysMs) {
    if (delayMs > 0) {
      await new Promise(resolve => setTimeout(resolve, delayMs));
    }
    if (!state.isRecording || state.currentSessionId !== sessionId) {
      return { skipped: true, reason: "stale_session" };
    }
    try {
      const anchor = await _sendMessageToMainFrame(tabId, {
        type: "START_VIDEO_FOR_RECORDING",
        sessionId,
        recorderStartedAtEpochMs,
      });
      if (anchor?.ok && anchor?.playStarted) {
        return await _persistRecordingSyncAnchor(anchor);
      }
      if (anchor?.pendingManualPlay) {
        console.warn("[Jimaku] 영상 자동 재생 차단 — 사용자의 다음 재생 시점에 자동 싱크합니다.");
        return { pendingManualPlay: true, error: anchor.error };
      }
      lastReason = anchor?.error || "video_not_found";
    } catch (error) {
      lastReason = error.message;
    }
  }
  console.warn("[Jimaku] 영상 자동 재생/싱크 재시도 소진:", lastReason);
  return { skipped: true, reason: lastReason };
}

// ─── 녹음 제어 ───

function _recordingStartBody(tab, resolvedTitle, contextHint, labels, languageSettings) {
  return {
    title: resolvedTitle,
    url: tab.url,
    context_hint: contextHint || "",
    labels: Array.isArray(labels) ? labels : [],
    selective_language_enabled: languageSettings?.enabled === true,
    selective_source_language: languageSettings?.sourceLanguage || "ja",
    selective_output_language: languageSettings?.outputLanguage || "ja",
  };
}

async function _postRecordingStart(tab, resolvedTitle, contextHint, labels, languageSettings) {
  let response;
  try {
    response = await serverFetch(`/api/recording/start`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(_recordingStartBody(
        tab,
        resolvedTitle,
        contextHint,
        labels,
        languageSettings,
      )),
      signal: AbortSignal.timeout(RECORDING_CONTROL_TIMEOUT_MS),
    });
  } catch (error) {
    return recordingServerConnectionError(error);
  }
  await requireOk(response, "녹음 세션 시작");
  const data = await response.json();
  return { sessionId: data.session_id, resolvedTitle };
}

async function prepareRecordingSession(message) {
  if (state.isRecording) {
    return { error: "이미 녹음 중입니다." };
  }
  // 준비나 시작이 진행 중일 때 같은 요청이 또 오면 새 세션을 만들지 않습니다.
  if (_preparingRecording || _startingRecording) {
    return { error: "녹음 시작을 준비하는 중입니다. 잠시만 기다려 주세요.", errorCode: "recording_start_in_progress" };
  }
  _preparingRecording = true;
  try {
    return await _prepareRecordingSessionOnce(message);
  } finally {
    _preparingRecording = false;
  }
}

async function _prepareRecordingSessionOnce(message) {
  const tab = await chrome.tabs.get(message.tabId);
  let resolvedTitle = _normalizeRecordingTitle(message.title);
  if (_isGenericRecordingTitle(resolvedTitle)) {
    await _ensureCurrentContentScriptVersion(message.tabId);
    resolvedTitle = await _resolveRecordingTitle(
      message.tabId,
      message.title,
      tab.title,
      tab.url,
    );
  }
  return _postRecordingStart(
    tab,
    resolvedTitle,
    message.contextHint,
    message.labels,
    message.languageSettings,
  );
}

async function abortPreparedSession(sessionId) {
  if (!sessionId) return { ok: false };
  const response = await serverFetch(`/api/recording/abort`, {
    method: "POST",
    signal: AbortSignal.timeout(RECORDING_MERGE_TIMEOUT_MS),
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ session_id: sessionId }),
  });
  await requireOk(response, "준비된 녹음 세션 정리");
  return { ok: true };
}

async function startRecording(...args) {
  if (state.isRecording) {
    console.warn("[Jimaku] 이미 녹음 중입니다.");
    return { error: "이미 녹음 중입니다." };
  }
  // 상태가 true 가 되기 전에 두 번째 호출이 들어오면 첫 세션이 고아가 됩니다.
  if (_startingRecording) {
    console.warn("[Jimaku] 녹음 시작이 이미 진행 중입니다.");
    return { error: "녹음 시작이 이미 진행 중입니다.", errorCode: "recording_start_in_progress" };
  }
  _startingRecording = true;
  try {
    return await _startRecordingOnce(...args);
  } finally {
    _startingRecording = false;
  }
}

async function _startRecordingOnce(
  tabId,
  title = "",
  streamId = null,
  contextHint = "",
  labels = [],
  languageSettings = null,
  existingSessionId = null,
) {

  let sessionId = existingSessionId || null;
  try {
    // 1. 탭 정보 가져오기
    const tab = await chrome.tabs.get(tabId);
    let resolvedTitle = _normalizeRecordingTitle(title);
    // 세션 생성은 스트림 ID를 받기 전에 끝낸다. ID를 쥔 채 최대 30초를
    // 기다리면 Chromium의 10초 유효시간이 지난다.
    if (!existingSessionId) {
      if (_isGenericRecordingTitle(resolvedTitle)) {
        await _ensureCurrentContentScriptVersion(tabId);
        resolvedTitle = await _resolveRecordingTitle(tabId, title, tab.title, tab.url);
      }
      const posted = await _postRecordingStart(
        tab,
        resolvedTitle,
        contextHint,
        labels,
        languageSettings,
      );
      if (posted.error) return posted;
      sessionId = posted.sessionId;
      resolvedTitle = posted.resolvedTitle || resolvedTitle;
    }

    // 2. streamId는 popup에서 세션 생성 직후 발급해 전달받는다.
    if (!streamId) {
      // 복구 등 popup 없이 호출되는 경우 fallback 시도
      try {
        streamId = await chrome.tabCapture.getMediaStreamId({ targetTabId: tabId });
      } catch (e) {
        console.error("[Jimaku] tabCapture 실패 (사용자 제스처 필요):", e);
        throw new Error("탭 오디오 캡처 실패. Extension 팝업에서 녹음을 시작해주세요.");
      }
    }

    // 4. Offscreen Document 생성 및 녹음 시작
    await ensureOffscreenDocument();
    const recorderApiBase = await resolveServerBase();

    const recorderResult = await chrome.runtime.sendMessage({
      type: "START_RECORDING",
      target: "offscreen",
      data: {
        streamId,
        sessionId,
        apiBase: recorderApiBase,
      },
    });
    if (!recorderResult?.ok) {
      throw new Error(
        recorderResult?.error?.message || "MediaRecorder를 시작하지 못했습니다.",
      );
    }

    // 5. 상태 업데이트
    _lastClosedSessionId = null;
    state = {
      isRecording: true,
      isAdPaused: false,
      skippedAdCount: 0,
      skippedAdDurationSeconds: 0,
      currentSessionId: sessionId,
      currentTabId: tabId,
      currentUrl: tab.url,
      chunkIndex: 0,
      recordingStartTime: Date.now(),
      recordingError: null,
      // 복구에 필요한 정보 저장
      _streamId: streamId,
      _title: resolvedTitle,
      _titleInferred: false,
      _contextHint: contextHint || "",
      _labels: Array.isArray(labels) ? labels : [],
      _selectiveLanguageEnabled: languageSettings?.enabled === true,
      _selectiveSourceLanguage: languageSettings?.sourceLanguage || "ja",
      _selectiveOutputLanguage: languageSettings?.outputLanguage || "ja",
      _recorderStartedAtEpochMs: recorderResult.startedAtEpochMs,
      _recordingVideoStartTimeSeconds: null,
      _subtitleSyncOffsetSeconds: null,
      _referenceCcUploaded: false,
      _referenceCcPostAdRetryAttempted: false,
    };

    await chrome.storage.local.set({ jimakuState: state });
    // 프리롤 광고 중에 녹음을 시작하면 광고 음성이 세션에 섞입니다.
    // 회차 전환·복구 경로와 동일하게 즉시 광고 일시정지를 적용합니다.
    await _reapplyAdPauseIfPlaying(tabId);
    const videoSyncResult = await _startVideoForRecording(
      tabId,
      sessionId,
      recorderResult.startedAtEpochMs,
    );
    await chrome.alarms.clear(FIRST_CHUNK_WATCHDOG_ALARM);
    chrome.alarms.create(FIRST_CHUNK_WATCHDOG_ALARM, {
      delayInMinutes: FIRST_CHUNK_TIMEOUT_MINUTES,
    });
    _uploadRecordingReferenceCcInBackground(tabId, sessionId, tab.url).catch(() => {});
    if (_needsRecordingTitleRefresh(resolvedTitle, tab.url)) {
      _updateTitleWhenReady(tabId, sessionId, tab.url);
    }

    console.log(`[Jimaku] 녹음 시작: ${sessionId} (탭: ${tabId})`);
    return {
      sessionId,
      message: videoSyncResult?.pendingManualPlay
        ? "녹음이 시작되었습니다. 영상 재생이 차단되어 재생 버튼을 누르면 자동으로 싱크됩니다."
        : "녹음과 영상 재생이 동기화되어 시작되었습니다.",
      videoSync: videoSyncResult,
    };

  } catch (error) {
    console.error("[Jimaku] 녹음 시작 실패:", error);
    if (sessionId && !state.isRecording) {
      try {
        await serverFetch(`/api/recording/abort`, {
          method: "POST",
          signal: AbortSignal.timeout(RECORDING_MERGE_TIMEOUT_MS),
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ session_id: sessionId }),
        });
      } catch (abortError) {
        console.warn("[Jimaku] 시작 실패 세션 정리 실패:", abortError.message);
      }
      // 오프스크린이 이미 만들어졌을 수 있습니다. 남기면 다음 시작이 꼬입니다.
      try {
        await closeOffscreenDocument();
      } catch (_closeError) {}
    }
    return { error: error.message };
  }
}

// 영상 종료 감지와 같은 기준입니다. 위치만 끝으로 이동한 녹음은 완성본이 아닙니다.
const MANUAL_STOP_COMPLETE_RATIO = 0.985;

async function planManualStop(sessionId, tabId) {
  if (
    _pendingVideoEndFinalize &&
    _pendingVideoEndFinalize.sessionId === sessionId &&
    _pendingVideoEndFinalize.tabId === tabId
  ) {
    return {
      action: "finalize",
      reason: "manual_stop_after_video_end",
      videoDuration: _pendingVideoEndFinalize.videoDuration || 0,
    };
  }

  const videoEndState = await getVideoEndStateFromTab(tabId);
  if (videoEndState?.isAdPlaying || state.isAdPaused) {
    return { action: "keep", reason: "manual_stop_ad" };
  }
  const duration = videoEndState?.duration;
  const currentTime = videoEndState?.currentTime;
  if (!videoEndState?.hasVideo || !Number.isFinite(duration) || duration <= 0
      || !Number.isFinite(currentTime) || currentTime < 0 || currentTime > duration + 1) {
    return { action: "keep", reason: "manual_stop_unknown_progress" };
  }

  const elapsedSeconds = (Date.now() - Number(state.recordingStartTime || Date.now())) / 1000;
  const watchedRatio = Math.min(1, currentTime / duration);
  // 플레이어가 끝난 뒤 처음으로 돌아간 경우에는 0%로 오인해 지우지 않습니다.
  if (videoEndState.paused && currentTime <= Math.min(60, duration * 0.05)
      && elapsedSeconds >= duration * 0.9 && !videoEndState.effectiveEnded) {
    return { action: "keep", reason: "manual_stop_stalled_after_reset" };
  }
  const nearEnd = watchedRatio >= MANUAL_STOP_COMPLETE_RATIO || duration - currentTime <= 30;
  if (videoEndState.effectiveEnded || nearEnd) {
    const recordedSeconds = elapsedSeconds - (Number(state.skippedAdDurationSeconds) || 0);
    if (recordedSeconds >= duration * 0.95) {
      return {
        action: "finalize",
        reason: videoEndState.effectiveEnded ? "manual_stop_effective_end" : "manual_stop_near_end",
        videoDuration: duration,
        watchedRatio,
      };
    }
    if (videoEndState.effectiveEnded || !state.recordingStartTime) {
      return { action: "keep", reason: "manual_stop_uncertain_coverage" };
    }
  }
  return { action: "discard", reason: "manual_stop_mid_video", watchedRatio };
}

async function stopRecording(confirmation = null) {
  if (!state.isRecording) {
    return { error: "녹음 중이 아닙니다." };
  }
  // 영상 종료·무음 finalize 가 진행 중이면 같은 세션에 abort 를 겹쳐 보내지 않습니다.
  if (_isFinalizing) {
    return { skipped: true, reason: "already_finalizing", error: "녹음 완료 처리가 진행 중입니다." };
  }

  let recorderStopped = false;
  let keepPathActive = false;
  const sessionId = state.currentSessionId;
  try {
    const tabId = state.currentTabId;
    const plan = await planManualStop(sessionId, tabId);

    // 확인창을 띄워 둔 사이 회차가 넘어가거나 종료 처리가 시작될 수 있습니다.
    if (_isFinalizing || !state.isRecording || state.currentSessionId !== sessionId
        || (confirmation && (confirmation.sessionId !== sessionId || confirmation.action !== plan.action))
        || (!confirmation && plan.action === "discard")) {
      return { error: "녹음 상태가 달라졌습니다. 현재 회차와 종료 방식을 다시 확인해 주세요." };
    }

    if (plan.action === "finalize") {
      cancelPendingVideoEndFinalize("manual_stop_promoted_to_finalize");
      return await finalizeCurrentSession(sessionId, tabId, plan.reason, plan.videoDuration);
    }

    cancelPendingVideoEndFinalize("manual_stop");

    // 중지 도중에는 헬스체크가 녹음기를 되살리지 못하게 합니다.
    _isFinalizing = true;
    keepPathActive = true;

    // 1. Offscreen Document에 녹음 중지 요청
    const stopResult = await requestOffscreenStop();
    if (!stopResult?.ok) {
      throw new Error(stopResult?.error?.message || "마지막 오디오 청크 저장 실패");
    }
    recorderStopped = true;

    if (plan.action === "keep" && (state._titleInferred || _needsRecordingTitleRefresh(state._title, state.currentUrl))) {
      await _repairRecordingTitleBeforeFinalize(sessionId, tabId);
    }

    // 미완성 폐기는 같은 세션에 대한 명시적인 확인을 거친 경우에만 허용합니다.
    const response = await serverFetch(`/api/recording/abort`, {
      method: "POST",
      signal: AbortSignal.timeout(RECORDING_MERGE_TIMEOUT_MS),
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        session_id: sessionId,
        discard: plan.action === "discard",
        trim_trailing_silent_chunks: plan.reason === "manual_stop_stalled_after_reset",
      }),
    });
    await requireOk(response, "녹음 중단 처리");
    const data = await response.json();
    await chrome.alarms.clear(FIRST_CHUNK_WATCHDOG_ALARM);

    // 4. 상태 초기화
    _lastClosedSessionId = sessionId;
    state = _createIdleRecordingState(null);
    await chrome.storage.local.set({ jimakuState: state });

    // 5. Offscreen Document 정리
    await closeOffscreenDocument();

    console.log(`[Jimaku] 녹음 종료 (${plan.reason}): ${sessionId}`);
    return { sessionId, stopAction: plan.action, ...data };

  } catch (error) {
    console.error("[Jimaku] 녹음 종료 실패:", error);
    // 녹음기는 이미 멈췄는데 서버 보존 요청만 실패한 경우입니다. 상태를 "녹음 중" 으로
    // 두면 헬스체크가 사용자가 멈춘 녹음기를 다시 켜므로 상태를 비우고 알립니다.
    if (recorderStopped && state.currentSessionId === sessionId) {
      _lastClosedSessionId = sessionId;
      state = _createIdleRecordingState({
        code: "recording_stop_failed",
        message: error.message,
        sessionId,
        at: Date.now(),
      });
      await chrome.storage.local.set({ jimakuState: state }).catch(() => {});
      try {
        await closeOffscreenDocument();
      } catch (_closeError) {}
    }
    return { error: error.message };
  } finally {
    if (keepPathActive) _isFinalizing = false;
  }
}

// ─── 영상 재생 종료 감지 (마지막 화 자동 finalize) ───

async function handleVideoEnded(videoDuration, tabId) {
  // 녹음 중이 아니면 무시
  if (!state.isRecording) {
    return { skipped: true, reason: "not_recording" };
  }

  // 해당 탭에서 녹음 중인지 확인
  if (tabId !== state.currentTabId) {
    return { skipped: true, reason: "different_tab" };
  }

  // 이미 finalize 진행 중이면 무시 (URL 변경과 경합 방지)
  if (_isFinalizing) {
    console.log("[Jimaku] 이미 finalize 진행 중, video ended 무시");
    return { skipped: true, reason: "already_finalizing" };
  }

  const sessionId = state.currentSessionId;
  const expectedUrl = state.currentUrl;

  if (
    _pendingVideoEndFinalize &&
    _pendingVideoEndFinalize.sessionId === sessionId &&
    _pendingVideoEndFinalize.tabId === tabId
  ) {
    return { scheduled: true, sessionId, reason: "already_scheduled" };
  }

  cancelPendingVideoEndFinalize("reschedule");
  console.log(
    `[Jimaku] 영상 종료 후보 감지 → ${_VIDEO_END_FINALIZE_DELAY_MS / 1000}s 후 자동 finalize 예약 ` +
    `(세션: ${sessionId})`
  );

  const pending = {
    sessionId,
    tabId,
    expectedUrl,
    videoDuration,
    scheduledAtMs: Date.now(),
  };
  const scheduled = _scheduleVideoEndFinalize(pending);
  await chrome.storage.local.set({ [JIMAKU_PENDING_VIDEO_END_KEY]: pending });

  return { scheduled: true, sessionId, ...scheduled };
}

// ─── URL 변경 감지 (회차 변경 대응) ───

chrome.tabs.onUpdated.addListener(async (tabId, changeInfo, tab) => {
  await stateReady;
  if (!state.isRecording || tabId !== state.currentTabId) return;
  if (!changeInfo.url) return;

  const newUrl = changeInfo.url;
  const oldUrl = state.currentUrl;

  if (newUrl === oldUrl) return;
  if (isNonPlaybackNavigationUrl(newUrl)) {
    console.log(`[Jimaku] 비재생 화면 URL 변경 무시: ${newUrl}`);
    return;
  }

  const oldVideo = _liveVideoFromUrl(oldUrl);
  const newVideo = _liveVideoFromUrl(newUrl);
  if (oldVideo && newVideo
      && oldVideo.service === newVideo.service
      // Prime 의 URL ID 는 시리즈 ID 라 회차 구분에 쓸 수 없습니다.
      && oldVideo.service !== "prime"
      && String(oldVideo.videoId) === String(newVideo.videoId)) {
    // Netflix 의 trackId/tctx 갱신처럼 같은 영상의 쿼리만 바뀐 경우입니다.
    // 세션을 끊으면 빈 회차가 생기고 탭 캡처가 실패합니다.
    state.currentUrl = newUrl;
    if (_pendingVideoEndFinalize && _pendingVideoEndFinalize.sessionId === state.currentSessionId) {
      _pendingVideoEndFinalize.expectedUrl = newUrl;
      await chrome.storage.local.set({ [JIMAKU_PENDING_VIDEO_END_KEY]: _pendingVideoEndFinalize });
    }
    await chrome.storage.local.set({ jimakuState: state });
    return;
  }

  if (!newVideo) {
    // 재생 페이지를 벗어나면 이전 세션만 완료하고 새 세션은 시작하지 않습니다.
    console.log(`[Jimaku] 재생 페이지 이탈 감지 → 녹음 종료: ${newUrl}`);
    cancelPendingVideoEndFinalize("left_playback_page");
    await finalizeCurrentSession(state.currentSessionId, tabId, "left_playback_page", 0, false);
    return;
  }

  console.log(`[Jimaku] URL 변경 감지 (새 회차): ${oldUrl} → ${newUrl}`);
  cancelPendingVideoEndFinalize("url_changed");

  // 이미 finalize 진행 중이면 스킵 (video ended와 경합 방지)
  if (_isFinalizing) {
    console.log("[Jimaku] 이미 finalize 진행 중, URL 변경 무시");
    return;
  }
  _isFinalizing = true;

  // 이 핸들러가 끝날 때까지 state.currentSessionId 는 "이미 finalize 된 이전
  // 세션"을 가리킵니다. 비동기 finalize 대기 중 다른 핸들러가 state를 건드려도
  // 새 회차에 이전 회차의 제목·컨텍스트 힌트·터보 설정·탭 ID가 온전히 계승되도록
  // await 전에 스냅샷을 떠 둡니다.
  const finalizedSessionId = state.currentSessionId;
  const prevTitle = state._title || "";
  const prevContextHint = state._contextHint || "";
  const prevLabels = Array.isArray(state._labels) ? state._labels.slice() : [];
  const prevSelectiveLanguageEnabled = state._selectiveLanguageEnabled === true;
  const prevSelectiveSourceLanguage = state._selectiveSourceLanguage || "ja";
  const prevSelectiveOutputLanguage = state._selectiveOutputLanguage || "ja";
  let createdNextSessionId = null;
  let finalizeAccepted = false; // 서버가 이전 세션 finalize 를 받아들였는지

  try {
    // 1. 현재 녹음 정지
    const stopResult = await requestOffscreenStop();
    if (!stopResult?.ok) {
      throw new Error(stopResult?.error?.message || "이전 회차의 마지막 오디오 청크 저장 실패");
    }

    // 2. 이전 세션 finalize
    const finalizeResponse = await serverFetch(`/api/recording/finalize`, {
      method: "POST",
      signal: AbortSignal.timeout(RECORDING_MERGE_TIMEOUT_MS),
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ session_id: finalizedSessionId, finalize_reason: "episode_changed" }),
    });
    await requireOk(finalizeResponse, "이전 회차 녹음 완료 처리");
    finalizeAccepted = true;
    await watchPipelineSession(finalizedSessionId, prevTitle);

    console.log(`[Jimaku] 이전 세션 종료: ${finalizedSessionId}`);

    // 3. 대기 후 새 페이지의 작품명을 읽는다. 스트림 ID는 그 다음에 발급한다.
    await new Promise(resolve => setTimeout(resolve, 1000));
    let nextTitle = _isGenericRecordingTitle(tab.title) ? "" : _normalizeRecordingTitle(tab.title);
    let titleInferred = false;
    try {
      await _ensureCurrentContentScriptVersion(tabId);
      nextTitle = await _resolveRecordingTitle(tabId, tab.title, tab.title, newUrl);
    } catch (titleError) {
      console.warn("[Jimaku] 새 회차 작품명 감지 실패:", titleError.message);
    }

    // 새 회차의 제목을 DOM에서 찾지 못했을 때의 연속성 대비(Continuity Fallback):
    // 이전 회차 녹음의 제목(prevTitle)이 유효한 경우, 회차 번호를 안전하게 계승한다.
    if (!nextTitle || _isGenericRecordingTitle(nextTitle)) {
      if (prevTitle && !_isGenericRecordingTitle(prevTitle)) {
        const inferred = _inferNextEpisodeTitle(prevTitle);
        if (inferred && !_isGenericRecordingTitle(inferred)) {
          console.log(`[Jimaku] 새 회차 제목 연속성 계승: '${prevTitle}' → '${inferred}'`);
          nextTitle = inferred;
          titleInferred = true;
        }
      }
    }

    // 4. 새 세션 시작 (컨텍스트 힌트 및 선택 언어 유지)
    const response = await serverFetch(`/api/recording/start`, {
      method: "POST",
      signal: AbortSignal.timeout(RECORDING_CONTROL_TIMEOUT_MS),
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        title: nextTitle,
        url: newUrl,
        context_hint: prevContextHint,
        labels: prevLabels,
        selective_language_enabled: prevSelectiveLanguageEnabled,
        selective_source_language: prevSelectiveSourceLanguage,
        selective_output_language: prevSelectiveOutputLanguage,
      }),
    });
    await requireOk(response, "새 회차 녹음 세션 시작");
    const data = await response.json();
    createdNextSessionId = data.session_id || null;

    // 5. 새 tabCapture 스트림 ID
    const streamId = await chrome.tabCapture.getMediaStreamId({
      targetTabId: tabId,
    });

    // 6. 새 녹음 시작
    await ensureOffscreenDocument();
    const newEpisodeApiBase = await resolveServerBase();
    const recorderResult = await chrome.runtime.sendMessage({
      type: "START_RECORDING",
      target: "offscreen",
      data: {
        streamId,
        sessionId: data.session_id,
        apiBase: newEpisodeApiBase,
      },
    });
    if (!recorderResult?.ok) {
      throw new Error(
        recorderResult?.error?.message || "새 회차 MediaRecorder를 시작하지 못했습니다.",
      );
    }

    // 7. 상태 업데이트 (isRecording 과 currentTabId 도 명시적으로 고정)
    state.isRecording = true;
    state.currentTabId = tabId;
    state.currentSessionId = data.session_id;
    state.currentUrl = newUrl;
    state.chunkIndex = 0;
    state.isAdPaused = false;
    state.skippedAdCount = 0;
    state.skippedAdDurationSeconds = 0;
    state.recordingStartTime = Date.now();
    state._streamId = streamId;
    state._title = nextTitle;
    state._titleInferred = titleInferred;
    state._contextHint = prevContextHint;
    state._labels = prevLabels;
    state._selectiveLanguageEnabled = prevSelectiveLanguageEnabled;
    state._selectiveSourceLanguage = prevSelectiveSourceLanguage;
    state._selectiveOutputLanguage = prevSelectiveOutputLanguage;
    state.recordingError = null;
    state._recorderStartedAtEpochMs = recorderResult.startedAtEpochMs;
    state._recordingVideoStartTimeSeconds = null;
    state._subtitleSyncOffsetSeconds = null;
    state._referenceCcUploaded = false;
    state._referenceCcPostAdRetryAttempted = false;
    await chrome.storage.local.set({ jimakuState: state });
    await _reapplyAdPauseIfPlaying(tabId);
    await _startVideoForRecording(
      tabId,
      data.session_id,
      recorderResult.startedAtEpochMs,
    );
    await chrome.alarms.clear(FIRST_CHUNK_WATCHDOG_ALARM);
    chrome.alarms.create(FIRST_CHUNK_WATCHDOG_ALARM, {
      delayInMinutes: FIRST_CHUNK_TIMEOUT_MINUTES,
    });

    console.log(`[Jimaku] 새 세션 시작: ${data.session_id} (URL: ${newUrl})`);

    _sendMessageToMainFrame(tabId, {
      type: "SESSION_CHANGED",
      sessionId: data.session_id,
      url: newUrl,
    }).catch(() => {});

    // 8. 페이지 로딩 완료 후 정확한 타이틀로 업데이트 및 한국어 가이드 자막(CC) 백그라운드 수집
    await _refreshRecordingTitleFromCurrentLive(tabId);
    _updateTitleWhenReady(tabId, data.session_id, newUrl);
    _uploadRecordingReferenceCcInBackground(tabId, data.session_id, newUrl).catch(() => {});

  } catch (error) {
    console.error("[Jimaku] 세션 전환 실패:", error);
    // 새 세션이 이미 생성된 경우에만 그 세션을 중단 대상으로 삼습니다.
    // finalize 는 성공했을 수 있으므로 finalizedSessionId 에는 절대 abort 하지 않습니다.
    const activeSessionId = state.currentSessionId;
    const targetSessionId =
      (activeSessionId && activeSessionId !== finalizedSessionId)
        ? activeSessionId
        : (createdNextSessionId && createdNextSessionId !== finalizedSessionId
          ? createdNextSessionId
          : null);
    if (!targetSessionId) {
      console.warn(
        "[Jimaku] 세션 전환 실패: 새 세션이 시작되지 않아 기존 세션을 그대로 둡니다."
      );
      // finalize 가 받아들여진 세션에는 abort 하지 않습니다.
      // 받아들여지기 전에 실패했다면 서버에 recording 으로 남으므로
      // finalizeCurrentSession 과 같이 미완성으로 보존합니다.
      if (!finalizeAccepted) {
        try {
          const abortResponse = await serverFetch(`/api/recording/abort`, {
            method: "POST",
            signal: AbortSignal.timeout(RECORDING_MERGE_TIMEOUT_MS),
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ session_id: finalizedSessionId }),
          });
          if (!abortResponse.ok) {
            console.warn(`[Jimaku] 회차 전환 실패 후 abort 응답: HTTP ${abortResponse.status}`);
          }
        } catch (abortError) {
          console.warn("[Jimaku] 회차 전환 실패 후 abort 실패:", abortError.message);
        }
      }
      try {
        await closeOffscreenDocument();
      } catch (_closeError) {}
      // 녹음 상태는 반드시 비웁니다. 남겨 두면 handleAutoSubtitle 가 "녹음 중" 으로
      // 자막 자동 로드를 영구히 건너뛰어 사용자가 자막이 없다고 오인합니다.
      await clearRecordingState();
      notifyRecordingFailure(finalizedSessionId, `회차 전환 중 녹음을 이어가지 못했습니다: ${error.message}`);
      return;
    }

    if (createdNextSessionId && targetSessionId === createdNextSessionId && state.currentSessionId !== createdNextSessionId) {
      // START_RECORDING 단계 이전에 실패해 서버에만 생성된 고아 세션을 정리합니다.
      state.isRecording = true;
      state.currentSessionId = createdNextSessionId;
    }

    await handleRecordingStorageFailure({
      sessionId: targetSessionId,
      code: "recording_session_transition_failed",
      message: error.message,
    });
  } finally {
    _lastClosedSessionId = finalizedSessionId;
    _isFinalizing = false;
  }
});

chrome.tabs.onRemoved.addListener(async (tabId) => {
  await stateReady;
  if (state.isRecording && Number(state.currentTabId) === Number(tabId)) {
    // 녹음 탭이 닫히면 tabCapture 스트림과 content 신호가 사라집니다.
    // 그대로 두면 UI 가 영구 "녹음 중" 으로 고착되므로 마지막 청크까지
    // 보존하도록 finalize 를 시도합니다.
    console.log(`[Jimaku] 녹음 탭 닫힘 감지 → 세션 finalize: ${state.currentSessionId}`);
    cancelPendingVideoEndFinalize("recording_tab_closed");
    await finalizeCurrentSession(state.currentSessionId, tabId, "tab_closed", 0, false).catch(() => {});
  }
  const stored = await chrome.storage.local.get(["activeSubtitle", "activeSubtitlesByTab"]);
  const activeSubtitlesByTab = stored.activeSubtitlesByTab || {};
  if (!Object.prototype.hasOwnProperty.call(activeSubtitlesByTab, String(tabId))) return;
  delete activeSubtitlesByTab[String(tabId)];
  await chrome.storage.local.set({ activeSubtitlesByTab });
  if (Number(stored.activeSubtitle?.tabId) === Number(tabId)) {
    await chrome.storage.local.remove("activeSubtitle");
  }
});

// ─── 타이틀 업데이트 (페이지 로딩 완료 대기) ───

/**
 * 페이지 로딩이 완료될 때까지 폴링하여 탭 타이틀이 변경되면 백엔드 세션을 업데이트합니다.
 * URL 변경 시점에는 이전 페이지의 타이틀이 남아있기 때문에, 새 페이지 로딩 후 정확한 타이틀을 가져옵니다.
 */
async function _publishRecordingTitle(sessionId, title, allowEpisodeReplacement = false) {
  const normalized = _normalizeRecordingTitle(title);
  const inferredReplacement = _isInferredTitleReplacement(normalized);
  const titleImproved = _isRecordingTitleImprovement(state._title, normalized);
  const replaceEpisode = allowEpisodeReplacement &&
    _recordingTitleHasEpisode(state._title) && _recordingTitleHasEpisode(normalized) &&
    (state._titleInferred ? inferredReplacement :
      (_sameRecordingEpisode(state._title, normalized) &&
        normalized.startsWith(state._title) && normalized.length > state._title.length)) &&
    normalized !== state._title && !_isGenericRecordingTitle(normalized);
  if (!state.isRecording || state.currentSessionId !== sessionId ||
      !replaceEpisode && !titleImproved) {
    return false;
  }
  const response = await serverFetch(`/api/recording/${sessionId}/title`, {
    method: "PATCH",
    signal: AbortSignal.timeout(RECORDING_CONTROL_TIMEOUT_MS),
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ title: normalized }),
  });
  await requireOk(response, "녹음 제목 갱신");
  if (state.currentSessionId !== sessionId) return false;
  state._title = normalized;
  if (state._titleInferred && (inferredReplacement ||
      (titleImproved && _recordingTitleHasEpisode(normalized)))) state._titleInferred = false;
  await chrome.storage.local.set({ jimakuState: state });
  console.log(`[Jimaku] 타이틀 업데이트: ${normalized}`);
  return true;
}

function _sameRecordingEpisode(left, right) {
  if (!_sameRecordingTitleSeries(left, right)) return false;
  const episodeNumber = title => {
    const match = _recordingTitleEpisodeMatch(title);
    const numbers = match?.[0].match(/\d+/g);
    return numbers ? Number(numbers[numbers.length - 1]) : null;
  };
  const currentNumber = episodeNumber(left);
  return currentNumber !== null && currentNumber === episodeNumber(right);
}

function _isInferredTitleReplacement(candidate) {
  const title = _normalizeRecordingTitle(candidate).normalize("NFKC");
  const match = _recordingTitleEpisodeMatch(title);
  const details = match ? title.slice(match.index + match[0].length).replace(/^[\s:：|｜.\-]+/, "").trim() : "";
  return state._titleInferred && !_isGenericRecordingTitle(candidate) &&
    _normalizeRecordingTitle(candidate) !== _normalizeRecordingTitle(state._title) &&
    Boolean(details) && _sameRecordingEpisode(state._title, candidate);
}

function _sameRecordingVideo(left, right) {
  const a = _liveVideoFromUrl(left);
  const b = _liveVideoFromUrl(right);
  return a && b ? a.service === b.service && a.videoId === b.videoId : left === right;
}

function _isCurrentTitleTarget(tabId, sessionId, expectedUrl) {
  return state.isRecording && state.currentSessionId === sessionId &&
    state.currentTabId === tabId && _sameRecordingVideo(state.currentUrl, expectedUrl);
}

async function _repairRecordingTitleBeforeFinalize(sessionId, tabId) {
  if (!state.isRecording || state.currentSessionId !== sessionId) return "";
  const expectedUrl = state.currentUrl;
  try {
    const tab = await chrome.tabs.get(tabId);
    if (!_isCurrentTitleTarget(tabId, sessionId, expectedUrl) ||
        !_sameRecordingVideo(tab.url, expectedUrl)) return "";
    const resolved = await _resolveRecordingTitle(tabId, tab.title, tab.title, tab.url);
    const latestTab = await chrome.tabs.get(tabId);
    if (!_isCurrentTitleTarget(tabId, sessionId, expectedUrl) ||
        !_sameRecordingVideo(latestTab.url, expectedUrl)) return "";
    const normalized = _normalizeRecordingTitle(resolved);
    if (!normalized || _isGenericRecordingTitle(normalized)) return "";
    if (_isRecordingTitleImprovement(state._title, normalized) || _isInferredTitleReplacement(normalized)) {
      await _publishRecordingTitle(sessionId, normalized, true);
    }
    return state._title;
  } catch (error) {
    console.warn("[Jimaku] 종료 직전 작품명 복구 실패:", error.message);
    return "";
  }
}

async function _updateTitleWhenReady(tabId, sessionId, expectedUrl) {
  if (_activeTitleRefreshes.has(sessionId)) return;
  _activeTitleRefreshes.add(sessionId);
  // 페이지 로딩 완료와 플레이어 제목 준비는 별개다. 프리롤 광고가 1분을
  // 넘기면 그 뒤에 실제 제목이 나타나므로 최대 5분간 재확인한다.
  try {
    for (let i = 0; i < 150; i++) {
      await new Promise(resolve => setTimeout(resolve, 2000));
      if (!_isCurrentTitleTarget(tabId, sessionId, expectedUrl)) return;
      try {
        const tab = await chrome.tabs.get(tabId);
        if (!_sameRecordingVideo(tab.url, expectedUrl)) return;
        const resolved = await _resolveRecordingTitle(tabId, tab.title, tab.title, tab.url);
        const latestTab = await chrome.tabs.get(tabId);
        if (!_isCurrentTitleTarget(tabId, sessionId, expectedUrl) ||
            !_sameRecordingVideo(latestTab.url, expectedUrl)) return;
        const published = await _publishRecordingTitle(sessionId, resolved, true);
        if (!state._titleInferred && !_needsRecordingTitleRefresh(state._title, expectedUrl) &&
            (published || _normalizeRecordingTitle(resolved) === state._title)) return;
      } catch (error) {
        console.warn("[Jimaku] 제목 갱신 재시도:", error.message);
      }
    }
  } finally {
    _activeTitleRefreshes.delete(sessionId);
  }
}

async function _refreshRecordingTitleFromLive(tabId, target, title) {
  const sessionId = state.currentSessionId;
  const expectedUrl = state.currentUrl;
  const recording = _liveVideoFromUrl(expectedUrl);
  if (!recording || recording.service !== target.service || recording.videoId !== target.videoId ||
      !_isCurrentTitleTarget(tabId, sessionId, expectedUrl) ||
      !(_isRecordingTitleImprovement(state._title, title) || _isInferredTitleReplacement(title))) return;
  try {
    const tab = await chrome.tabs.get(tabId);
    if (!_isCurrentTitleTarget(tabId, sessionId, expectedUrl) ||
        !_sameRecordingVideo(tab.url, expectedUrl) ||
        !(_isRecordingTitleImprovement(state._title, title) || _isInferredTitleReplacement(title))) return;
    await _publishRecordingTitle(sessionId, title, true);
  } catch (error) {
    console.warn("[Jimaku] 실시간 자막 제목 반영 실패:", error.message);
  }
}

async function _refreshRecordingTitleFromCurrentLive(tabId) {
  const entry = liveTranslations.get(tabId);
  if (!entry) return;
  await _refreshRecordingTitleFromLive(tabId, entry, entry.title);
}

// ─── 메시지 핸들러 ───

function _publicRecordingState() {
  return {
    isRecording: state.isRecording,
    isAdPaused: Boolean(state.isAdPaused),
    skippedAdCount: Number(state.skippedAdCount || 0),
    skippedAdDurationSeconds: Number(state.skippedAdDurationSeconds || 0),
    currentSessionId: state.currentSessionId,
    currentTabId: state.currentTabId,
    currentUrl: state.currentUrl,
    chunkIndex: state.chunkIndex,
    recordingStartTime: state.recordingStartTime,
    recordingError: state.recordingError,
  };
}

/**
 * 회차 전환·녹음기 복구처럼 녹음기를 새로 만든 직후에는 광고 일시정지가 빠집니다.
 * 콘텐츠 쪽 광고 감지는 광고 구간 동안 AD_ENTERED 를 다시 보내지 않으므로 직접 확인합니다.
 */
async function _reapplyAdPauseIfPlaying(tabId) {
  const videoState = await getVideoEndStateFromTab(tabId);
  if (videoState?.isAdPlaying) {
    await handleAdStateChanged({ isAdPlaying: true, transition: "AD_ENTERED", reason: "recorder_restarted" }, tabId);
  }
}

async function handleAdStateChanged(message, tabId) {
  if (!state.isRecording || !tabId || Number(tabId) !== Number(state.currentTabId)) {
    return { skipped: true, reason: "not_recording_tab" };
  }
  if (message.transition === "AD_EXITED" &&
      (state._titleInferred || _needsRecordingTitleRefresh(state._title, state.currentUrl))) {
    _updateTitleWhenReady(tabId, state.currentSessionId, state.currentUrl);
  }
  const stored = await chrome.storage.local.get({ adSkipSyncEnabled: true });
  // 토글이 꺼져 있을 때는 새 광고 일시정지만 건너뛰고, 이미 일시정지된 상태의 재개 신호는 통과시킵니다.
  if (stored?.adSkipSyncEnabled === false && (message.isAdPlaying || !state.isAdPaused)) {
    return { skipped: true, reason: "ad_skip_disabled" };
  }

  const sessionId = state.currentSessionId;
  if (message.isAdPlaying) {
    cancelPendingVideoEndFinalize("ad_break_started");
    if (Number(state.chunkIndex || 0) === 0) {
      await chrome.alarms.clear(FIRST_CHUNK_WATCHDOG_ALARM);
    }
    try {
      await chrome.runtime.sendMessage({
        type: "PAUSE_RECORDING_FOR_AD",
        target: "offscreen",
        data: { sessionId },
      });
    } catch (_error) {}
    state.isAdPaused = true;
  } else {
    try {
      await chrome.runtime.sendMessage({
        type: "RESUME_RECORDING_FROM_AD",
        target: "offscreen",
        data: { sessionId },
      });
    } catch (_error) {}
    state.isAdPaused = false;
    if (Number.isFinite(Number(message.skippedAdCount))) {
      state.skippedAdCount = Number(message.skippedAdCount);
    }
    if (Number.isFinite(Number(message.skippedAdDurationSeconds))) {
      state.skippedAdDurationSeconds = Number(message.skippedAdDurationSeconds);
    }
    if (Number(state.chunkIndex || 0) === 0) {
      chrome.alarms.create(FIRST_CHUNK_WATCHDOG_ALARM, {
        delayInMinutes: FIRST_CHUNK_TIMEOUT_MINUTES,
      });
    }
  }

  await chrome.storage.local.set({ jimakuState: state });
  return {
    ok: true,
    isAdPaused: state.isAdPaused,
    skippedAdCount: state.skippedAdCount,
    skippedAdDurationSeconds: state.skippedAdDurationSeconds,
  };
}

/**
 * GCP Credits 탭에서 파싱한 크레딧 스냅샷을 Jimaku 서버에 저장하고 팝업에 알립니다.
 */
async function _syncGcpLifecycleSnapshot(snapshot) {
  if (!snapshot || typeof snapshot !== "object") {
    throw new Error("동기화할 GCP 크레딧 데이터가 없습니다.");
  }
  const resp = await serverFetch(`/api/gcp/lifecycle`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(snapshot),
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    throw new Error(data?.detail || `GCP 크레딧 동기화 저장 실패 (${resp.status})`);
  }
  chrome.runtime.sendMessage({ type: "GCP_LIFECYCLE_UPDATED", data }).catch(() => {});
  return data;
}

/**
 * 열려 있는 GCP Credits 탭에서 즉시 크레딧 정보를 읽거나, 없으면 Credits 페이지를 엽니다.
 */
async function _syncGcpCreditsFromTab(creditsUrl) {
  const billingTabs = await chrome.tabs.query({ url: "https://console.cloud.google.com/billing*" });
  const creditsTabs = (Array.isArray(billingTabs) ? billingTabs : []).filter((tab) =>
    /\/credits(?:\/|$|\?)/i.test(String(tab?.url || "")),
  );
  const targetTab = creditsTabs.find((tab) => tab.active) || creditsTabs[0] || null;

  if (!targetTab || targetTab.id == null) {
    await chrome.tabs.create({
      url: creditsUrl || "https://console.cloud.google.com/billing",
      active: true,
    });
    return { ok: true, synced: false, openedTab: true };
  }

  let response = null;
  try {
    response = await chrome.tabs.sendMessage(targetTab.id, { type: "READ_GCP_CREDITS_NOW" });
  } catch (_firstError) {
    try {
      await chrome.scripting.executeScript({
        target: { tabId: targetTab.id },
        files: ["gcp-credits-sync.js"],
      });
      response = await chrome.tabs.sendMessage(targetTab.id, { type: "READ_GCP_CREDITS_NOW" });
    } catch (_retryError) {
      response = null;
    }
  }

  if (response?.ok && response?.snapshot) {
    const data = await _syncGcpLifecycleSnapshot(response.snapshot);
    return { ok: true, synced: true, data };
  }

  await chrome.tabs.update(targetTab.id, { active: true }).catch(() => {});
  return {
    ok: false,
    synced: false,
    error: "GCP Credits 테이블을 아직 읽지 못했습니다. 로그인 또는 페이지 로딩 완료 후 다시 시도해 주세요.",
  };
}

// 워커가 막 깨어났을 때는 storage 에서 상태를 복원하기 전일 수 있습니다.
// 그 상태로 처리하면 VIDEO_ENDED 가 버려지고 GET_STATE 가 idle 을 돌려줍니다.
// 복원이 끝난 뒤에 처리하고, 응답 채널은 열어 둡니다.
chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (_stateRestored) {
    return _handleRuntimeMessage(message, sender, sendResponse);
  }
  stateReady.then(() => {
    const keepOpen = _handleRuntimeMessage(message, sender, sendResponse);
    // 응답이 없는 메시지는 열어 둔 채널을 닫습니다.
    if (!keepOpen) {
      try { sendResponse(); } catch (_error) {}
    }
  });
  return true;
});

function _handleRuntimeMessage(message, sender, sendResponse) {
  if (message?.type === "GCP_CREDITS_SYNCED") {
    _syncGcpLifecycleSnapshot(message.snapshot)
      .then((data) => sendResponse({ ok: true, data }))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === "SYNC_GCP_CREDITS_FROM_TAB") {
    _syncGcpCreditsFromTab(message.creditsUrl)
      .then(sendResponse)
      .catch((error) => sendResponse({ ok: false, synced: false, error: error.message }));
    return true;
  }

  if (message?.target === "background") {
    switch (message.type) {
      case "GET_STATE":
        sendResponse(_publicRecordingState());
        return true;

      case "CLEAR_RECORDING_ERROR":
        state.recordingError = null;
        chrome.storage.local.set({ jimakuState: state }).then(() => {
          sendResponse({ cleared: true });
        });
        return true;

      case "RESOLVE_RECORDING_TITLE":
        chrome.tabs.get(message.tabId).then(async (tab) => {
          await _ensureCurrentContentScriptVersion(message.tabId);
          const title = await _resolveRecordingTitle(
            message.tabId,
            message.title,
            tab.title,
            tab.url,
          );
          sendResponse({ title });
        }).catch((error) => sendResponse({ error: error.message }));
        return true;

      case "PREPARE_RECORDING_SESSION":
        prepareRecordingSession(message).then(sendResponse).catch((error) => {
          sendResponse({ error: error.message });
        });
        return true;

      case "ABORT_PREPARED_SESSION":
        abortPreparedSession(message.sessionId).then(sendResponse).catch((error) => {
          sendResponse({ error: error.message });
        });
        return true;

      case "START_RECORDING":
        startRecording(
          message.tabId,
          message.title,
          message.streamId,
          message.contextHint,
          message.labels,
          message.languageSettings,
          message.sessionId,
        ).then(sendResponse);
        return true;

      case "STOP_RECORDING":
        stopRecording(message).then(sendResponse);
        return true;

      case "GET_MANUAL_STOP_PLAN":
        if (!state.isRecording) {
          sendResponse({ action: "none" });
          return false;
        }
        {
          const sessionId = state.currentSessionId;
          planManualStop(sessionId, state.currentTabId)
            .then(plan => sendResponse({ sessionId, ...plan }))
            .catch(() => sendResponse({ sessionId, action: "keep", reason: "manual_stop_unknown_progress" }));
        }
        return true;

      case "GET_SUBTITLES":
        {
          const sessionId = String(message.filename || "").replace(/\.srt$/i, "");
          serverFetch(`/api/subtitles/download/${encodeURIComponent(sessionId)}?language=${encodeURIComponent(message.language || "ja")}`)
          .then(r => {
            if (!r.ok) throw new Error(`서버 응답 오류 (${r.status})`);
            return r.text();
          })
          .then(text => {
            if (!text || text.length < 10) throw new Error("자막 내용이 비어있습니다");
            sendResponse({ content: text });
          })
          .catch(e => sendResponse({ error: e.message }));
        }
        return true;

      case "CHECK_AUTO_SUBTITLE":
        // iframe 안의 비디오가 재생 신호를 보내도 실제 영상 페이지인 탭 URL로 찾습니다.
        handleAutoSubtitle(
          sender.tab?.url || message.url,
          sender.tab?.id,
          message.title || sender.tab?.title || ""
        ).then(sendResponse);
        return true;

      case "VIDEO_ENDED":
        handleVideoEnded(message.duration, sender.tab?.id).then(sendResponse);
        return true;

      case "VIDEO_RESUMED":
        if (sender.tab?.id != null
            && Number(sender.tab.id) !== Number(state.currentTabId)) {
          sendResponse({ skipped: true, reason: "different_tab" });
          return true;
        }
        cancelPendingVideoEndFinalize("video_resumed");
        sendResponse({ status: "ok" });
        return true;

      case "VIDEO_RECORDING_STARTED":
        _persistRecordingSyncAnchor(message.anchor)
          .then(sendResponse)
          .catch(error => sendResponse({ error: error.message }));
        return true;

      case "FETCH_REALTIME_CC_SYNC_DATA":
        _fetchRealtimeCcSyncData(message, sender)
          .then(sendResponse, (error) => sendResponse({ ok: false, error: error?.message || String(error) }))
          .catch(() => {});
        return true;

      case "AD_STATE_CHANGED":
        // 프리롤 광고가 길어 한국어 CC 수집 재시도가 모두 소진됐을 수 있으므로, 광고가 끝나면 한 번 더 시도합니다.
        if (
          message.transition === "AD_EXITED"
          && state.isRecording
          && sender.tab?.id != null
          && Number(sender.tab.id) === Number(state.currentTabId)
        ) {
          _uploadRecordingReferenceCcInBackground(
            state.currentTabId,
            state.currentSessionId,
            state.currentUrl,
            { postAdRetry: true },
          ).catch(() => {});
        }
        handleAdStateChanged(message, sender.tab?.id)
          .then(sendResponse)
          .catch(error => sendResponse({ error: error.message }));
        return true;

      case "PREVIEW_LIVE_SUBTITLES":
        previewLiveSubtitles(message.tabId)
          .then(sendResponse)
          .catch(e => sendResponse({ error: e.message }));
        return true;

      case "START_LIVE_TRANSLATION":
        startLiveTranslation(message.tabId, {
          engine: message.engine || null,
          contextHint: message.contextHint || "",
          sourceLanguage: message.sourceLanguage || "",
          targetLanguage: message.targetLanguage || "",
        })
          .then(sendResponse)
          .catch(e => sendResponse({ error: e.message }));
        return true;

      case "STOP_LIVE_TRANSLATION":
        stopLiveTranslation(message.tabId);
        _sendMessageToMainFrame(message.tabId, { type: "HIDE_SUBTITLE" })
          .catch(() => {})
          .finally(() => sendResponse({ ok: true }));
        return true;

      case "GET_LIVE_TRANSLATION_STATE":
        sendResponse({ state: _publicLiveTranslationState(liveTranslations.get(message.tabId)) });
        return true;

      case "AUTO_LIVE_TRANSLATION":
        _handleAutoLiveTranslation(sender.tab?.id, message.service || "netflix", message.videoId || message.movieId)
          .then(sendResponse)
          .catch(e => sendResponse({ error: e.message }));
        return true;
    }
  }

  // Offscreen Document에서의 청크 인덱스 업데이트
  if (message?.type === "CHUNK_UPLOADED") {
    (async () => {
      if (
        !state.isRecording &&
        message.sessionId &&
        !_isFinalizing &&
        message.sessionId !== _lastClosedSessionId &&
        state.recordingError?.sessionId !== message.sessionId &&
        // 워커가 재시작되면 닫힌 세션 기록이 사라집니다. 늦게 온 알림이 끝난 녹음을
        // 되살리지 않도록 녹음기가 실제로 그 세션을 녹음 중일 때만 복원합니다.
        await _recorderConfirmsSession(message.sessionId)
      ) {
        console.warn(
          `[Jimaku] 활성 청크 업로드 감지(${message.sessionId}, #${message.chunkIndex}) → 녹음 상태 자동 복원`,
        );
        await _restoreRecordingStateFromRecorder(message.sessionId, message.chunkIndex);
      }
      if (!state.isRecording || message.sessionId !== state.currentSessionId) return;
      state.chunkIndex = message.chunkIndex + 1;
      if (state.chunkIndex === 1) {
        chrome.alarms.clear(FIRST_CHUNK_WATCHDOG_ALARM);
      }
      await chrome.storage.local.set({ jimakuState: state });
    })().catch(error => {
      console.warn("[Jimaku] 청크 업로드 상태 갱신 오류:", error);
    });
  }

  if (message?.type === "RECORDING_SILENCE_TAIL") {
    handleRecordingSilenceTail(message).catch(error => {
      console.error("[Jimaku] 지속 무음 종료 처리 오류:", error);
    });
  }

  if (message?.type === "CHUNK_UPLOAD_FAILED") {
    handleRecordingStorageFailure(message).catch(error => {
      console.error("[Jimaku] 녹음 저장 실패 처리 오류:", error);
    });
  }
  return false;
}

// ─── 넷플릭스·티빙·프라임 기존 자막 실시간 번역 ───

const LIVE_TRANSLATION_POLL_MS = 2000;
const LIVE_TRANSLATION_START_TIMEOUT_MS = 120000;
// 서버 재시작(수십 초) 동안은 연결 실패를 견디고, 다시 뜨면 저장된 번역부터 이어갑니다.
const LIVE_TRANSLATION_MAX_POLL_FAILURES = 30;
const LIVE_TRANSLATION_TARGET_LANGUAGE = "ja";
const LIVE_TRANSLATION_SOURCE_LANGUAGES = ["ko", "en", "ja", "zh"];
// 매니페스트마다 제공 형식이 달라 텍스트 형식을 선호 순서대로 고릅니다.
const NETFLIX_SUBTITLE_PROFILES = [
  ["webvtt-lssdh-ios8", "webvtt"],
  ["dfxp-ls-sdh", "ttml"],
  ["simplesdh", "ttml"],
  ["imsc1.1", "ttml"],
];
const NETFLIX_SUBTITLE_HOST_RE = /(^|\.)(nflxvideo\.net|nflxext\.com|nflximg\.net|netflix\.com)$/i;
const liveTranslations = new Map(); // tabId → 진행 상태

chrome.tabs.onRemoved.addListener((tabId) => stopLiveTranslation(tabId));

function _baseLanguage(code) {
  return String(code || "").toLowerCase().split(/[-_]/)[0];
}

const LIVE_SUBTITLE_SERVICES = {
  netflix: { name: "넷플릭스", url: (videoId) => `https://www.netflix.com/watch/${videoId}` },
  tving: { name: "티빙", url: (videoId) => `https://www.tving.com/player/${videoId}` },
  prime: { name: "프라임", url: (videoId) => `https://www.primevideo.com/detail/${videoId}` },
};

// 서비스별 번역 방향 기본값입니다. 팝업에서 원문·번역 언어를 고르면 이
// 기본값 대신 선택한 값이 쓰입니다. 백엔드는 ja/ko 목표를 범용으로 받으므로
// 새 조합이 생겨도 백엔드 변경은 필요 없습니다.
const LIVE_SERVICE_LANGUAGE_DEFAULTS = {
  netflix: { source: "ko", target: "ja" },
  tving: { source: "ko", target: "ja" },
  prime: { source: "ja", target: "ko" },
};
const LIVE_TARGET_OPTIONS = ["ja", "ko"];

function _liveDefaultTarget(service) {
  return (LIVE_SERVICE_LANGUAGE_DEFAULTS[service] || {}).target || LIVE_TRANSLATION_TARGET_LANGUAGE;
}

function _uniqueLanguages(codes) {
  const seen = [];
  for (const code of codes || []) {
    const language = _baseLanguage(code);
    if (LIVE_TRANSLATION_SOURCE_LANGUAGES.includes(language) && !seen.includes(language)) {
      seen.push(language);
    }
  }
  return seen;
}
// 티빙은 자막을 재생 구간마다 나눠 채울 수 있어, 큐가 이만큼 늘면 다시 보냅니다(번역한 줄은 서버가 이어 씀).
const TVING_CUE_GROWTH_RESEND = 20;
const TVING_DONE_RECHECK_MS = 10000;
const LANGUAGE_ALIASES = { kor: "ko", jpn: "ja", eng: "en", chi: "zh", zho: "zh" };

function _liveVideoFromUrl(rawUrl) {
  try {
    const url = new URL(rawUrl);
    if (/(^|\.)netflix\.com$/i.test(url.hostname)) {
      const videoId = url.pathname.match(/^\/watch\/(\d{1,20})/)?.[1];
      if (videoId) return { service: "netflix", videoId };
    }
    if (/(^|\.)tving\.com$/i.test(url.hostname)) {
      const videoId = url.pathname.match(/^\/player\/([A-Za-z0-9_-]{1,40})/)?.[1];
      if (videoId) return { service: "tving", videoId };
    }
    if (/(^|\.)primevideo\.com$/i.test(url.hostname)) {
      const videoId = url.pathname.match(/(?:^|\/)detail\/([A-Za-z0-9_-]{1,64})/)?.[1];
      if (videoId) return { service: "prime", videoId };
    }
  } catch (_error) {}
  return null;
}

function _normalizeLanguage(code) {
  const base = _baseLanguage(code);
  const language = LANGUAGE_ALIASES[base] || base;
  return LIVE_TRANSLATION_SOURCE_LANGUAGES.includes(language) ? language : "";
}

async function _collectTvingSubtitles(tabId) {
  let info = await _sendMessageToMainFrame(tabId, { type: "GET_TVING_SUBTITLES" }).catch(() => null);
  if (!info?.subtitles?.cueCount) {
    // 플레이어가 iframe 안에 있으면 영상이 있는 프레임이 답합니다.
    const framed = await chrome.tabs.sendMessage(tabId, { type: "GET_TVING_SUBTITLES", allFrames: true }).catch(() => null);
    if (framed?.subtitles?.cueCount) info = framed;
  }
  return info;
}

function _pickNetflixSourceTrack(entry, targetLanguage = "ja", preferredSource = "") {
  const tracks = (entry?.tracks || []).filter(
    (track) => !track.forced && track.downloads && Object.keys(track.downloads).length > 0,
  );
  const byLanguage = (language) => {
    const candidates = tracks.filter((track) => _baseLanguage(track.language) === language);
    return candidates.find((track) => !track.closedCaptions) || candidates[0] || null;
  };
  // 공식 목표어 자막이 있으면 번역하지 않고 그대로 씁니다.
  const official = byLanguage(targetLanguage);
  if (official) return official;
  if (preferredSource) {
    const preferred = byLanguage(preferredSource);
    if (preferred) return preferred;
  }
  for (const language of [_baseLanguage(entry?.nativeAudioLanguage), "ko", "en"]) {
    if (!LIVE_TRANSLATION_SOURCE_LANGUAGES.includes(language)) continue;
    const track = byLanguage(language);
    if (track) return track;
  }
  return null;
}

function _pickNetflixDownload(track) {
  for (const [profile, format] of NETFLIX_SUBTITLE_PROFILES) {
    const url = track?.downloads?.[profile];
    if (typeof url === "string") return { profile, format, url };
  }
  return null;
}

function _pickPrimeSourceTrack(entry, targetLanguage, preferredSource = "") {
  const tracks = (entry?.tracks || []).filter(
    (track) => typeof track?.url === "string"
      && ["ttml", "webvtt", "auto"].includes(track.format)
      && LIVE_TRANSLATION_SOURCE_LANGUAGES.includes(_baseLanguage(track.language)),
  );
  if (tracks.length === 0) return null;
  // 강제 내레이션보다 전체 대사를 우선합니다.
  const candidates = tracks.some((track) => !track.forced)
    ? tracks.filter((track) => !track.forced)
    : tracks;
  const byLanguage = (language) => candidates.find((track) => _baseLanguage(track.language) === language) || null;
  // 공식 목표어 자막이 있으면 번역하지 않고 그대로 씁니다.
  const official = byLanguage(targetLanguage);
  if (official) return official;
  if (preferredSource) {
    const preferred = byLanguage(preferredSource);
    if (preferred) return preferred;
  }
  const preferences = targetLanguage === "ko" ? ["ja", "en", "zh", "ko"] : ["ko", "en"];
  for (const language of preferences) {
    const track = byLanguage(language);
    if (track) return track;
  }
  return null;
}

function _isAllowedNetflixSubtitleUrl(rawUrl) {
  try {
    const url = new URL(rawUrl);
    return url.protocol === "https:" && NETFLIX_SUBTITLE_HOST_RE.test(url.hostname);
  } catch (_error) {
    return false;
  }
}

function _publicLiveTranslationState(entry) {
  if (!entry) return null;
  // timer 는 외부에 내보내지 않습니다.
  const publicState = { ...entry };
  delete publicState.timer;
  return publicState;
}

function _hasLiveTranslationForUrl(tabId, url) {
  const entry = liveTranslations.get(tabId);
  const target = _liveVideoFromUrl(url);
  return Boolean(
    entry && target && entry.status !== "error"
    && entry.service === target.service && entry.videoId === target.videoId,
  );
}

function stopLiveTranslation(tabId) {
  const entry = liveTranslations.get(tabId);
  if (entry?.timer) clearTimeout(entry.timer);
  liveTranslations.delete(tabId);
}

function _apiErrorMessage(data, response) {
  if (typeof data?.detail === "string") return data.detail;
  if (Array.isArray(data?.detail)) {
    return data.detail.map((item) => item?.msg || "").filter(Boolean).join(", ");
  }
  return `서버 응답 오류 (${response.status})`;
}

async function previewLiveSubtitles(tabId) {
  const tab = await chrome.tabs.get(tabId);
  const target = _liveVideoFromUrl(tab.url);
  if (!target) return { supported: false };
  if (target.service === "tving") {
    const subtitles = (await _collectTvingSubtitles(tabId))?.subtitles;
    if (!subtitles) return { supported: true, service: "tving", captured: false };
    if (!subtitles.cueCount) {
      return { supported: true, service: "tving", captured: true, available: false, trackLabel: subtitles.trackLabel };
    }
    const sourceLanguage = _normalizeLanguage(subtitles.language) || "ko";
    const suggestedTarget = _liveDefaultTarget("tving");
    return {
      supported: true,
      service: "tving",
      captured: true,
      available: true,
      trackLabel: subtitles.trackLabel,
      cueCount: subtitles.cueCount,
      sourceLanguage,
      targetLanguage: suggestedTarget,
      // 티빙은 플레이어가 내놓은 현재 트랙 하나만 고를 수 있습니다.
      sourceOptions: [sourceLanguage],
      suggestedSource: sourceLanguage,
      targetOptions: LIVE_TARGET_OPTIONS.slice(),
      suggestedTarget,
      official: sourceLanguage === suggestedTarget,
    };
  }
  if (target.service === "prime") {
    const primeInfo = await _sendMessageToMainFrame(tabId, { type: "GET_PRIME_SUBTITLE_TRACKS" });
    if (!primeInfo?.entry) return { supported: true, service: "prime", captured: false };
    const suggestedTarget = _liveDefaultTarget("prime");
    const track = _pickPrimeSourceTrack(primeInfo.entry, suggestedTarget);
    if (!track) {
      return { supported: true, service: "prime", captured: true, available: false };
    }
    const sourceLanguage = _baseLanguage(track.language);
    return {
      supported: true,
      service: "prime",
      captured: true,
      available: true,
      trackLabel: track.label,
      sourceLanguage,
      targetLanguage: suggestedTarget,
      sourceOptions: _uniqueLanguages((primeInfo.entry.tracks || []).map((item) => item.language)),
      suggestedSource: sourceLanguage,
      targetOptions: LIVE_TARGET_OPTIONS.slice(),
      suggestedTarget,
      official: sourceLanguage === suggestedTarget,
    };
  }
  const info = await _sendMessageToMainFrame(tabId, { type: "GET_NETFLIX_SUBTITLE_TRACKS" });
  if (!info?.entry) return { supported: true, service: "netflix", captured: false };
  const suggestedTarget = _liveDefaultTarget("netflix");
  const track = _pickNetflixSourceTrack(info.entry, suggestedTarget);
  if (!track) return { supported: true, service: "netflix", captured: true, available: false };
  const sourceLanguage = _baseLanguage(track.language);
  return {
    supported: true,
    service: "netflix",
    captured: true,
    available: true,
    trackLabel: track.label,
    sourceLanguage,
    targetLanguage: suggestedTarget,
    sourceOptions: _uniqueLanguages((info.entry.tracks || []).map((item) => item.language)),
    suggestedSource: sourceLanguage,
    targetOptions: LIVE_TARGET_OPTIONS.slice(),
    suggestedTarget,
    official: sourceLanguage === suggestedTarget,
  };
}

async function startLiveTranslation(tabId, { engine = null, auto = false, restarted = false, contextHint = "", sourceLanguage = "", targetLanguage = "" } = {}) {
  await _ensureCurrentContentScriptVersion(tabId);
  const tab = await chrome.tabs.get(tabId);
  const target = _liveVideoFromUrl(tab.url);
  if (!target) {
    return { error: "넷플릭스·티빙·프라임 재생 화면에서만 사용할 수 있습니다." };
  }
  if (auto) {
    const active = await _sendMessageToMainFrame(tabId, { type: "GET_ACTIVE_SUBTITLE_STATE" }).catch(() => null);
    if (active?.loaded) return { skipped: true, reason: "subtitle_loaded" };
  }

  const requestedTarget = LIVE_TARGET_OPTIONS.includes(targetLanguage)
    ? targetLanguage
    : _liveDefaultTarget(target.service);
  const preferredSource = LIVE_TRANSLATION_SOURCE_LANGUAGES.includes(_baseLanguage(sourceLanguage))
    ? _baseLanguage(sourceLanguage)
    : "";
  const source = target.service === "tving"
    ? await _collectTvingSource(tabId, preferredSource)
    : target.service === "prime"
      ? await _collectPrimeSource(tabId, requestedTarget, preferredSource)
      : await _collectNetflixSource(tabId, requestedTarget, preferredSource);
  if (source.error) return source;

  // 서버 작업이 시작된 뒤에 storage 오류로 끊기지 않도록 먼저 읽습니다.
  const stored = await chrome.storage.local.get("subtitleSettings");
  // 실시간 자막 번역은 로컬 TranslateGemma 12B만 사용합니다.
  const engineMode = "local";
  let response;
  try {
    response = await serverFetch(`/api/live-translation/start`, {
      method: "POST",
      // 자막 전체를 보내므로 기본 30초보다 길게 기다립니다.
      signal: AbortSignal.timeout(LIVE_TRANSLATION_START_TIMEOUT_MS),
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        service: target.service,
        video_id: target.videoId,
        title: source.title || "",
        source_language: source.sourceLanguage,
        target_language: requestedTarget,
        subtitle_format: source.format,
        subtitle_content: source.content,
        engine: engineMode,
        context_hint: contextHint,
        position_seconds: Number.isFinite(source.positionSeconds) ? source.positionSeconds : 0,
      }),
    });
  } catch (error) {
    if (error?.name === "TimeoutError" || error?.name === "AbortError") {
      return { error: "지마쿠 서버 응답이 늦습니다. 잠시 후 다시 시도해 주세요." };
    }
    // 원문 영어 오류("Failed to fetch")를 그대로 두면 원인을 알 수 없습니다.
    // 어느 주소로 붙으려 했는지 함께 남겨야 설정(서버 URL) 문제인지 바로 압니다.
    return { error: `지마쿠 서버(${API_BASE})에 연결할 수 없습니다. 설정 탭의 서버 URL을 확인해 주세요.` };
  }
  const data = await response.json().catch(() => ({}));
  console.info(
    `[Jimaku] ${LIVE_SUBTITLE_SERVICES[target.service].name} 자막 번역 요청: ${target.videoId}, 자막=${source.detail}, `
    + `엔진=${engineMode}, 위치=${Math.round(source.positionSeconds || 0)}s → ${response.status} ${data.status || data.detail || ""}`,
  );
  if (!response.ok) {
    return { error: _apiErrorMessage(data, response) };
  }

  _refreshRecordingTitleFromLive(tabId, target, source.title || data.title || "");
  stopLiveTranslation(tabId);
  const entry = {
    tabId,
    jobId: data.job_id || null,
    service: target.service,
    videoId: target.videoId,
    title: source.title || data.title || "",
    subtitleKey: `live:${target.service}:${target.videoId}:${source.sourceLanguage}:${requestedTarget}`,
    engine: engineMode,
    contextHint,
    sourceLanguage: source.sourceLanguage,
    targetLanguage: requestedTarget,
    trackLabel: source.trackLabel,
    cueCount: source.cueCount || 0,
    passthrough: data.passthrough === true,
    revision: -1,
    status: data.status,
    detail: "",
    progress: 0,
    translated: 0,
    total: 0,
    usage: null,
    error: null,
    sessionId: "",
    pollFailures: 0,
    restarted,
    timer: null,
    sourceSrt: typeof data.source_content === "string" ? data.source_content : "",
    showDualSource: target.service === "prime"
      && Boolean(stored.subtitleSettings?.showDualSubtitles),
  };
  liveTranslations.set(tabId, entry);
  await _applyLiveTranslationPayload(entry, data, stored.subtitleSettings);
  if (liveTranslations.get(tabId) === entry && !["done", "error"].includes(entry.status)) {
    _scheduleLiveTranslationPoll(tabId);
  } else if (liveTranslations.get(tabId) === entry && entry.service === "tving" && entry.status === "done") {
    _scheduleLiveTranslationPoll(tabId, TVING_DONE_RECHECK_MS);
  }
  return {
    ok: true,
    state: _publicLiveTranslationState(entry),
    // API를 요청했는데 쓸 수 없어 로컬로 폴백됐을 때만 true 입니다.
    engineFallback: data.engine_fallback === true,
  };
}

async function _collectNetflixSource(tabId, targetLanguage = "ja", preferredSource = "") {
  const info = await _sendMessageToMainFrame(tabId, { type: "GET_NETFLIX_SUBTITLE_TRACKS" });
  if (!info?.entry) {
    return { code: "track_info_unavailable", error: "넷플릭스 자막 정보를 아직 받지 못했습니다. 영상 탭을 새로고침해 재생한 뒤 다시 시도해 주세요." };
  }
  const track = _pickNetflixSourceTrack(info.entry, targetLanguage, preferredSource);
  if (!track) {
    return { code: "track_unavailable", error: "번역할 수 있는 텍스트 자막이 없습니다. 녹음으로 자막을 만들어 주세요." };
  }
  const download = _pickNetflixDownload(track);
  if (!download || !_isAllowedNetflixSubtitleUrl(download.url)) {
    return { code: "download_unavailable", error: "넷플릭스 자막 파일 주소를 확인하지 못했습니다." };
  }
  const subtitleResponse = await fetch(download.url, { credentials: "omit" });
  if (!subtitleResponse.ok) {
    return { code: "download_failed", error: `넷플릭스 자막 파일을 받지 못했습니다 (${subtitleResponse.status}). 영상 탭을 새로고침해 주세요.` };
  }
  return {
    title: info.title,
    positionSeconds: info.positionSeconds,
    trackLabel: track.label,
    sourceLanguage: _baseLanguage(track.language),
    format: download.format,
    content: await subtitleResponse.text(),
    detail: `${track.label}(${download.profile})`,
  };
}

async function _collectTvingSource(tabId, preferredSource = "") {
  const info = await _collectTvingSubtitles(tabId);
  const subtitles = info?.subtitles;
  if (!subtitles) {
    return { error: "티빙 자막 트랙을 찾지 못했습니다. 영상을 재생하고 플레이어의 자막(CC)을 한 번 켠 뒤 다시 시도해 주세요." };
  }
  if (!subtitles.cueCount) {
    return { error: "티빙 자막이 아직 비어 있습니다. 영상을 조금 재생한 뒤 다시 시도해 주세요." };
  }
  const sourceLanguage = _normalizeLanguage(subtitles.language) || "ko";
  if (preferredSource && preferredSource !== sourceLanguage) {
    return { error: "티빙에서 해당 언어 자막을 찾지 못했습니다. 플레이어 자막을 해당 언어로 켜고 다시 시도해 주세요." };
  }
  return {
    title: info.title,
    positionSeconds: info.positionSeconds,
    trackLabel: subtitles.trackLabel,
    sourceLanguage,
    format: "webvtt",
    content: subtitles.vttContent,
    cueCount: subtitles.cueCount,
    detail: `${subtitles.trackLabel}(${subtitles.cueCount}줄)`,
  };
}

async function _collectPrimeSource(tabId, targetLanguage = "ko", preferredSource = "") {
  const info = await _sendMessageToMainFrame(tabId, { type: "GET_PRIME_SUBTITLE_TRACKS" });
  if (!info?.entry) {
    return { error: "프라임 자막 정보를 아직 받지 못했습니다. 영상 탭을 새로고침해 재생한 뒤 다시 시도해 주세요." };
  }
  const track = _pickPrimeSourceTrack(info.entry, targetLanguage, preferredSource);
  if (!track) {
    return { error: "번역할 수 있는 텍스트 자막이 없습니다. 녹음으로 자막을 만들어 주세요." };
  }
  // 서명된 자막 주소는 페이지 컨텍스트에서 직접 받습니다. 서비스 워커가 임의 URL을
  // 가져오지 않게 하기 위해서입니다.
  const downloaded = await _sendMessageToMainFrame(tabId, {
    type: "FETCH_PRIME_SUBTITLE",
    url: track.url,
    language: track.language,
  });
  if (!downloaded?.ok || typeof downloaded.content !== "string" || !downloaded.content.trim()) {
    return { error: downloaded?.error || "프라임 자막 파일을 받지 못했습니다. 영상 탭을 새로고침해 주세요." };
  }
  if (downloaded.content.length > 8 * 1024 * 1024) {
    return { error: "자막 파일이 너무 큽니다." };
  }
  return {
    title: info.title,
    positionSeconds: info.positionSeconds,
    trackLabel: track.label,
    sourceLanguage: _baseLanguage(track.language),
    format: track.format,
    content: downloaded.content,
    detail: `${track.label}(프라임)`,
  };
}

async function _applyLiveTranslationPayload(entry, data, subtitleSettings = undefined) {
  Object.assign(entry, {
    engine: data.engine ?? entry.engine,
    status: data.status || entry.status,
    detail: data.detail || "",
    progress: Number(data.progress) || 0,
    translated: Number(data.translated) || 0,
    total: Number(data.total) || entry.total,
    usage: data.usage || entry.usage,
    error: data.error || null,
    sessionId: data.session_id || entry.sessionId,
  });
  if (typeof data.content !== "string" || !data.content.trim() || data.revision === entry.revision) {
    return;
  }

  const initial = entry.revision === -1;
  let settings = subtitleSettings;
  if (initial && !settings) {
    settings = (await chrome.storage.local.get("subtitleSettings")).subtitleSettings;
  }
  // 기다리는 동안 새 START가 맵을 교체했으면 낡은 전송을 중단합니다.
  if (liveTranslations.get(entry.tabId) !== entry) return;
  const message = {
    type: "LIVE_TRANSLATION_UPDATE",
    content: data.content,
    settings,
    subtitleKey: entry.subtitleKey,
    initial,
    final: data.status === "done",
    title: entry.title,
    sessionId: entry.sessionId || "",
    language: entry.targetLanguage || "",
    subtitleMeta: {
      title: entry.title || "",
      sessionId: entry.sessionId || "",
      filename: entry.sessionId ? `${entry.sessionId}.srt` : "",
      language: entry.targetLanguage || "",
      source: "live_translation",
      url: LIVE_SUBTITLE_SERVICES[entry.service].url(entry.videoId),
    },
  };
  // 원문은 첫 갱신 때만 보냅니다. 이후 갱신은 content 스크립트가 유지합니다.
  if (initial && entry.showDualSource && entry.sourceSrt) {
    message.dualContent = entry.sourceSrt;
  }
  const result = await _sendMessageToMainFrame(entry.tabId, message);
  // 전송 중에 교체됐으면 낡은 revision 기록·저장을 중단합니다.
  if (liveTranslations.get(entry.tabId) !== entry) return;
  if (result?.status === "replaced") {
    stopLiveTranslation(entry.tabId);
    return;
  }
  if (result?.status !== "ok") return;

  entry.revision = data.revision;
  if (initial || data.status === "done") {
    await _storeActiveSubtitleForTab(entry.tabId, {
      title: entry.title,
      source: "live_translation",
      language: entry.targetLanguage,
      sessionId: entry.sessionId || "",
      filename: entry.sessionId ? `${entry.sessionId}.srt` : "",
      subtitleKey: entry.subtitleKey,
      url: LIVE_SUBTITLE_SERVICES[entry.service].url(entry.videoId),
      tabId: entry.tabId,
      selectionMode: "live",
      loadedAt: Date.now(),
    });
  }
}

function _scheduleLiveTranslationPoll(tabId, delayMs = LIVE_TRANSLATION_POLL_MS) {
  const entry = liveTranslations.get(tabId);
  if (!entry) return;
  clearTimeout(entry.timer);
  entry.timer = setTimeout(() => {
    _pollLiveTranslation(tabId).catch((error) => {
      console.warn("[Jimaku] 자막 번역 상태 확인 실패:", error.message);
      const current = liveTranslations.get(tabId);
      if (current !== entry) return;
      current.pollFailures += 1;
      if (current.pollFailures >= LIVE_TRANSLATION_MAX_POLL_FAILURES) {
        current.status = "error";
        current.error = `지마쿠 서버와 연결이 끊겼습니다: ${error.message}`;
        current.timer = null;
        return;
      }
      _scheduleLiveTranslationPoll(tabId);
    });
  }, delayMs);
}

function _restartLiveTranslation(entry, restarted = entry.restarted) {
  return startLiveTranslation(entry.tabId, {
    engine: entry.engine,
    restarted,
    contextHint: entry.contextHint,
    sourceLanguage: entry.sourceLanguage,
    targetLanguage: entry.targetLanguage,
  });
}

async function _pollLiveTranslation(tabId) {
  const entry = liveTranslations.get(tabId);
  if (!entry) return;

  let playback;
  try {
    playback = await chrome.tabs.sendMessage(tabId, { type: "GET_PLAYBACK_POSITION" }, { frameId: 0 });
  } catch (_error) {
    if (liveTranslations.get(tabId) !== entry) return;
    stopLiveTranslation(tabId);
    return;
  }
  if (liveTranslations.get(tabId) !== entry) return;
  if (playback?.videoId !== entry.videoId) {
    // 다음 회차로 넘어갔습니다. 자동 번역이 켜져 있으면 content script가 새로 요청합니다.
    stopLiveTranslation(tabId);
    return;
  }
  const cueGrowth = Number(playback.subtitleCueCount) - entry.cueCount;
  if (entry.service === "tving" && cueGrowth >= (entry.status === "done" ? 1 : TVING_CUE_GROWTH_RESEND)) {
    // 재생하면서 자막이 더 채워졌습니다. 서버가 이미 번역한 줄은 이어 쓰고 새 줄만 번역합니다.
    const result = await _restartLiveTranslation(entry);
    if (result?.error) throw new Error(result.error);
    return;
  }
  if (!entry.jobId) {
    if (entry.service === "tving" && entry.status === "done") {
      _scheduleLiveTranslationPoll(tabId, TVING_DONE_RECHECK_MS);
    }
    return;
  }

  const params = new URLSearchParams({ since_revision: String(entry.revision) });
  if (Number.isFinite(playback?.positionSeconds)) {
    params.set("position", String(playback.positionSeconds));
  }
  const response = await serverFetch(
    `/api/live-translation/${encodeURIComponent(entry.jobId)}?${params}`,
  );
  if (liveTranslations.get(tabId) !== entry) return;
  if (response.status === 404 && !entry.restarted) {
    // 서버가 재시작되면 저장해 둔 번역 줄부터 이어서 다시 시작합니다.
    const result = await _restartLiveTranslation(entry, true);
    if (result?.error) {
      entry.status = "error";
      entry.error = result.error;
    }
    return;
  }
  if (!response.ok) {
    throw new Error(`서버 응답 오류 (${response.status})`);
  }
  const data = await response.json();
  if (liveTranslations.get(tabId) !== entry) return;
  entry.pollFailures = 0;
  await _applyLiveTranslationPayload(entry, data);
  if (liveTranslations.get(tabId) !== entry) return;
  if (entry.service === "tving" && entry.status === "done") {
    // 완성 뒤에도 자막 큐가 늘어나는지 가끔 확인합니다.
    _scheduleLiveTranslationPoll(tabId, TVING_DONE_RECHECK_MS);
    return;
  }
  if (["done", "error", "stopped"].includes(entry.status)) {
    entry.timer = null;
    return;
  }
  _scheduleLiveTranslationPoll(tabId);
}

const _activeReferenceCcUploads = new Set();

async function _uploadRecordingReferenceCcInBackground(tabId, sessionId, rawUrl, { postAdRetry = false } = {}) {
  const target = _liveVideoFromUrl(rawUrl);
  if (!tabId || !sessionId || !target || !["netflix", "tving"].includes(target.service)) {
    return;
  }
  if (!state.isRecording || state.currentSessionId !== sessionId || state._referenceCcUploaded
      || _activeReferenceCcUploads.has(sessionId)
      || (postAdRetry && state._referenceCcPostAdRetryAttempted)) return;

  _activeReferenceCcUploads.add(sessionId);
  try {
    if (postAdRetry) {
      state._referenceCcPostAdRetryAttempted = true;
      await chrome.storage.local.set({ jimakuState: state }).catch(() => {});
    }
    await _runReferenceCcUpload(tabId, sessionId, target);
  } finally {
    _activeReferenceCcUploads.delete(sessionId);
  }
}

async function _runReferenceCcUpload(tabId, sessionId, target) {
  // 프리롤 광고(약 35~45초)가 끝나 본편 매니페스트가 올 때까지 기다릴 수 있도록 30초·45초 재시도를 더합니다.
  const delaysMs = [2500, 6000, 12000, 20000, 30000, 45000];
  let failure = "track_unavailable";
  const sameRecording = () => state.isRecording && state.currentSessionId === sessionId;
  for (const delayMs of delaysMs) {
    await new Promise(resolve => setTimeout(resolve, delayMs));
    if (!sameRecording()) return;
    failure = "collection_failed";
    try {
      const source = target.service === "tving"
        ? await _collectTvingSource(tabId, "ko")
        : await _collectNetflixSource(tabId, "ko", "ko");
      if (!sameRecording()) return;
      if (!source?.content || source.error || source.sourceLanguage !== "ko") {
        failure = source?.code || "track_unavailable";
        continue;
      }
      failure = "save_failed";
      const response = await serverFetch("/api/recording/reference-cc", {
        method: "POST",
        signal: AbortSignal.timeout(RECORDING_CONTROL_TIMEOUT_MS),
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          session_id: sessionId,
          subtitle_format: source.format || "webvtt",
          subtitle_content: source.content,
        }),
      });
      if (!sameRecording()) return;
      if (response.ok) {
        console.info(`[Jimaku] 녹음 세션(${sessionId})용 한국어 가이드 자막(CC) 저장 완료`);
        state._referenceCcUploaded = true;
        await chrome.storage.local.set({ jimakuState: state }).catch(() => {});
        return;
      }
    } catch {
      // 현재 단계의 사유를 보존하고 다음 수집을 기다립니다.
    }
  }
  if (!sameRecording()) return;
  console.warn(`[Jimaku] 녹음 세션(${sessionId})용 한국어 가이드 자막(CC) 수집 실패: ${failure}`);
  try {
    await serverFetch(`/api/recording/${sessionId}/runtime-state`, {
      method: "PATCH",
      signal: AbortSignal.timeout(RECORDING_CONTROL_TIMEOUT_MS),
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ reference_cc_failure: failure }),
    });
  } catch {
    // 서버에 진단을 보낼 수 없어도 녹음은 계속합니다.
  }
}

async function _handleAutoLiveTranslation(tabId, service, videoId) {
  if (!tabId) return { skipped: true, reason: "no_tab" };
  const { liveTranslateAuto, liveTranslatePrefs } = await chrome.storage.local.get([
    "liveTranslateAuto",
    "liveTranslatePrefs",
  ]);
  if (liveTranslateAuto !== true) return { skipped: true, reason: "disabled" };

  // 페이지 로드 직후 자동 자막이 이미 불러왔다면 같은 자막을 다시 받아 토스트·시청 기록을 되풀이하지 않습니다.
  const active = await _sendMessageToMainFrame(tabId, { type: "GET_ACTIVE_SUBTITLE_STATE" }).catch(() => null);
  if (active?.loaded) return { skipped: true, reason: "subtitle_loaded" };

  // 우선순위 1순위: 해당 영상에 완성된 자막이 이미 존재하면 실시간 번역 대신 완성 자막을 불러옵니다.
  try {
    const tab = await chrome.tabs.get(tabId);
    if (tab?.url) {
      const autoSubResult = await handleAutoSubtitle(tab.url, tabId, tab.title || "");
      if (autoSubResult?.found && ! _isLiveCacheSessionId(autoSubResult.sessionId)) {
        return {
          skipped: true,
          reason: "recorded_subtitle_loaded",
          title: autoSubResult.title || "",
          sessionId: autoSubResult.sessionId || "",
        };
      }
    }
  } catch (_error) {}

  const existing = liveTranslations.get(tabId);
  if (existing && existing.service === service && existing.videoId === String(videoId) && existing.status !== "error") {
    return { skipped: true, reason: "running" };
  }
  // 팝업에서 고른 OTT별 원문·번역 언어를 다음 회차 자동 번역에도 그대로 씁니다.
  const prefs = (liveTranslatePrefs || {})[service] || {};
  return startLiveTranslation(tabId, {
    auto: true,
    sourceLanguage: prefs.source || "",
    targetLanguage: prefs.target || "",
  });
}

// ─── URL 기반 자막 자동 로드 ───

/**
 * 녹음 상태가 stuck 되면 자막 자동 로드가 조용히 꺼집니다. 사용자에게는
 * "자막이 없다" 로만 보입니다. 서버를 확인해 실제 녹음 중일 때만 true 를
 * 돌려주고, 아니라면 상태를 비웁니다.
 *
 * 반환값:
 *   "recording" — 실제로 녹음 중이라 자막 로드를 보류해야 함
 *   "cleared"   — 낡은 상태였음. 상태를 비웠으므로 자막을 불러와도 됨
 *   "unknown"   — 서버를 못 물어 판단하지 않음. 보류가 안전
 */
async function reconcileRecordingStateWithServer() {
  if (typeof _isFinalizing !== "undefined" && _isFinalizing) {
    return "recording";
  }
  const sessionId = state.currentSessionId;
  if (!sessionId) {
    await clearRecordingState();
    return "cleared";
  }
  try {
    const response = await serverFetch(
      `/api/status/${encodeURIComponent(sessionId)}`,
      { signal: AbortSignal.timeout(8000) },
    );
    if (response.status === 404) {
      // 세션이 없으면 녹음도 없는 것입니다.
      await clearRecordingState();
      return "cleared";
    }
    if (!response.ok) {
      // 5xx 와 429 는 서버가 잠시 아픈 것이지 세션이 없다는 뜻이 아닙니다.
      console.warn(`[Jimaku] 녹음 상태 확인 응답 ${response.status}, 상태를 유지합니다.`);
      return "unknown";
    }
    const data = await response.json();
    const status = String(data?.status || "");
    if (["recording", "ready", "processing"].includes(status)) {
      return "recording";
    }
    console.warn(
      `[Jimaku] 서버상 세션 ${sessionId} 상태가 ${status || "unknown"} 이므로 ` +
      "녹음 상태를 해제합니다."
    );
    await clearRecordingState();
    return "cleared";
  } catch (error) {
    // 서버를 못 물으면 판단하지 않습니다. 실제로 녹음 중일 수 있습니다.
    console.warn("[Jimaku] 녹음 상태 확인 실패, 자동 로드를 보류합니다:", error.message);
    return "unknown";
  }
}

function _subtitleCandidateRecency(candidate) {
  const timestamps = [
    candidate?.updatedAt,
    candidate?.createdAt,
    candidate?.artifactMtime,
  ]
    .map((value) => Date.parse(value || ""))
    .filter((timestamp) => Number.isFinite(timestamp));
  if (timestamps.length > 0) return Math.max(...timestamps);

  const sessionMatch = String(candidate?.sessionId || "")
    .match(/^(\d{4})(\d{2})(\d{2})_(\d{2})(\d{2})(\d{2})/);
  if (sessionMatch) {
    const [, year, month, day, hour, minute, second] = sessionMatch;
    return Date.UTC(
      Number(year),
      Number(month) - 1,
      Number(day),
      Number(hour),
      Number(minute),
      Number(second),
    );
  }
  return 0;
}

async function _hydrateGDriveFromBackendIfUnset() {
  const stored = await chrome.storage.local.get([
    "gdriveConnected",
    "gdriveMetadataUrl",
    "gdriveFolderId",
  ]);
  // 사용자가 명시적으로 연결 해제(false)했거나 이미 연결된 경우 건드리지 않습니다.
  if (stored.gdriveConnected !== undefined) {
    return stored;
  }
  try {
    const cfgResp = await serverFetch("/api/config", { cache: "no-store" });
    if (!cfgResp.ok) return stored;
    const cfg = await cfgResp.json();
    const folderId = String(cfg?.gdrive_folder_id || "").trim();
    if (!cfg?.gdrive_enabled || !folderId) return stored;

    let metadataUrl = "";
    try {
      const metaResp = await serverFetch(
        `/api/gdrive/metadata-url?folder_id=${encodeURIComponent(folderId)}`,
        { cache: "no-store" },
      );
      if (metaResp.ok) {
        const metaData = await metaResp.json();
        metadataUrl = String(metaData?.url || "").trim();
      }
    } catch {
      // metadata-url 실패 시 폴더 ID만 우선 저장
    }
    const hydrated = {
      gdriveConnected: true,
      gdriveFolderId: folderId,
      gdriveInputUrl: `https://drive.google.com/drive/folders/${folderId}`,
      gdriveMetadataUrl: metadataUrl,
    };
    await chrome.storage.local.set(hydrated);
    console.log(`[Jimaku] 백엔드 설정에서 Google Drive 폴더 자동 연결: ${folderId}`);
    return hydrated;
  } catch {
    return stored;
  }
}

function _isLiveCacheSessionId(sessionId) {
  const sid = String(sessionId || "");
  return sid.startsWith("live_") || sid.endsWith("_subtitles");
}

function _isNewerSubtitleCandidate(candidate, baseline) {
  if (!baseline) return true;
  const candidateRecorded = !_isLiveCacheSessionId(candidate?.sessionId);
  const baselineRecorded = !_isLiveCacheSessionId(baseline?.sessionId);
  if (candidateRecorded !== baselineRecorded) return candidateRecorded;
  const candidateAffinity = candidate?.titleAffinity || 0;
  const baselineAffinity = baseline?.titleAffinity || 0;
  if (candidateAffinity !== baselineAffinity) return candidateAffinity > baselineAffinity;
  const candidateTime = _subtitleCandidateRecency(candidate);
  const baselineTime = _subtitleCandidateRecency(baseline);
  if (candidateTime !== baselineTime) return candidateTime > baselineTime;
  return String(candidate?.sessionId || "") > String(baseline?.sessionId || "");
}

async function handleAutoSubtitle(url, tabId, titleHint = "") {
  // 녹음 중이면 자동 로드 비활성화. 다만 확장 프로그램 쪽 상태가 오래된
  // 채 남으면 자막이 영영 나오지 않습니다(원인: finalize 직후 워커 종료 등).
  // 서버에 실제로 녹음이 있는지 확인해 상태를 교정합니다.
  if (state.isRecording) {
    const verdict = await reconcileRecordingStateWithServer();
    if (verdict !== "cleared") {
      return { skipped: true, reason: "recording" };
    }
    console.warn(
      "[Jimaku] 확장 프로그램에만 남아 있던 낡은 녹음 상태를 해제했습니다. 자막을 불러옵니다."
    );
  }

  // 자동 로드 설정 확인
  const storage = await chrome.storage.local.get([
    "autoSubtitle",
    "selectiveLanguageSettings",
  ]);
  if (storage.autoSubtitle === false) {
    return { skipped: true, reason: "disabled" };
  }

  if (!url || !tabId) {
    return { skipped: true, reason: "no_url" };
  }
  if (!/^https?:\/\//i.test(String(url))) {
    return { skipped: true, reason: "unsupported_url" };
  }
  if (isNonPlaybackNavigationUrl(url)) {
    return { skipped: true, reason: "non_playback_url" };
  }
  if (_hasLiveTranslationForUrl(tabId, url)) {
    return { skipped: true, reason: "live_translation" };
  }
  const autoLanguage = storage.selectiveLanguageSettings?.enabled === true
    ? (storage.selectiveLanguageSettings.outputLanguage || "ja")
    : "ja";

  // 탭 타이틀 보강
  let activeTitle = titleHint;
  if (!activeTitle) {
    try {
      const currentTab = await chrome.tabs.get(tabId);
      activeTitle = currentTab?.title || "";
    } catch {}
  }

  // 자막 설정 불러오기
  const settingsStorage = await chrome.storage.local.get("subtitleSettings");
  const subtitleSettings = settingsStorage.subtitleSettings || {
    fontSize: 24,
    bgOpacity: 70,
    position: "bottom",
    showDualSubtitles: false,
  };

  // 로컬과 Google Drive 후보를 모두 확인한 뒤 가장 최근 완성본을 선택합니다.
  let localCandidate = null;
  let cloudCandidate = null;
  let cloudMetadata = null;
  let content = null;
  let subtitleMeta = null;

  try {
    const encodedUrl = encodeURIComponent(url);
    const encodedTitle = encodeURIComponent(activeTitle);
    const response = await serverFetch(`/api/subtitles/by-url?url=${encodedUrl}&title=${encodedTitle}&language=${encodeURIComponent(autoLanguage)}`);
    if (response.ok) {
      const localContent = await response.text();
      let title = response.headers.get("X-Subtitle-Title") || "";
      const encodedTitleHdr = response.headers.get("X-Subtitle-Title-Encoded") || "";
      if (encodedTitleHdr) {
        try {
          title = decodeURIComponent(encodedTitleHdr);
        } catch (e) {
          console.warn("[Jimaku] 인코딩된 자막 제목 복원 실패:", e.message);
        }
      }
      localCandidate = {
        title,
        titleAffinity: JimakuGDrive.titleAffinity(activeTitle, { title }),
        filename: response.headers.get("X-Subtitle-Filename") || "",
        sessionId: response.headers.get("X-Subtitle-Session-Id") || "",
        source: "local",
        language: autoLanguage,
        syncOffsetSeconds: (() => {
          const raw = response.headers.get("X-Subtitle-Sync-Offset");
          return raw !== null && raw !== "" && Number.isFinite(Number(raw))
            ? Number(raw)
            : null;
        })(),
        createdAt: response.headers.get("X-Subtitle-Created-At") || "",
        updatedAt: response.headers.get("X-Subtitle-Updated-At") || "",
        artifactMtime: response.headers.get("X-Subtitle-Artifact-Mtime") || "",
        content: localContent,
      };
    }
  } catch {
    // 서버 연결 실패 — GDrive fallback 시도
  }

  try {
    const gdriveStorage = await _hydrateGDriveFromBackendIfUnset();
    if (gdriveStorage.gdriveConnected && gdriveStorage.gdriveMetadataUrl) {
      cloudMetadata = await jimakuGDrive.fetchMetadata(gdriveStorage.gdriveMetadataUrl);
      const match = jimakuGDrive.findSubtitleByUrl(cloudMetadata, url, autoLanguage, activeTitle);
      if (match) {
        let srtFilename = match.filename || `${match.sessionId}.srt`;
        if (srtFilename && !srtFilename.endsWith(".srt")) {
          srtFilename = srtFilename.replace(/\.[^.]+$/, "") + ".srt";
        }
        cloudCandidate = {
          title: match.title || "",
          titleAffinity: match.titleAffinity || 0,
          filename: srtFilename,
          sessionId: match.sessionId || "",
          source: "gdrive",
          language: autoLanguage,
          syncOffsetSeconds: match.subtitleSyncOffsetSeconds ?? null,
          createdAt: match.createdAt || "",
          updatedAt: match.updatedAt || "",
          artifactMtime: match.updatedAt || match.createdAt || "",
          downloadUrl: match.downloadUrl,
        };
      }
    }
  } catch (e) {
    console.warn("[Jimaku] GDrive 자동 자막 검색 실패:", e.message);
  }

  if (cloudCandidate && _isNewerSubtitleCandidate(cloudCandidate, localCandidate)) {
    try {
      content = await jimakuGDrive.downloadSubtitle(cloudCandidate.downloadUrl);
      subtitleMeta = cloudCandidate;
      console.log(`[Jimaku] 최신 GDrive 자막 자동 로드: ${cloudCandidate.title || cloudCandidate.sessionId}`);
    } catch (e) {
      console.warn("[Jimaku] 최신 GDrive 자막 다운로드 실패, 로컬 후보로 대체:", e.message);
    }
  }

  if (!content && localCandidate) {
    content = localCandidate.content;
    subtitleMeta = localCandidate;
  }

  if (!content && cloudCandidate) {
    try {
      content = await jimakuGDrive.downloadSubtitle(cloudCandidate.downloadUrl);
      subtitleMeta = cloudCandidate;
    } catch (e) {
      console.warn("[Jimaku] GDrive 자막 다운로드 실패:", e.message);
    }
  }

  if (!content) {
    return { found: false };
  }

  if (subtitleMeta?.syncOffsetSeconds == null) {
    const srtMeta = JimakuGDrive.parseSrtMeta(content);
    const rawOffset = srtMeta?.subtitle_sync_offset_seconds;
    if (rawOffset != null && Number.isFinite(Number(rawOffset))) {
      subtitleMeta.syncOffsetSeconds = Number(rawOffset);
    }
  }

  // 활성 자막 식별 키. 실제 로드 성공 후에만 활성 상태로 저장합니다.
  const subtitleKey = JimakuGDrive.buildSubtitlePreferenceKey({
    url,
    language: subtitleMeta?.language || "ja",
    sessionId: subtitleMeta?.sessionId || "",
    filename: subtitleMeta?.filename || "",
    source: subtitleMeta?.source || "",
  });
  // 동시 자막(dualContent) 자동 로드
  let dualContent = null;
  if (
    subtitleSettings.showDualSubtitles
    && subtitleMeta?.filename
    && ["ja", "ko"].includes(subtitleMeta.language)
  ) {
    try {
      const dualLang = subtitleMeta.language === "ja" ? "ko" : "ja";
      if (subtitleMeta.source === "local") {
        const dualResp = await serverFetch(`/api/subtitles/${dualLang}/${encodeURIComponent(subtitleMeta.filename)}`);
        if (dualResp.ok) {
          dualContent = await dualResp.text();
        }
      } else if (subtitleMeta.source === "gdrive") {
        if (cloudMetadata) {
          const match = jimakuGDrive.findSubtitleByUrl(
            cloudMetadata,
            url,
            dualLang,
            subtitleMeta.title || "",
          );
          if (match) {
            dualContent = await jimakuGDrive.downloadSubtitle(match.downloadUrl);
          }
        }
      }
    } catch (e) {
      console.warn("[Jimaku] 자동 자막 이중 자막 로드 실패:", e.message);
    }
  }

  // Content Script에 자막 전송 (제목 포함)
  // 조회·다운로드가 끝나기 전에 사용자가 다음 회차로 이동했으면 이전 자막을
  // 새 페이지에 올리지 않습니다.
  const latestTab = await chrome.tabs.get(tabId).catch(() => null);
  if (!latestTab
      || JimakuGDrive.normalizeUrl(latestTab.url || "") !== JimakuGDrive.normalizeUrl(url)) {
    return { found: false, reason: "navigated" };
  }
  try {
    const loadResult = await _sendMessageToMainFrame(tabId, {
      type: "AUTO_LOAD_SUBTITLE",
      content,
      dualContent,
      settings: subtitleSettings,
      title: subtitleMeta?.title || "",
      syncOffsetSeconds: subtitleMeta?.syncOffsetSeconds ?? null,
      subtitleKey,
      legacySubtitleKey: subtitleMeta?.filename || "",
      subtitleMeta: subtitleMeta ? {
        title: subtitleMeta.title || "",
        sessionId: subtitleMeta.sessionId || "",
        filename: subtitleMeta.filename || "",
        language: subtitleMeta.language || "ja",
        source: subtitleMeta.source || "",
        url,
      } : null,
    });
    if (loadResult?.status !== "ok") {
      return { found: false, error: loadResult?.status || "load_failed" };
    }
    if (subtitleMeta) {
      await _storeActiveSubtitleForTab(tabId, {
        ...subtitleMeta,
        subtitleKey,
        url,
        tabId,
        selectionMode: "auto",
        loadedAt: Date.now(),
      });
    }
  } catch (error) {
    console.warn("[Jimaku] 자동 자막 적용 실패:", error.message);
    return { found: false, error: error.message };
  }

  return {
    found: true,
    title: subtitleMeta?.title,
    sessionId: subtitleMeta?.sessionId || "",
  };
}

// ─── 데스크톱 알림 (녹음 실패 · 자막 완성) ───

const PIPELINE_WATCH_ALARM = "pipelineWatch";
const PIPELINE_WATCH_STORAGE_KEY = "jimakuPipelineWatch";
const PIPELINE_WATCH_MAX_AGE_MS = 24 * 60 * 60 * 1000;
const PIPELINE_WATCH_DONE_STATUSES = new Set(["done", "done_ko_only"]);
// 자동 자막이 꺼진 장비의 ready처럼 더 진행되지 않는 상태는 알림 없이 감시를 끝냅니다.
const PIPELINE_WATCH_IDLE_STATUSES = new Set(["ready", "unknown", "canceled"]);

function _showNotification(notificationId, title, message) {
  if (!chrome.notifications?.create) return;
  chrome.notifications.create(
    notificationId,
    {
      type: "basic",
      iconUrl: "icons/icon128.png",
      title,
      message: String(message || "").slice(0, 300),
      priority: 1,
    },
    () => void chrome.runtime.lastError,
  );
}

function notifyRecordingFailure(sessionId, message) {
  _showNotification(
    `jimaku-recording-failed-${sessionId || Date.now()}`,
    "Jimaku 녹음이 중단되었습니다",
    message || "오디오를 서버에 저장하지 못했습니다. 팝업에서 녹음을 다시 시작해 주세요.",
  );
}

async function watchPipelineSession(sessionId, title) {
  if (!sessionId) return;
  // 알림은 부가 기능이라 여기서 실패해도 이미 끝난 녹음 완료 처리를 실패로 만들지 않습니다.
  try {
    const stored = await chrome.storage.local.get(PIPELINE_WATCH_STORAGE_KEY);
    const watched = stored[PIPELINE_WATCH_STORAGE_KEY] || {};
    watched[sessionId] = {
      title: title || "",
      apiBase: await resolveServerBase(),
      addedAt: Date.now(),
    };
    await chrome.storage.local.set({ [PIPELINE_WATCH_STORAGE_KEY]: watched });
    await chrome.alarms.create(PIPELINE_WATCH_ALARM, { periodInMinutes: 1 });
  } catch (error) {
    console.warn("[Jimaku] 자막 완성 알림 등록 실패:", error.message);
  }
}

async function _fetchPipelineStatus(entry, sessionId) {
  const path = `/api/status/${encodeURIComponent(sessionId)}`;
  const configuredBase = JimakuApiBase.normalizeServerBase(entry?.apiBase);
  const resolvedBase = await resolveServerBase();
  for (const base of [...new Set([configuredBase, resolvedBase].filter(Boolean))]) {
    try {
      const response = await fetch(`${base}${path}`, { signal: AbortSignal.timeout(10000) });
      return response.ok ? await response.json() : null;
    } catch (_error) {
      continue;
    }
  }
  return null;
}

async function checkWatchedPipelines() {
  const stored = await chrome.storage.local.get(PIPELINE_WATCH_STORAGE_KEY);
  const watched = stored[PIPELINE_WATCH_STORAGE_KEY] || {};
  const finishedIds = [];

  for (const [sessionId, entry] of Object.entries(watched)) {
    if (Date.now() - Number(entry.addedAt || 0) > PIPELINE_WATCH_MAX_AGE_MS) {
      finishedIds.push(sessionId);
      continue;
    }
    const status = await _fetchPipelineStatus(entry, sessionId);
    if (!status) continue;

    const label = entry.title || sessionId;
    if (PIPELINE_WATCH_DONE_STATUSES.has(status.status)) {
      _showNotification(
        `jimaku-pipeline-done-${sessionId}`,
        "자막이 완성되었습니다",
        status.status === "done"
          ? `${label} — 일본어 자막을 볼 수 있습니다.`
          : `${label} — 한국어 자막만 만들어졌습니다.`,
      );
      finishedIds.push(sessionId);
    } else if (status.status === "error") {
      _showNotification(
        `jimaku-pipeline-error-${sessionId}`,
        "자막 생성에 실패했습니다",
        `${label} — ${status.detail || "녹음 기록에서 다시 시도할 수 있습니다."}`,
      );
      finishedIds.push(sessionId);
    } else if (status.status === "incomplete") {
      _showNotification(
        `jimaku-recording-incomplete-${sessionId}`,
        "미완성 녹음이라 자막을 만들지 않았습니다",
        `${label} — ${status.detail || "녹음 기록에서 확인해 주세요."}`,
      );
      finishedIds.push(sessionId);
    } else if (PIPELINE_WATCH_IDLE_STATUSES.has(status.status)) {
      finishedIds.push(sessionId);
    }
  }

  // 조회하는 동안 추가된 세션을 덮어쓰지 않도록 최신 목록에서 끝난 항목만 뺍니다.
  const latest = (await chrome.storage.local.get(PIPELINE_WATCH_STORAGE_KEY))[PIPELINE_WATCH_STORAGE_KEY] || {};
  finishedIds.forEach(sessionId => delete latest[sessionId]);
  await chrome.storage.local.set({ [PIPELINE_WATCH_STORAGE_KEY]: latest });
  if (Object.keys(latest).length === 0) {
    await chrome.alarms.clear(PIPELINE_WATCH_ALARM);
  }
}

chrome.notifications?.onClicked?.addListener((notificationId) => {
  chrome.notifications.clear(notificationId);
});

// ─── 자막 단축키 (chrome://extensions/shortcuts 에서 변경 가능) ───

chrome.commands?.onCommand?.addListener(async (command, tab) => {
  const tabId = tab?.id ?? (await chrome.tabs.query({ active: true, currentWindow: true }))[0]?.id;
  if (!tabId) return;
  // 플레이어가 iframe 안에 있을 수 있어 모든 프레임에 보내고, 자막이 없는 프레임은 무시합니다.
  chrome.tabs.sendMessage(tabId, { type: "SUBTITLE_COMMAND", command }).catch(() => {});
});

// ─── Service Worker keep-alive + Offscreen 헬스체크 ───

// 24초마다 keep-alive
chrome.alarms.create("keepAlive", { periodInMinutes: 0.4 });

// 1분마다 Offscreen Document 헬스체크
chrome.alarms.create("healthCheck", { periodInMinutes: 1 });

chrome.alarms.onAlarm.addListener(async (alarm) => {
  await stateReady;
  if (alarm.name === "keepAlive") {
    // keep-alive: 녹음 중이면 로그 없이 조용히
    return;
  }

  if (alarm.name === "healthCheck" && state.isRecording) {
    await performHealthCheck();
  }

  if (alarm.name === PIPELINE_WATCH_ALARM) {
    await checkWatchedPipelines();
  }

  if (
    alarm.name === FIRST_CHUNK_WATCHDOG_ALARM &&
    state.isRecording &&
    !state.isAdPaused &&
    Number(state.chunkIndex || 0) === 0
  ) {
    await handleRecordingStorageFailure({
      sessionId: state.currentSessionId,
      code: "first_chunk_timeout",
      message: "녹음 시작 후 45초 안에 첫 오디오 청크가 서버에 저장되지 않았습니다.",
    });
  }
});

// 광고 중에는 청크가 오지 않아 서버가 녹음을 끊긴 것으로 볼 수 있습니다.
// 살아 있다는 신호를 1분마다 보냅니다. 실패해도 녹음에는 영향이 없습니다.
async function _sendRecordingHeartbeat() {
  const sessionId = state.currentSessionId;
  if (!state.isRecording || !sessionId) return;
  try {
    await serverFetch(`/api/recording/${encodeURIComponent(sessionId)}/runtime-state`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ heartbeat: true }),
      signal: AbortSignal.timeout(8000),
    });
  } catch (_error) {}
}

async function performHealthCheck() {
  try {
    await _sendRecordingHeartbeat();
    const alive = await isOffscreenAlive();

    if (!alive) {
      console.warn("[Jimaku] Offscreen Document가 죽었음! 복구 시도...");
      await recoverRecording();
      return;
    }

    // Offscreen Document에 ping
    const response = await new Promise((resolve) => {
      const timeout = setTimeout(() => resolve(null), 5000);
      chrome.runtime.sendMessage(
        { type: "HEALTH_CHECK", target: "offscreen" },
        (resp) => {
          clearTimeout(timeout);
          resolve(resp);
        }
      );
    });

    if (!response || !response.alive) {
      console.warn("[Jimaku] Offscreen Document 응답 없음! 복구 시도...");
      await recoverRecording();
      return;
    }

    if (response.uploadFatalError) {
      await handleRecordingStorageFailure({
        sessionId: state.currentSessionId,
        ...response.uploadFatalError,
      });
      return;
    }

    if (state.isRecording && !response.isRecording && !_isFinalizing) {
      console.warn("[Jimaku] Offscreen Document는 살아있으나 녹음기가 중단됨 → 복구 시도...");
      await recoverRecording();
      return;
    }

    // 정상: 상태 동기화
    if (response.chunkIndex !== undefined) {
      state.chunkIndex = response.chunkIndex;
    }
    if (response.isRecording && response.sessionId && (!state.isRecording || state.currentSessionId !== response.sessionId)) {
      console.warn(
        `[Jimaku] Offscreen 활성 녹음 세션(${response.sessionId})과 백그라운드 상태 불일치 감지 → 녹음 상태 자동 복원`,
      );
      await _restoreRecordingStateFromRecorder(
        response.sessionId,
        response.chunkIndex,
        response.isPausedForAd,
      );
    }

  } catch (error) {
    console.error("[Jimaku] 헬스체크 실패:", error);
  }
}

// ─── Offscreen Document 복구 ───

async function recoverRecording() {
  /**
   * Offscreen Document가 Chrome에 의해 종료된 경우:
   * 1. 새 Offscreen Document 생성
   * 2. 기존 세션 ID를 유지하면서 녹음 재개
   * 3. 청크 인덱스도 이어서 진행
   *
   * 이 과정에서 약간의 오디오 손실(수 초)이 발생할 수 있으나
   * 자막 생성에는 큰 영향 없음.
   */
  try {
    // 기존 Offscreen 정리
    await closeOffscreenDocument();
    await new Promise(resolve => setTimeout(resolve, 500));

    // 새 tabCapture 스트림 획득. 사용자 제스처가 없으면 여기서 실패한다.
    const streamId = await chrome.tabCapture.getMediaStreamId({
      targetTabId: state.currentTabId,
    });

    // 새 Offscreen Document 생성 및 녹음 재시작
    await ensureOffscreenDocument();
    const recoveryApiBase = await resolveServerBase();

    const recorderResult = await chrome.runtime.sendMessage({
      type: "START_RECORDING",
      target: "offscreen",
      data: {
        streamId,
        sessionId: state.currentSessionId,
        apiBase: recoveryApiBase,
        startChunkIndex: state.chunkIndex || 0,
      },
    });
    if (!recorderResult?.ok) {
      throw new Error(recorderResult?.error?.message || "녹음 복구에 실패했습니다.");
    }

    state._streamId = streamId;
    await chrome.storage.local.set({ jimakuState: state });

    await _reapplyAdPauseIfPlaying(state.currentTabId);
    console.log(`[Jimaku] 녹음 복구 완료: ${state.currentSessionId}`);

  } catch (error) {
    console.error("[Jimaku] 녹음 복구 실패:", error);
    await handleRecordingStorageFailure({
      sessionId: state.currentSessionId,
      code: "recording_recovery_failed",
      message: error?.message || "탭 오디오 캡처를 복구하지 못했습니다. 팝업에서 녹음을 다시 시작해 주세요.",
    });
  }
}

// ─── Service Worker 시작 시 상태 복원 ───

chrome.storage.local.get("jimakuState", (result) => {
  // 복원 중 예외가 나도 복원 완료로 넘어가야 대기 중인 메시지가 풀립니다.
  try {
    if (result?.jimakuState) {
      state = result.jimakuState;
      if (state.isRecording) {
        console.log(`[Jimaku] SW 재시작됨, 녹음 상태 복원: ${state.currentSessionId}`);
        // Offscreen Document가 살아있는지 즉시 확인
        performHealthCheck();
        if (state._titleInferred || _needsRecordingTitleRefresh(state._title, state.currentUrl)) {
          _updateTitleWhenReady(state.currentTabId, state.currentSessionId, state.currentUrl);
        }
      }
    }
  } catch (error) {
    console.warn("[Jimaku] 상태 복원 실패, 빈 상태로 진행합니다:", error?.message);
  } finally {
    _stateRestored = true;
    if (typeof _resolveStateReady === "function") {
      _resolveStateReady();
      _resolveStateReady = null;
    }
  }
  // SW 가 videosEnded 이후 evict 되면 setTimeout 콜백이 영영 실행되지 않아
  // finalize 가 사라지고, state.isRecording 이 남은 채 다음 회차까지 녹음이
  // 이어집니다. 예약 자체를 저장해 두었다가 여기서 복구합니다.
  chrome.storage.local.get(JIMAKU_PENDING_VIDEO_END_KEY, (pendingResult) => {
    const pending = pendingResult?.[JIMAKU_PENDING_VIDEO_END_KEY];
    if (pending) {
      console.log("[Jimaku] SW 재시작됨, 예약된 video ended finalize 복구");
      _scheduleVideoEndFinalize(pending, { recovered: true });
    }
  });
});
