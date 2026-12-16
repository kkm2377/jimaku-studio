/**
 * Jimaku - Offscreen Document (장시간 안정성 보강 버전)
 *
 * Service Worker와 분리된 환경에서 MediaRecorder를 실행.
 *
 * ── 장시간 녹음 안정성 대책 ──
 * 1. MediaRecorder 20분 자동 재시작 (내부 상태/타임스탬프 오버플로우 방지)
 * 2. 업로드 성공 전까지 제한된 큐에 Blob 보관
 * 3. 업로드 실패를 백그라운드와 사용자에게 즉시 전파
 * 4. 로그 출력 최소화 (10회 주기)
 * 5. 헬스체크 ping 응답
 */

let mediaRecorder = null;
let mediaStream = null;
let currentSessionId = null;
let currentApiBase = null;
let currentStreamId = null;
let chunkIndex = 0;
let pendingUploads = [];
let uploadWorkerPromise = null;
let uploadFatalError = null;
let lastSuccessfulUploadAt = null;
let consecutiveSilentSizedChunks = 0;

const MAX_PENDING_UPLOADS = 20; // 최대 약 10분 분량
// 서버 재시작이나 응답 지연은 1분 넘게 갈 수 있습니다. 맨 앞 청크는 이 시간 동안
// 간격을 제한해 계속 재시도하고, 그 사이 큐가 넘치면 그때 실패로 처리합니다.
const UPLOAD_RETRY_WINDOW_MS = 10 * 60 * 1000;
const UPLOAD_RETRY_MAX_DELAY_MS = 15000;
const UPLOAD_TIMEOUT_MS = 20000;
const RECORDER_STOP_TIMEOUT_MS = 10000;
// Chrome tabCapture가 완전한 무음 상태일 때 30초 WebM 청크는 약 7KB입니다.
// 실제 방송 오디오는 보통 수백 KB이므로 20KB 이하가 3회 연속 이어지면
// background가 영상 요소 소멸 여부를 한 번 더 확인하도록 알립니다.
const SILENT_CHUNK_MAX_BYTES = 20 * 1024;
const SILENT_CHUNK_REQUIRED_CONSECUTIVE = 3;
const SILENCE_WATCHDOG_MIN_CHUNKS = 10; // 녹음 시작 후 최소 5분은 감시하지 않음

// ─── 장시간 안정성: MediaRecorder 자동 재시작 ───

const RECORDER_RESTART_INTERVAL_MS = 20 * 60 * 1000; // 20분
let restartTimer = null;
let isRestarting = false; // 재시작 중 플래그
let isPausedForAd = false; // 광고 재생 중 일시정지 상태
const recorderStopPromises = new WeakMap();

// 로그 출력 빈도 제어 (10번째 청크마다 1회)
const LOG_EVERY_N_CHUNKS = 10;

// ─── 메시지 핸들러 ───

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (message.target !== "offscreen") return;

  switch (message.type) {
    case "START_RECORDING":
      handleStartRecording(message.data).then(sendResponse);
      return true;
    case "STOP_RECORDING":
      handleStopRecording().then(sendResponse);
      return true;
    case "PAUSE_RECORDING_FOR_AD":
      sendResponse(handlePauseRecordingForAd(message.data));
      return true;
    case "RESUME_RECORDING_FROM_AD":
      sendResponse(handleResumeRecordingFromAd(message.data));
      return true;
    case "HEALTH_CHECK":
      // 헬스체크 응답
      sendResponse({
        alive: true,
        isRecording: mediaRecorder?.state === "recording" || mediaRecorder?.state === "paused",
        isPausedForAd: isPausedForAd || mediaRecorder?.state === "paused",
        chunkIndex,
        sessionId: currentSessionId,
        pendingUploadCount: pendingUploads.length,
        uploadFatalError,
        lastSuccessfulUploadAt,
        memoryUsage: performance?.memory?.usedJSHeapSize || null,
      });
      return true;
  }
});

// ─── 녹음 시작 ───

async function handleStartRecording({ streamId, sessionId, apiBase, startChunkIndex = 0 }) {
  // 이전 녹음 정리
  cleanupRecorder();

  currentSessionId = sessionId;
  currentApiBase = apiBase;
  currentStreamId = streamId;
  chunkIndex = Math.max(0, Number(startChunkIndex) || 0);
  pendingUploads = [];
  uploadWorkerPromise = null;
  uploadFatalError = null;
  lastSuccessfulUploadAt = null;
  consecutiveSilentSizedChunks = 0;
  isPausedForAd = false;

  try {
    await startMediaRecorder(streamId);
    const startedAtEpochMs = Date.now();

    // 20분 후 자동 재시작 타이머 설정
    scheduleRecorderRestart();

    console.log(`[Jimaku] 녹음 시작: ${sessionId}`);
    return { ok: true, sessionId, startedAtEpochMs };

  } catch (error) {
    console.error("[Jimaku] 녹음 시작 실패:", error);
    notifyRecordingFailure("recording_start_failed", error.message);
    return { ok: false, error: { message: error.message } };
  }
}

async function startMediaRecorder(streamId) {
  // tabCapture 스트림 획득
  mediaStream = await navigator.mediaDevices.getUserMedia({
    audio: {
      mandatory: {
        chromeMediaSource: "tab",
        chromeMediaSourceId: streamId,
      },
    },
  });

  // MediaRecorder 설정
  const mimeType = MediaRecorder.isTypeSupported("audio/webm;codecs=opus")
    ? "audio/webm;codecs=opus"
    : "audio/webm";

  mediaRecorder = new MediaRecorder(mediaStream, {
    mimeType,
    audioBitsPerSecond: 128000,
  });

  // 30초마다 데이터 수집 → 즉시 업로드 → blob 해제
  mediaRecorder.ondataavailable = handleRecorderData;

  mediaRecorder.onerror = (event) => {
    console.error("[Jimaku] MediaRecorder 에러:", event.error);
    // 에러 발생 시 재시작 시도
    if (!isRestarting) {
      console.log("[Jimaku] 에러 후 MediaRecorder 재시작 시도...");
      restartMediaRecorder();
    }
  };

  mediaRecorder.onstop = () => {
    if (!isRestarting) {
      console.log(`[Jimaku] 녹음 중지: ${currentSessionId} (${chunkIndex}개 청크)`);
    }
  };

  // 녹음 시작 (30초 timeslice)
  mediaRecorder.start(30000);
}

// ─── MediaRecorder 20분 자동 재시작 ───

function scheduleRecorderRestart() {
  clearRestartTimer();
  restartTimer = setTimeout(() => {
    restartMediaRecorder();
  }, RECORDER_RESTART_INTERVAL_MS);
}

function clearRestartTimer() {
  if (restartTimer) {
    clearTimeout(restartTimer);
    restartTimer = null;
  }
}

async function restartMediaRecorder() {
  if (isRestarting || !currentStreamId || !currentSessionId) return;

  isRestarting = true;
  console.log(`[Jimaku] MediaRecorder 자동 재시작 (${chunkIndex}개 청크 완료, 메모리 초기화)`);

  try {
    // 1. 현재 MediaRecorder 정지 (마지막 데이터 플러시)
    await stopRecorderAndWait(mediaRecorder);

    // 2. 스트림 트랙은 유지 (탭 캡처 연결 끊기지 않도록)
    //    단, MediaRecorder만 재생성

    // 3. 사용자 종료가 겹쳤다면 새 녹음기를 만들지 않습니다.
    if (!currentStreamId || !currentSessionId) return;

    // 4. 새 MediaRecorder 생성 (기존 스트림 재사용)
    if (mediaStream && mediaStream.active) {
      const mimeType = MediaRecorder.isTypeSupported("audio/webm;codecs=opus")
        ? "audio/webm;codecs=opus"
        : "audio/webm";

      mediaRecorder = new MediaRecorder(mediaStream, {
        mimeType,
        audioBitsPerSecond: 128000,
      });

      mediaRecorder.ondataavailable = handleRecorderData;

      mediaRecorder.onerror = (event) => {
        console.error("[Jimaku] MediaRecorder 에러:", event.error);
        if (!isRestarting) {
          restartMediaRecorder();
        }
      };

      mediaRecorder.onstop = () => {
        if (!isRestarting) {
          console.log(`[Jimaku] 녹음 중지: ${currentSessionId}`);
        }
      };

      mediaRecorder.start(30000);
      if (isPausedForAd) {
        try {
          mediaRecorder.pause();
        } catch (_err) {}
        console.log("[Jimaku] MediaRecorder 재시작 완료 (광고 일시정지 상태 유지)");
        return;
      }
      console.log("[Jimaku] MediaRecorder 재시작 완료");
    } else {
      // tabCapture streamId는 1회용으로 이미 소비되어 재사용할 수 없습니다.
      // 무한 재시도 대신 백그라운드가 새 스트림을 획득하거나 실패를 알리도록 치명 오류를 기록합니다.
      console.warn("[Jimaku] 오디오 스트림이 비활성 상태가 되어 재시작할 수 없습니다.");
      uploadFatalError = {
        code: "audio_stream_inactive",
        message: "탭 오디오 스트림이 끊어져 녹음을 계속할 수 없습니다.",
      };
      chrome.runtime.sendMessage({
        type: "CHUNK_UPLOAD_FAILED",
        sessionId: currentSessionId,
        code: uploadFatalError.code,
        message: uploadFatalError.message,
      }).catch(() => {});
      return;
    }

    // 5. 다음 재시작 스케줄
    scheduleRecorderRestart();

  } catch (error) {
    console.error("[Jimaku] MediaRecorder 재시작 실패:", error);
    // 스트림이 살아있는 경우에만 1분 후 재시도합니다.
    if (currentStreamId && mediaStream && mediaStream.active) {
      restartTimer = setTimeout(() => restartMediaRecorder(), 60000);
    }
  } finally {
    isRestarting = false;
  }
}

// ─── 녹음 중지 ───

function stopRecorderAndWait(recorder) {
  if (!recorder) return Promise.resolve();
  // 자동 재시작과 사용자 종료가 겹치면 같은 마지막 청크를 기다립니다.
  const pendingStop = recorderStopPromises.get(recorder);
  if (pendingStop) return pendingStop;
  if (recorder.state === "inactive") return Promise.resolve();

  // MediaRecorder는 마지막 dataavailable 이후 stop을 보냅니다.
  // 고정 지연으로 추측하면 바쁜 탭에서 마지막 청크를 놓칠 수 있습니다.
  const stopped = new Promise((resolve, reject) => {
    const cleanup = () => {
      clearTimeout(timer);
      recorder.removeEventListener("stop", onStop);
    };
    const onStop = () => {
      cleanup();
      resolve();
    };
    const timer = setTimeout(() => {
      cleanup();
      reject(new Error("녹음 종료 시간 초과: 마지막 오디오 청크를 확인하지 못했습니다."));
    }, RECORDER_STOP_TIMEOUT_MS);
    recorder.addEventListener("stop", onStop, { once: true });
    try {
      recorder.stop();
    } catch (error) {
      cleanup();
      reject(error);
    }
  });
  recorderStopPromises.set(recorder, stopped);
  return stopped;
}

async function handleStopRecording() {
  clearRestartTimer();
  isRestarting = false;
  // 진행 중인 자동 재시작이 새 캡처를 시작하지 않도록 해제합니다.
  currentStreamId = null;

  try {
    await stopRecorderAndWait(mediaRecorder);
  } catch (error) {
    failRecording("recorder_stop_failed", error.message);
  } finally {
    if (mediaStream) {
      mediaStream.getTracks().forEach(t => t.stop());
      mediaStream = null;
    }
    mediaRecorder = null;
  }

  // 마지막 dataavailable을 받은 뒤 업로드 큐가 비워지는지 확인합니다.
  if (uploadWorkerPromise) {
    let drainTimer;
    try {
      await Promise.race([
        uploadWorkerPromise,
        new Promise(resolve => { drainTimer = setTimeout(resolve, 30000); }),
      ]);
    } finally {
      clearTimeout(drainTimer);
    }
  }

  return {
    ok: !uploadFatalError && pendingUploads.length === 0,
    pendingUploadCount: pendingUploads.length,
    error: uploadFatalError,
  };
}

function handlePauseRecordingForAd(data = {}) {
  if (data?.sessionId && data.sessionId !== currentSessionId) {
    return { ok: false, reason: "session_mismatch" };
  }
  // 자동 재시작 중에는 녹음기가 잠깐 inactive 입니다. 요청을 기억해 두면 새 녹음기가 바로 멈춥니다.
  isPausedForAd = true;
  if (!mediaRecorder || mediaRecorder.state === "inactive") {
    return { ok: false, reason: "recorder_inactive" };
  }
  clearRestartTimer();
  if (mediaRecorder.state === "recording" && typeof mediaRecorder.pause === "function") {
    try {
      mediaRecorder.pause();
    } catch (error) {
      return { ok: false, reason: error.message };
    }
  }
  return { ok: true, paused: true, state: mediaRecorder.state };
}

function handleResumeRecordingFromAd(data = {}) {
  if (data?.sessionId && data.sessionId !== currentSessionId) {
    return { ok: false, reason: "session_mismatch" };
  }
  isPausedForAd = false;
  if (!mediaRecorder || mediaRecorder.state === "inactive") {
    return { ok: false, reason: "recorder_inactive" };
  }
  if (mediaRecorder.state === "paused" && typeof mediaRecorder.resume === "function") {
    try {
      mediaRecorder.resume();
    } catch (error) {
      return { ok: false, reason: error.message };
    }
  }
  scheduleRecorderRestart();
  return { ok: true, paused: false, state: mediaRecorder.state };
}

function cleanupRecorder() {
  clearRestartTimer();
  if (mediaRecorder) {
    mediaRecorder.ondataavailable = null;
    mediaRecorder.onerror = null;
    mediaRecorder.onstop = null;
    if (mediaRecorder.state !== "inactive") {
      try { mediaRecorder.stop(); } catch (e) {}
    }
  }
  if (mediaStream) {
    mediaStream.getTracks().forEach(t => t.stop());
  }
  mediaRecorder = null;
  mediaStream = null;
  consecutiveSilentSizedChunks = 0;
  isPausedForAd = false;
}

// ─── 청크 업로드 (성공 확인 전까지 제한된 큐에 보관) ───

function handleRecorderData(event) {
  if (!event.data || event.data.size <= 0) return;

  const idx = chunkIndex++;
  observeTrailingSilence(event.data, idx);
  // blob을 복사하지 않고 직접 전달, uploadChunk 내에서 완료 후 참조 해제
  uploadChunkAndRelease(event.data, idx);
}

function observeTrailingSilence(blob, index) {
  if (blob.size <= SILENT_CHUNK_MAX_BYTES) {
    consecutiveSilentSizedChunks += 1;
  } else {
    consecutiveSilentSizedChunks = 0;
    return;
  }

  if (
    index + 1 < SILENCE_WATCHDOG_MIN_CHUNKS ||
    consecutiveSilentSizedChunks < SILENT_CHUNK_REQUIRED_CONSECUTIVE
  ) {
    return;
  }

  // 임계값 이후 매 청크마다 알립니다. 일시정지 중에는 background가 무시하고,
  // 실제 종료 화면으로 바뀌어 video 요소가 사라진 직후의 알림만 finalize합니다.
  chrome.runtime.sendMessage({
    type: "RECORDING_SILENCE_TAIL",
    sessionId: currentSessionId,
    chunkIndex: index,
    consecutiveSilentChunks: consecutiveSilentSizedChunks,
    chunkSizeBytes: blob.size,
  }).catch(() => {});
}

function uploadChunkAndRelease(blob, index) {
  if (uploadFatalError) return;

  pendingUploads.push({ blob, index, attempts: 0, firstFailedAt: 0 });
  if (pendingUploads.length > MAX_PENDING_UPLOADS) {
    failRecording(
      "upload_queue_full",
      `업로드 대기 청크가 ${MAX_PENDING_UPLOADS}개를 초과했습니다.`,
      index,
    );
    return;
  }

  if (!uploadWorkerPromise) {
    uploadWorkerPromise = processUploadQueue().finally(() => {
      uploadWorkerPromise = null;
    });
  }
}

async function processUploadQueue() {
  while (pendingUploads.length > 0 && !uploadFatalError) {
    const item = pendingUploads[0];
    try {
      await doUpload(item.blob, item.index);
      lastSuccessfulUploadAt = Date.now();
      pendingUploads.shift();
      item.blob = null;
    } catch (error) {
      item.attempts += 1;
      if (!item.firstFailedAt) item.firstFailedAt = Date.now();
      const status = Number(error.status || 0);
      const permanentSessionError = [404, 409, 413, 422].includes(status);
      const retryWindowExpired = Date.now() - item.firstFailedAt >= UPLOAD_RETRY_WINDOW_MS;
      if (permanentSessionError || retryWindowExpired) {
        failRecording(
          permanentSessionError ? "recording_session_rejected" : "chunk_upload_failed",
          `청크 #${item.index} 업로드 실패: ${error.message}`,
          item.index,
        );
        break;
      }

      const delayMs = Math.min(1000 * (2 ** Math.min(item.attempts - 1, 10)), UPLOAD_RETRY_MAX_DELAY_MS);
      console.warn(
        `[Jimaku] 청크 #${item.index} 업로드 재시도 ${item.attempts}회째 ` +
        `(${delayMs / 1000}초 후)`,
      );
      await new Promise(resolve => setTimeout(resolve, delayMs));
    }
  }
}

function failRecording(code, message, failedChunkIndex = null) {
  if (uploadFatalError) return;
  uploadFatalError = { code, message, failedChunkIndex, at: Date.now() };
  console.error("[Jimaku] 녹음 저장 중단:", uploadFatalError);
  clearRestartTimer();

  if (mediaRecorder) {
    mediaRecorder.ondataavailable = null;
    mediaRecorder.onerror = null;
    mediaRecorder.onstop = null;
    if (mediaRecorder.state !== "inactive") {
      try { mediaRecorder.stop(); } catch (e) {}
    }
  }
  if (mediaStream) {
    mediaStream.getTracks().forEach(track => track.stop());
  }

  notifyRecordingFailure(code, message, failedChunkIndex);
}

function notifyRecordingFailure(code, message, failedChunkIndex = null) {
  chrome.runtime.sendMessage({
    type: "CHUNK_UPLOAD_FAILED",
    sessionId: currentSessionId,
    code,
    message,
    failedChunkIndex,
  }).catch(() => {});
}

async function doUpload(blob, index) {
  const formData = new FormData();
  formData.append("session_id", currentSessionId);
  formData.append("chunk_index", index.toString());
  formData.append("audio", blob, `chunk_${index.toString().padStart(6, "0")}.webm`);

  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), UPLOAD_TIMEOUT_MS);
  try {
    const response = await fetch(`${currentApiBase}/api/recording/chunk`, {
      method: "POST",
      body: formData,
      signal: controller.signal,
    });

    if (!response.ok) {
      let detail = "";
      try {
        const body = await response.json();
        detail = body?.detail?.message || body?.detail || "";
      } catch (e) {}
      const error = new Error(`HTTP ${response.status}${detail ? `: ${detail}` : ""}`);
      error.status = response.status;
      throw error;
    }
  } catch (error) {
    // 404/409는 본문을 읽다가 시간이 초과되어도 재시도하지 않습니다.
    if (controller.signal.aborted && error.status !== 404 && error.status !== 409) {
      throw new Error(`업로드 응답 시간 초과 (${UPLOAD_TIMEOUT_MS / 1000}초)`);
    }
    throw error;
  } finally {
    clearTimeout(timeout);
  }

  // SW에 업로드 완료 알림
  chrome.runtime.sendMessage({
    type: "CHUNK_UPLOADED",
    chunkIndex: index,
    sessionId: currentSessionId,
  }).catch(() => {}); // SW가 비활성이면 무시

  // 로그 빈도 제어: N번째 청크마다만 출력
  if (index % LOG_EVERY_N_CHUNKS === 0) {
    console.log(
      `[Jimaku] 청크 #${index} 업로드 (${(blob.size / 1024).toFixed(1)}KB)`
    );
  }
}
