/**
 * Jimaku - Popup UI 스크립트
 *
 * 녹음 제어, 자막 관리, 설정 UI를 제공.
 */

const API_BASE_DEFAULT = "http://jimaku.local:8000";
const RECORDING_SERVER_UNAVAILABLE_MESSAGE = "지마쿠 서버가 실행되지 않았습니다. 서버를 가동한 뒤 다시 시도해 주세요.";
const RECORDING_SERVER_TIMEOUT_MESSAGE = "지마쿠 서버 응답이 일시적으로 지연되고 있습니다. 자동 재확인 후에도 연결되지 않았습니다. 잠시 후 다시 시도해 주세요.";
const RECORDING_SERVER_UNHEALTHY_MESSAGE = "지마쿠 서버가 정상 상태가 아닙니다. 서버를 다시 실행한 뒤 다시 시도해 주세요.";
const SELECTIVE_LANGUAGE_LABELS = {
  ko: "한국어",
  ja: "일본어",
  en: "영어",
  zh: "중국어",
};
const STATUS_TEXT_MAP = {
  recording: "녹음 중",
  finalizing: "처리 중",
  incomplete: "미완성",
  ready: "자동 처리 꺼짐",
  processing: "영상 오디오 추출 중",
  queued: "순서를 기다리는 중",
  waiting_stt: "음성 인식 대기",
  stt_processing: "음성 인식 중",
  waiting_ko_correction: "한국어 교정 대기",
  reviewing_ko: "한국어 교정 중",
  waiting_translation: "번역 대기",
  translating: "번역 중",
  waiting_review: "일본어 교정 대기",
  analyzing: "문맥 분석 중",
  reviewing: "일본어 교정 중",
  done_ko_only: "한국어만 완료",
  done: "완료",
  error: "오류",
  canceled: "취소됨",
  unknown: "상태 확인 필요",
};
const PROCESSING_STATUSES = new Set([
  "processing",
  "queued",
  "waiting_stt",
  "stt_processing",
  "waiting_ko_correction",
  "reviewing_ko",
  "waiting_translation",
  "translating",
  "waiting_review",
  "analyzing",
  "reviewing",
]);
const WAITING_PIPELINE_STATUSES = new Set([
  "queued",
  "waiting_stt",
  "waiting_ko_correction",
  "waiting_translation",
  "waiting_review",
]);
const SUBTITLE_CONVERSION_STORAGE_KEY = "subtitleConversionJob";
let recordingTimer = null;
let recordingTimerStart = null;
let recordingStatePollTimer = null;
let backgroundJobPollTimer = null;  // 백그라운드 작업 자동 갱신 타이머
let _subtitleFilter = "all";
let _subtitleViewMode = "grouped";
let _subtitleSearchQuery = "";
let _latestSessionItems = [];
let _latestBackgroundJobs = [];
const RETRY_BUTTON_INNER_HTML = `
  <svg viewBox="0 0 24 24" width="10" height="10" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round">
    <path d="M21.5 2v6h-6M21.34 15.57a10 10 0 1 1-.57-8.38l5.67-5.67"/>
  </svg>
  이어서 다시 시도
`;
// 녹음 시작·중지 동작이 진행 중인 동안 상태 폴링이 버튼을 되돌리지 않게 합니다.
let _recordingActionBusy = false;
// 팝업이 서버를 부르는 요청의 기본 제한 시간입니다. 응답 없는 서버에 요청이 쌓이지 않게 합니다.
const FETCH_TIMEOUT_MS = 8000;
// 재시도 요청은 서버가 파일을 확인하는 동안 더 걸릴 수 있습니다.
const RETRY_REQUEST_TIMEOUT_MS = 30000;
// 공유 폴더의 메타데이터 JSON 에서 온 주소는 이 Google 호스트일 때만 내려받습니다.
const DRIVE_DOWNLOAD_HOSTS = new Set([
  "drive.google.com",
  "drive.usercontent.google.com",
  "docs.google.com",
  "www.googleapis.com",
]);

function _isAllowedDriveUrl(value) {
  try {
    const url = new URL(String(value || ""));
    return url.protocol === "https:" && DRIVE_DOWNLOAD_HOSTS.has(url.hostname);
  } catch (_error) {
    return false;
  }
}

function _isHttpUrl(value) {
  try {
    const protocol = new URL(String(value || "")).protocol;
    return protocol === "http:" || protocol === "https:";
  } catch (_error) {
    return false;
  }
}

function _isGoogleHttpsUrl(value) {
  try {
    const url = new URL(String(value || ""));
    return url.protocol === "https:"
      && (url.hostname === "google.com" || url.hostname.endsWith(".google.com"));
  } catch (_error) {
    return false;
  }
}
let _backgroundJobsLoaded = false;
let _latestRecordingState = { isRecording: false };
const _subtitleGroupState = {};
const WATCH_HISTORY_STORAGE_KEY = "subtitleWatchHistory";
let _watchHistoryCache = {};
let _catalogMetaBySessionId = new Map();

// ─── 초기화 ───

document.addEventListener("DOMContentLoaded", async () => {
  chrome.tabs.query({ active: true, currentWindow: true }).then(async (tabs) => {
    const activeTab = tabs[0];
    const target = document.getElementById("recordingTargetTitle");
    if (!activeTab) {
      if (target) target.textContent = "녹음할 영상 탭을 확인해 주세요";
      return;
    }
    if (target) {
      target.textContent = activeTab.title || "자막을 만들 영상 탭을 열어 주세요";
      target.title = target.textContent;
    }

    try {
      const titleResult = await sendMessage({
        target: "background",
        type: "RESOLVE_RECORDING_TITLE",
        tabId: activeTab.id,
        title: activeTab.title || "",
      });
      const resolvedTitle = titleResult?.title || activeTab.title || "";
      if (target && resolvedTitle) {
        target.textContent = resolvedTitle;
        target.title = resolvedTitle;
      }
    } catch (_error) {}
  }).catch(() => {
    const target = document.getElementById("recordingTargetTitle");
    if (target) target.textContent = "녹음할 영상 탭을 확인해 주세요";
  });
  initTabs();
  initStudioNavigation();
  initRecordingControls();
  initWatchCard();
  initContextHint();
  initSubtitleListInteractions();
  initSessionListInteractions();
  initSubtitleSettings();
  initSubtitleConverter();
  initSettingsTab();
  chrome.storage.onChanged.addListener((changes, areaName) => {
    if (areaName !== "local") return;
    if (changes.jimakuState) {
      refreshState().catch(() => {});
      const { oldValue, newValue } = changes.jimakuState;
      if (oldValue?._title !== newValue?._title || oldValue?.currentSessionId !== newValue?.currentSessionId) {
        (_sessionListPromise || Promise.resolve()).then(refreshSessionList).catch(() => {});
      }
    }
    if (changes.activeSubtitle || changes.activeSubtitlesByTab) {
      _restoreActiveSubtitleMarker().catch(() => {});
    }
    if (changes[WATCH_HISTORY_STORAGE_KEY]) {
      _watchHistoryCache = changes[WATCH_HISTORY_STORAGE_KEY].newValue || {};
      _renderRecentWatchPanel().catch(() => {});
      _renderWatchCardResume().catch(() => {});
    }
  });

  // 서버 오프라인 배너 - 다시 확인 버튼
  document.getElementById("btnRetryServerConnection")?.addEventListener("click", async () => {
    const btn = document.getElementById("btnRetryServerConnection");
    if (btn) btn.disabled = true;
    try {
      const ok = await checkBackendConnection();
      if (ok) {
        _showPopupToast("지마쿠 서버에 연결되었습니다.");
        refreshSubtitleList().catch(() => {});
        refreshSessionList().catch(() => {});
      } else {
        _showPopupToast("지마쿠 서버가 아직 실행되지 않았습니다.", true);
      }
    } finally {
      if (btn) btn.disabled = false;
    }
  });

  // 자막 새로고침 버튼
  document.getElementById("btnRefreshSubtitles")?.addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    btn.classList.add("spinning");
    btn.disabled = true;
    try {
      await refreshSubtitleList();
    } catch (error) {
      _showPopupToast(_serverErrorMessage(error, "자막 목록을 새로고침하지 못했습니다."), true);
    } finally {
      btn.classList.remove("spinning");
      btn.disabled = false;
    }
  });

  // 녹음 세션 및 백그라운드 작업 새로고침 버튼
  document.getElementById("btnRefreshSessions")?.addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    btn.classList.add("spinning");
    btn.disabled = true;
    try {
      await Promise.all([
        refreshState(),
        refreshSessionList(),
        refreshBackgroundJobs(),
      ]);
      _showPopupToast("녹음 기록 및 작업 상태를 새로고침했습니다.", false);
    } catch (err) {
      _showPopupToast(`새로고침 실패: ${err.message}`, true);
    } finally {
      btn.classList.remove("spinning");
      btn.disabled = false;
    }
  });

  // 녹음 오류 배너 닫기 버튼
  document.getElementById("btnDismissRecordingError")?.addEventListener("click", async () => {
    const banner = document.getElementById("recordingErrorBanner");
    if (banner) banner.hidden = true;
    if (_latestRecordingState) {
      _latestRecordingState.recordingError = null;
    }
    if (chrome?.runtime?.sendMessage) {
      chrome.runtime.sendMessage({ target: "background", type: "CLEAR_RECORDING_ERROR" }).catch(() => {});
    }
    _syncPipelineActivityUI();
  });

  // 자막 소스 필터 버튼
  document.querySelectorAll(".filter-btn").forEach(btn => {
    btn.addEventListener("click", async () => {
      document.querySelectorAll(".filter-btn").forEach(b => {
        b.classList.remove("active");
        b.setAttribute("aria-pressed", "false");
      });
      btn.classList.add("active");
      btn.setAttribute("aria-pressed", "true");
      _subtitleFilter = btn.dataset.filter;
      // 소스 필터는 화면에서 거르기만 하므로 Drive 와 서버를 다시 읽지 않습니다.
      await refreshSubtitleList({ useCache: true });
    });
  });

  document.querySelectorAll(".view-btn").forEach(btn => {
    btn.addEventListener("click", async () => {
      document.querySelectorAll(".view-btn").forEach(b => {
        b.classList.remove("active");
        b.setAttribute("aria-pressed", "false");
      });
      btn.classList.add("active");
      btn.setAttribute("aria-pressed", "true");
      _subtitleViewMode = btn.dataset.view || "grouped";
      await refreshSubtitleList({ useCache: true });
    });
  });

  let _subtitleSearchDebounce = null;
  document.getElementById("subtitleSearch")?.addEventListener("input", (e) => {
    _subtitleSearchQuery = e.target.value.trim();
    if (_subtitleSearchDebounce) clearTimeout(_subtitleSearchDebounce);
    _subtitleSearchDebounce = setTimeout(() => {
      _subtitleSearchDebounce = null;
      refreshSubtitleList({ useCache: true }).catch(() => {});
    }, 150);
  });

  // 느린 서버나 드라이브 응답과 무관하게 탭·필터·재시도 버튼부터 활성화합니다.
  await Promise.allSettled([
    refreshState(),
    checkBackendConnection(),
    refreshGcpStatus(),
    getApiBase().then(refreshEngineInfo),
  ]);
  await Promise.allSettled([
    refreshSubtitleList(),
    refreshSessionList(),
  ]);
  _startRecordingStatePolling();
  _startBackgroundJobPolling();
});

// 팝업 안에서만 이동합니다. 파일 선택·업로드·번역 시작은 사용자가 직접 합니다.
function initStudioNavigation() {
  const theme = document.getElementById("studioTheme");
  const modes = ["system", "light", "dark"];
  const labels = ["시스템 설정", "라이트", "다크"];
  const applyTheme = (mode) => {
    const index = Math.max(0, modes.indexOf(mode));
    document.documentElement.dataset.theme = modes[index];
    const label = `테마: ${labels[index]} · ${labels[(index + 1) % modes.length]}로 전환`;
    theme.title = label;
    theme.setAttribute("aria-label", label);
  };
  let savedTheme;
  try { savedTheme = localStorage.getItem("jimaku.popup.theme"); } catch {}
  applyTheme(savedTheme);
  theme.addEventListener("click", () => {
    const index = modes.indexOf(document.documentElement.dataset.theme);
    const next = modes[(index + 1) % modes.length];
    applyTheme(next);
    try { localStorage.setItem("jimaku.popup.theme", next); } catch {}
  });

  document.querySelectorAll("[data-jump]").forEach(button => {
    button.addEventListener("click", () => {
      const target = document.getElementById(button.dataset.jump);
      const panel = target?.closest(".tab-content");
      if (!panel) return;
      if (panel.hidden) document.getElementById(panel.getAttribute("aria-labelledby")).click();
      if (target.matches("details")) target.open = true;
      const focus = target.querySelector(":scope > summary") || target;
      focus.focus({ preventScroll: true });
      target.scrollIntoView({ block: "start" });
    });
  });
}

// ─── 탭 네비게이션 ───

function initTabs() {
  const tabs = Array.from(document.querySelectorAll(".tab"));

  const activateTab = (tab) => {
    tabs.forEach(t => {
      const isActive = t === tab;
      t.classList.toggle("active", isActive);
      t.setAttribute("aria-selected", String(isActive));
      t.tabIndex = isActive ? 0 : -1;
    });
    document.querySelectorAll(".tab-content").forEach(panel => {
      const isActive = panel.id === `tab-${tab.dataset.tab}`;
      panel.classList.toggle("active", isActive);
      panel.hidden = !isActive;
    });

    // 긴 리스트에서 탭을 바꿔도 새 패널의 처음이 보이게 합니다.
    document.scrollingElement.scrollTop = 0;
    if (tab.dataset.tab === "subtitles") {
      refreshSubtitleList({ useCache: true, maxAgeMs: SUBTITLE_LIST_CACHE_TTL_MS });
    }
    if (tab.dataset.tab === "recording") {
      refreshSessionList();
    }
    if (tab.dataset.tab === "settings") {
      refreshGcpStatus().catch(() => {});
    }
  };

  tabs.forEach((tab, index) => {
    tab.addEventListener("click", () => activateTab(tab));
    tab.addEventListener("keydown", (event) => {
      if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
      event.preventDefault();
      let nextIndex = index;
      if (event.key === 'ArrowLeft') nextIndex = (index - 1 + tabs.length) % tabs.length;
      if (event.key === 'ArrowRight') nextIndex = (index + 1) % tabs.length;
      if (event.key === 'Home') nextIndex = 0;
      if (event.key === 'End') nextIndex = tabs.length - 1;
      tabs[nextIndex].focus();
      activateTab(tabs[nextIndex]);
    });
  });
}

function initSubtitleListInteractions() {
  for (const listId of ["jaSubtitleList", "koSubtitleList", "enSubtitleList", "zhSubtitleList"]) {
    const listEl = document.getElementById(listId);
    if (!listEl) continue;

    listEl.addEventListener("click", (event) => {
      const seekBtn = event.target.closest(".btn-watch-seek");
      if (seekBtn) {
        const pos = Number(seekBtn.dataset.position) || 0;
        const url = seekBtn.dataset.url || "";
        const loadBtn = seekBtn.closest(".subtitle-item")?.querySelector(".btn-load");
        _handleWatchSeekAction(pos, url, loadBtn);
        return;
      }

      const resetBtn = event.target.closest(".btn-watch-reset");
      if (resetBtn) {
        const sid = resetBtn.dataset.sessionId || "";
        if (sid) _resetWatchHistoryForSession(sid);
        return;
      }

      const loadBtn = event.target.closest(".btn-load");
      if (loadBtn) {
        handleSubtitleToggle(loadBtn);
        return;
      }

      const groupHeader = event.target.closest(".subtitle-group-header");
      if (groupHeader) {
        _toggleSubtitleGroup(groupHeader);
      }
    });
  }

  document.getElementById("activeSubtitleWatchActions")?.addEventListener("click", (event) => {
    const seekBtn = event.target.closest("[data-action='seek']");
    if (seekBtn) {
      _handleWatchSeekAction(Number(seekBtn.dataset.position) || 0, seekBtn.dataset.url || "");
      return;
    }
    const resetBtn = event.target.closest("[data-action='reset']");
    if (resetBtn && resetBtn.dataset.sessionId) {
      _resetWatchHistoryForSession(resetBtn.dataset.sessionId);
    }
  });

  document.getElementById("recentWatchActions")?.addEventListener("click", async (event) => {
    const seekBtn = event.target.closest("[data-action='seek']");
    if (seekBtn) {
      const sid = seekBtn.dataset.sessionId || "";
      const lang = seekBtn.dataset.language || "";
      // 같은 회차의 한국어·일본어 카드가 함께 있으므로 시청한 언어의 버튼을 고릅니다.
      const matchingLoadBtn = sid
        ? (lang && document.querySelector(`.btn-load[data-session-id="${CSS.escape(sid)}"][data-lang="${CSS.escape(lang)}"]`))
          || document.querySelector(`.btn-load[data-session-id="${CSS.escape(sid)}"]`)
        : null;
      await _handleWatchSeekAction(
        Number(seekBtn.dataset.position) || 0,
        seekBtn.dataset.url || "",
        matchingLoadBtn,
      );
      return;
    }
    const viewBtn = event.target.closest("[data-action='view-watched']");
    if (viewBtn) {
      _subtitleViewMode = "watched";
      document.querySelectorAll(".view-btn").forEach((b) => {
        const active = b.dataset.view === "watched";
        b.classList.toggle("active", active);
        b.setAttribute("aria-pressed", String(active));
      });
      await refreshSubtitleList();
      return;
    }
    const resetBtn = event.target.closest("[data-action='reset']");
    if (resetBtn && resetBtn.dataset.sessionId) {
      await _resetWatchHistoryForSession(resetBtn.dataset.sessionId);
    }
  });

  document.getElementById("watchCardResume")?.addEventListener("click", async (event) => {
    const seekBtn = event.target.closest("[data-action='seek']");
    if (seekBtn) {
      await _handleWatchSeekAction(Number(seekBtn.dataset.position) || 0, seekBtn.dataset.url || "");
    }
  });
}

let _popupToastFadeTimer = null;
let _popupToastHideTimer = null;

// 알림 토스트. level 은 "error" | "warning" | "success". 긴 문구는 더 오래 보여 준다.
function _notifyPopup(message, level = "error") {
  _showPopupToast(message, level === "error", level);
}

function _showPopupToast(message, isError = false, level = "") {
  let toast = document.getElementById("popupToast");
  if (!toast) {
    toast = document.createElement("div");
    toast.id = "popupToast";
    toast.setAttribute("role", "alert");
    document.body.appendChild(toast);
  }
  const kind = level || (isError ? "error" : "success");
  const holdMs = kind === "success" ? 3000 : Math.min(10000, 3000 + String(message).length * 90);
  if (_popupToastFadeTimer) {
    clearTimeout(_popupToastFadeTimer);
    _popupToastFadeTimer = null;
  }
  if (_popupToastHideTimer) {
    clearTimeout(_popupToastHideTimer);
    _popupToastHideTimer = null;
  }
  toast.className = `popup-toast ${kind}`;
  toast.textContent = message;
  toast.style.display = "block";
  toast.style.opacity = "1";
  _popupToastFadeTimer = setTimeout(() => {
    _popupToastFadeTimer = null;
    toast.style.opacity = "0";
    _popupToastHideTimer = setTimeout(() => {
      _popupToastHideTimer = null;
      toast.style.display = "none";
    }, 300);
  }, holdMs);
}

function initSessionListInteractions() {
  const listEl = document.getElementById("sessionList");
  if (!listEl) return;

  const dialog = document.getElementById("sessionTitleDialog");
  const form = document.getElementById("sessionTitleForm");
  const input = document.getElementById("sessionTitleInput");
  const titleError = document.getElementById("sessionTitleError");
  const saveTitle = form.querySelector('button[type="submit"]');
  document.getElementById("btnCancelSessionTitle").addEventListener("click", () => dialog.close());
  dialog.addEventListener("cancel", event => {
    if (saveTitle.disabled) event.preventDefault();
  });
  form.addEventListener("submit", async event => {
    event.preventDefault();
    const title = input.value.trim();
    if (!title || JimakuVideoState.isAdPlaceholderTitle(title)) {
      titleError.textContent = "실제 작품명이나 회차 제목을 입력해 주세요.";
      titleError.hidden = false;
      input.focus();
      return;
    }
    titleError.hidden = true;
    saveTitle.disabled = true;
    form.querySelector("#btnCancelSessionTitle").disabled = true;
    try {
      const apiBase = await getApiBase();
      const sessionId = encodeURIComponent(form.dataset.sessionId);
      const response = await fetchWithTimeout(`${apiBase}/api/recording/${sessionId}/title`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ title }),
      });
      if (!response.ok) throw new Error(`서버 응답 ${response.status}`);
      dialog.close();
      await _sessionListPromise;
      await refreshSessionList();
    } catch (error) {
      titleError.textContent = _serverErrorMessage(error, "녹음 제목을 저장하지 못했습니다");
      titleError.hidden = false;
    } finally {
      saveTitle.disabled = false;
      form.querySelector("#btnCancelSessionTitle").disabled = false;
    }
  });

  listEl.addEventListener("click", async (event) => {
    const titleBtn = event.target.closest(".btn-edit-session-title");
    if (titleBtn) {
      form.dataset.sessionId = titleBtn.dataset.sessionId;
      input.value = "";
      titleError.hidden = true;
      dialog.showModal();
      return;
    }
    const retryBtn = event.target.closest(".btn-retry-session");
    if (!retryBtn) return;

    const sessionId = retryBtn.dataset.sessionId;
    if (!sessionId) return;

    retryBtn.disabled = true;
    retryBtn.innerHTML = `
      <svg class="spinning" viewBox="0 0 24 24" width="10" height="10" fill="none" stroke="currentColor" stroke-width="2.5">
        <path d="M21.5 2v6h-6M21.34 15.57a10 10 0 1 1-.57-8.38l5.67-5.67"/>
      </svg>
      시작 중...
    `;

    try {
      const apiBase = await getApiBase();
      const res = await fetchWithTimeout(`${apiBase}/api/recording/retry`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ session_id: sessionId }),
      }, RETRY_REQUEST_TIMEOUT_MS);
      const data = await res.json();
      if (!res.ok) {
        throw new Error(data.detail || "다시 시도하지 못했습니다.");
      }
      _showPopupToast(data.message || "중단된 지점부터 이어서 다시 시도합니다.", false);
      if (_latestRecordingState?.recordingError?.sessionId === sessionId) {
        _latestRecordingState.recordingError = null;
        chrome?.runtime?.sendMessage?.({ target: "background", type: "CLEAR_RECORDING_ERROR" }).catch(() => {});
        const errorBanner = document.getElementById("recordingErrorBanner");
        if (errorBanner) errorBanner.hidden = true;
      }
      await refreshSessionList();
      await refreshBackgroundJobs();
      await refreshState();
    } catch (err) {
      _showPopupToast(`이어서 다시 시도하지 못했습니다. (${err.message})`, true);
      retryBtn.disabled = false;
      retryBtn.innerHTML = RETRY_BUTTON_INNER_HTML;
    }
  });
}

// ─── 컨텍스트 힌트 ───

const _PRESET_RECORDS_KEY = "hintPresetSyncRecords";
let _presetSyncChain = Promise.resolve();
let _backendPresetsLoaded = false;
let _contextHintReady = Promise.resolve();

function _storageGet(keys) {
  return new Promise((resolve) => chrome.storage.local.get(keys, resolve));
}

function _storageSet(values) {
  return new Promise((resolve) => chrome.storage.local.set(values, resolve));
}

function _presetRecordId(name) {
  return String(name || "").trim().normalize("NFKC").toLocaleLowerCase();
}

function _normalizePresetRecord(raw) {
  if (!raw || typeof raw !== "object") return null;
  const name = String(raw.name || "").trim().slice(0, 200);
  const id = String(raw.id || _presetRecordId(name)).trim().slice(0, 200);
  if (!name || !id) return null;
  const updatedAt = Math.max(0, Number.parseInt(raw.updatedAt, 10) || 0);
  const deletedAt = raw.deletedAt == null
    ? null
    : Math.max(0, Number.parseInt(raw.deletedAt, 10) || 0);
  return {
    id,
    name,
    contextHint: String(raw.contextHint || "").slice(0, 20000),
    labels: String(raw.labels || "").slice(0, 5000),
    updatedAt,
    deletedAt,
  };
}

function _mergePresetRecords(...recordLists) {
  const merged = new Map();
  recordLists.flat().forEach((raw) => {
    const record = _normalizePresetRecord(raw);
    if (!record) return;
    const current = merged.get(record.id);
    if (!current) {
      merged.set(record.id, record);
      return;
    }
    const incomingWins = record.updatedAt > current.updatedAt
      || (record.updatedAt === current.updatedAt
        && record.deletedAt != null && current.deletedAt == null)
      || (record.updatedAt === current.updatedAt
        && (record.deletedAt != null) === (current.deletedAt != null)
        && JSON.stringify(record) > JSON.stringify(current));
    if (incomingWins) merged.set(record.id, record);
  });
  return [...merged.values()].sort((a, b) => a.name.localeCompare(b.name, "ko"));
}

async function _getLocalPresetRecords() {
  const result = await _storageGet([_PRESET_RECORDS_KEY, "hintPresets"]);
  const records = Array.isArray(result[_PRESET_RECORDS_KEY])
    ? result[_PRESET_RECORDS_KEY]
    : [];
  const legacyRecords = (Array.isArray(result.hintPresets) ? result.hintPresets : []).map((preset) => ({
    id: _presetRecordId(preset.name),
    name: preset.name,
    contextHint: preset.contextHint || "",
    labels: preset.labels || "",
    // 기존 로컬 데이터는 원격 최신본을 덮어쓰지 않되, 원격이 비어 있으면 업로드됩니다.
    updatedAt: Number.isFinite(Number(preset.updatedAt)) ? Number(preset.updatedAt) : 1,
    deletedAt: null,
  }));
  return _mergePresetRecords(records, legacyRecords);
}

async function _persistPresetRecordsLocally(records) {
  const normalized = _mergePresetRecords(records);
  const visible = normalized
    .filter((record) => record.deletedAt == null)
    .map(({ name, contextHint, labels, updatedAt }) => ({ name, contextHint, labels, updatedAt }));
  await _storageSet({
    [_PRESET_RECORDS_KEY]: normalized,
    hintPresets: visible,
  });
  return normalized;
}

async function _savePresetRecords(records) {
  const normalized = await _persistPresetRecordsLocally(records);
  getApiBase().then((apiBase) => {
    fetchWithTimeout(`${apiBase.replace(/\/$/, "")}/api/subtitles/presets`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(normalized),
    }).catch(() => {});
  }).catch(() => {});
  return normalized;
}

function _isLegacyAutomaticTitlePreset(record) {
  const name = String(record?.name || "");
  return record?.contextHint === `프로그램: ${name}`
    && record?.labels === `#${name.replace(/\s+/g, "_")}`;
}

async function _loadPresetRecordsFromBackend() {
  try {
    const apiBase = await getApiBase();
    const response = await fetchWithTimeout(`${apiBase.replace(/\/$/, "")}/api/subtitles/presets`);
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const remote = await response.json();
    if (!Array.isArray(remote)) throw new Error("프리셋 응답 형식 오류");
    const records = _mergePresetRecords(await _getLocalPresetRecords(), remote);
    await _persistPresetRecordsLocally(records);
    _backendPresetsLoaded = true;
    window.dispatchEvent(new CustomEvent("jimaku-presets-updated"));
    const count = records.filter((record) => record.deletedAt == null && !_isLegacyAutomaticTitlePreset(record)).length;
    _setPresetSyncStatus(`서버에서 저장한 프리셋 ${count}개 불러옴`, "synced");
  } catch (_error) {
    // 서버가 없으면 이 Chrome에 저장한 프리셋만 보여 줍니다.
  }
}

function _setPresetSyncStatus(message, className = "") {
  const status = document.getElementById("presetSyncStatus");
  if (!status) return;
  status.textContent = message;
  status.className = `preset-sync-status ${className}`.trim();
}

async function _resolveGDriveFolderId(metadataUrl, metadataDocument = null) {
  const embeddedFolderId = metadataDocument?._jimaku?.shared_folder_id;
  if (embeddedFolderId) return embeddedFolderId;
  const fileId = jimakuGDrive.extractId(metadataUrl);
  if (!fileId) return "";
  try {
    const apiBase = await getApiBase();
    const response = await fetchWithTimeout(
      `${apiBase}/api/gdrive/resolve-folder?file_id=${encodeURIComponent(fileId)}`,
    );
    if (response.ok) {
      const data = await response.json();
      if (data.folder_id) return data.folder_id;
    }
  } catch {
    // 백엔드가 없는 조회 전용 기기에서는 공개 API를 마지막으로 시도합니다.
  }
  return await jimakuGDrive.findParentFolderId(fileId) || "";
}

function _syncHintPresetsWithDrive({ push = true } = {}) {
  _presetSyncChain = _presetSyncChain.catch(() => {}).then(async () => {
    const driveState = await _storageGet(["gdriveConnected", "gdriveFolderId"]);
    if (!driveState.gdriveConnected || !driveState.gdriveFolderId) {
      _setPresetSyncStatus(_backendPresetsLoaded
        ? "서버 프리셋 불러옴 · 이 Chrome의 Drive 연결은 꺼져 있음"
        : "이 기기에 저장됨 · Google Drive 연결 시 자동 공유");
      return;
    }

    _setPresetSyncStatus("프리셋 동기화 중...");
    let records = await _getLocalPresetRecords();
    try {
      const remoteUrl = await jimakuGDrive.findFileInFolder(
        driveState.gdriveFolderId,
        "jimaku-presets.json",
      );
      if (remoteUrl) {
        const remote = await jimakuGDrive.fetchMetadata(remoteUrl);
        records = _mergePresetRecords(records, remote.presets || []);
      }
      await _savePresetRecords(records);

      if (push) {
        const apiBase = await getApiBase();
        const response = await fetch(`${apiBase}/api/gdrive/presets/sync`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ folder_id: driveState.gdriveFolderId, records }),
        });
        if (!response.ok) {
          throw new Error(`백엔드 업로드 실패 (${response.status})`);
        }
        const document = await response.json();
        records = _mergePresetRecords(records, document.presets || []);
        await _savePresetRecords(records);
      }
      const count = records.filter((record) => record.deletedAt == null).length;
      window.dispatchEvent(new CustomEvent("jimaku-presets-updated"));
      _setPresetSyncStatus(`Google Drive 동기화됨 · ${count}개`, "synced");
    } catch (error) {
      // 공개 파일 읽기까지 성공했다면 병합 결과는 이미 로컬에 보존됩니다.
      await _savePresetRecords(records);
      window.dispatchEvent(new CustomEvent("jimaku-presets-updated"));
      _setPresetSyncStatus("로컬 저장됨 · Drive 동기화는 다음 연결 때 재시도", "warning");
      console.warn("[Jimaku] 프리셋 Drive 동기화 실패:", error);
    }
  });
  return _presetSyncChain;
}

function initContextHint() {
  const textarea = document.getElementById("contextHint");
  const labelsInput = document.getElementById("sessionLabels");
  const presetSelect = document.getElementById("presetSelect");
  const btnSavePreset = document.getElementById("btnSavePreset");
  const btnDeletePreset = document.getElementById("btnDeletePreset");
  let hintTarget = null;
  let choices = {};
  let availablePresets = [];
  let dirty = false;
  let loadRevision = 0;
  const targetReady = Promise.all([
    chrome.tabs.query({ active: true, currentWindow: true }),
    _storageGet(JimakuPresetSelection.STORAGE_KEY),
  ]).then(async ([tabs, stored]) => {
    choices = stored[JimakuPresetSelection.STORAGE_KEY] || {};
    hintTarget = tabs[0] || null;
    if (hintTarget) {
      try {
        const result = await sendMessage({
          target: "background", type: "RESOLVE_RECORDING_TITLE",
          tabId: hintTarget.id, title: hintTarget.title || "",
        });
        if (result?.title) hintTarget = { ...hintTarget, title: result.title };
      } catch (_error) {}
    }
  }).catch((error) => console.warn("[Jimaku] 프리셋 선택 복원 준비 실패:", error));

  function rememberSelection(series = false) {
    if (!hintTarget) return;
    choices = JimakuPresetSelection.remember(choices, hintTarget, {
      presetId: presetSelect?.value || "",
      contextHint: textarea.value,
      labels: labelsInput?.value || "",
      dirty,
    }, { series });
    // 팝업이 바로 닫혀도 저장 요청은 선택·입력 이벤트에서 즉시 보냅니다.
    _storageSet({ [JimakuPresetSelection.STORAGE_KEY]: choices }).catch((error) => {
      console.warn("[Jimaku] 프리셋 선택 저장 실패:", error);
      _setPresetSyncStatus("선택을 저장하지 못했습니다. 다시 선택해 주세요.", "warning");
    });
  }

  function updatePresetActionState() {
    if (!btnSavePreset || !presetSelect) return;
    const selectedOption = presetSelect.selectedOptions?.[0];
    if (presetSelect.value) {
      btnSavePreset.textContent = "수정";
      btnSavePreset.title = `'${selectedOption?.textContent || "선택한"}' 프리셋의 현재 내용을 수정`;
    } else {
      btnSavePreset.textContent = "저장";
      btnSavePreset.title = "현재 힌트를 새 프리셋으로 저장";
    }
  }

  const showUnsavedEdit = () => {
    dirty = true;
    rememberSelection();
    if (presetSelect?.value) {
      const name = presetSelect.selectedOptions?.[0]?.textContent || "선택한 프리셋";
      _setPresetSyncStatus(`'${name}' 수정 중 · 수정 버튼을 눌러 저장`, "warning");
    }
  };
  textarea.addEventListener("input", showUnsavedEdit);
  labelsInput?.addEventListener("input", showUnsavedEdit);

  // ─── 프리셋 로딩 및 갱신 ───
  async function loadPresets(selectedId = undefined) {
    if (!presetSelect) return;
    const revision = ++loadRevision;
    await targetReady;
    const records = await _getLocalPresetRecords();
    if (revision !== loadRevision) return;
    const presets = records.filter((record) => record.deletedAt == null && !_isLegacyAutomaticTitlePreset(record));
    availablePresets = presets;
    presetSelect.innerHTML = '<option value="">프리셋 없음 (힌트 없이 만들기)</option>';
    presets.forEach((preset) => {
      const option = document.createElement("option");
      option.value = preset.id;
      option.textContent = preset.name;
      presetSelect.appendChild(option);
    });
    let choice = JimakuPresetSelection.resolve(presets, hintTarget, choices);
    if (selectedId !== undefined) {
      const selected = presets.find((preset) => preset.id === selectedId);
      choice = { presetId: selected?.id || "", contextHint: selected?.contextHint || "", labels: selected?.labels || "", dirty: false, reason: "saved" };
    }
    presetSelect.value = choice.presetId;
    textarea.value = choice.contextHint;
    if (labelsInput) labelsInput.value = choice.labels;
    dirty = choice.dirty;
    if (selectedId !== undefined) rememberSelection(true);
    const selected = presets.find((preset) => preset.id === choice.presetId);
    if (selected) {
      _setPresetSyncStatus(
        dirty ? `'${selected.name}' 수정 중 · 수정 버튼을 눌러 저장`
          : choice.reason === "matched" ? `작품명으로 '${selected.name}' 프리셋 선택됨`
            : `'${selected.name}' 프리셋 복원됨`,
        dirty ? "warning" : "synced",
      );
    } else if (choice.reason === "missing") {
      _setPresetSyncStatus("선택했던 프리셋이 삭제되어 힌트를 비웠습니다.", "warning");
    }
    updatePresetActionState();
  }

  // 프리셋 로드 시도
  window.addEventListener("jimaku-presets-updated", () => loadPresets());
  _contextHintReady = loadPresets().catch((error) => {
    console.warn("[Jimaku] 프리셋 선택 복원 실패:", error);
  });
  _loadPresetRecordsFromBackend();
  setTimeout(() => _syncHintPresetsWithDrive({ push: true }), 1200);

  // 프리셋 선택 시 대입
  if (presetSelect) {
    presetSelect.addEventListener("change", () => {
      const selectedId = presetSelect.value;
      dirty = false;
      updatePresetActionState();
      if (!selectedId) {
        textarea.value = "";
        if (labelsInput) labelsInput.value = "";
        _setPresetSyncStatus("프리셋 없음 · 빈 힌트로 자막 생성");
        rememberSelection(true);
        return;
      }

      try {
        const matched = availablePresets.find((record) => record.id === selectedId);
        if (matched) {
          textarea.value = matched.contextHint || "";
          if (labelsInput) {
            labelsInput.value = matched.labels || "";
          }
          _setPresetSyncStatus(`'${matched.name}' 프리셋 선택됨`, "synced");
          rememberSelection(true);
        }
      } catch (error) {
        console.error("[Jimaku] 프리셋 불러오기 실패:", error);
      }
    });
  }

  // 프리셋 저장 버튼
  if (btnSavePreset) {
    btnSavePreset.addEventListener("click", () => {
      const hintVal = textarea.value.trim();
      const labelsVal = labelsInput ? labelsInput.value.trim() : "";

      if (!hintVal && !labelsVal) {
        _notifyPopup("작품 정보 또는 라벨을 입력한 후 저장해 주세요.");
        return;
      }

      (async () => {
        btnSavePreset.disabled = true;
        let records = await _getLocalPresetRecords();
        const selectedId = presetSelect?.value || "";
        const selectedPreset = records.find(
          (record) => record.id === selectedId && record.deletedAt == null,
        );
        let id = selectedPreset?.id || "";
        let presetName = selectedPreset?.name || "";

        if (!selectedPreset) {
          let defaultName = "";
          if (hintVal) {
            const firstLine = hintVal.split("\n")[0].trim();
            const cleanMatch = /^\s*(?:프로그램|작품|show|series)\s*:\s*(.+?)\s*$/i.exec(firstLine);
            defaultName = cleanMatch ? cleanMatch[1] : firstLine;
          }
          defaultName = defaultName.substring(0, 20).trim();
          const promptedName = prompt("저장할 프리셋 이름을 입력해 주세요:", defaultName);
          if (promptedName === null) return;
          presetName = promptedName.trim();
          if (!presetName) {
            _notifyPopup("올바른 이름을 입력해 주세요.");
            return;
          }
          id = _presetRecordId(presetName);
          const existing = records.find((record) => record.id === id && record.deletedAt == null);
          if (existing && !confirm(`이미 '${presetName}' 프리셋이 존재합니다. 덮어쓰시겠습니까?`)) {
            return;
          }
        }

        const now = Date.now();
        records = _mergePresetRecords(records, [{
          id,
          name: presetName,
          contextHint: hintVal,
          labels: labelsVal,
          updatedAt: now,
          deletedAt: null,
        }]);
        await _savePresetRecords(records);
        await loadPresets(id);
        _setPresetSyncStatus(
          selectedPreset ? `'${presetName}' 수정 저장됨 · Drive 동기화 대기` : `'${presetName}' 저장됨 · Drive 동기화 대기`,
          "synced",
        );
        _syncHintPresetsWithDrive({ push: true });
      })().catch((error) => {
        console.error("[Jimaku] 프리셋 저장 실패:", error);
        _notifyPopup("프리셋을 저장하지 못했습니다.");
      }).finally(() => {
        btnSavePreset.disabled = false;
        updatePresetActionState();
      });
    });
  }

  // 프리셋 삭제 버튼
  if (btnDeletePreset) {
    btnDeletePreset.addEventListener("click", () => {
      if (!presetSelect) return;
      const selectedId = presetSelect.value;
      if (!selectedId) {
        _notifyPopup("삭제할 프리셋을 선택해 주세요.");
        return;
      }

      const selectedName = presetSelect.selectedOptions?.[0]?.textContent || "선택한 프리셋";

      if (!confirm(`'${selectedName}' 프리셋을 삭제하시겠습니까?`)) {
        return;
      }

      (async () => {
        let records = await _getLocalPresetRecords();
        const current = records.find((record) => record.id === selectedId);
        const now = Date.now();
        records = _mergePresetRecords(records, [{
          id: selectedId,
          name: current?.name || selectedName,
          contextHint: current?.contextHint || "",
          labels: current?.labels || "",
          updatedAt: now,
          deletedAt: now,
        }]);
        await _savePresetRecords(records);
        await loadPresets();
        textarea.value = "";
        if (labelsInput) labelsInput.value = "";
        dirty = false;
        rememberSelection(true);
        _syncHintPresetsWithDrive({ push: true });
      })().catch((error) => {
        console.error("[Jimaku] 프리셋 삭제 실패:", error);
        _notifyPopup("프리셋을 삭제하지 못했습니다.");
      });
    });
  }
}

// ─── 녹음 제어 ───

function initRecordingControls() {
  const btnRecord = document.getElementById("btnRecord");

  btnRecord.addEventListener("click", () => _handleRecordButtonClick());
}

// 시작·중지 동작이 끝나기 전의 클릭은 무시합니다. 느린 서버에서 연타하면
// 준비 세션이 두 개 생기거나 중지 요청이 두 번 나가기 때문입니다.
async function _handleRecordButtonClick() {
  if (_recordingActionBusy) return;
  _recordingActionBusy = true;
  try {
    const state = await getState();
    if (state.errorCode === "extension_message_failed") {
      _showPopupToast("녹음 상태를 확인하지 못했습니다. 잠시 후 다시 시도해 주세요: " + state.error, true);
      return;
    }
    if (state.isRecording) {
      await stopRecordingFlow(state);
      return;
    }
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    if (!tab) {
      _notifyPopup("활성 탭을 찾을 수 없습니다.");
      return;
    }
    await startRecordingFlow(tab);
  } finally {
    _recordingActionBusy = false;
    await refreshState().catch(() => {});
  }
}

async function stopRecordingFlow(state) {
  const btnRecord = document.getElementById("btnRecord");
  const elapsedMinutes = state.recordingStartTime
    ? Math.max(0, Math.floor((Date.now() - state.recordingStartTime) / 60000))
    : null;
  const elapsedLabel = elapsedMinutes === null ? "" : ` (${elapsedMinutes}분 녹음됨)`;
  const plan = await sendMessage({ target: "background", type: "GET_MANUAL_STOP_PLAN" });
  if (plan.errorCode === "extension_message_failed") {
    _showPopupToast("녹음 종료 실패: " + plan.error, true);
    return;
  }
  if (!plan.sessionId || plan.sessionId !== state.currentSessionId || plan.action === "none") {
    _showPopupToast("녹음 상태가 달라졌습니다. 현재 회차를 다시 확인해 주세요.", true);
    return;
  }
  if (!confirm(_manualStopConfirmMessage(plan, elapsedLabel))) {
    return;
  }
  btnRecord.disabled = true;
  btnRecord.innerHTML = '<span class="record-icon"></span> 처리 중...';

  try {
    const result = await sendMessage({
      target: "background",
      type: "STOP_RECORDING",
      action: plan.action,
      sessionId: plan.sessionId,
    });

    if (result?.error) {
      _showPopupToast("녹음 종료 실패: " + result.error, true);
    } else if (result?.skipped) {
      // 이미 완료 처리 중이면 실패가 아닙니다.
      _showPopupToast("이미 녹음을 마무리하는 중입니다.");
    } else if (result?.stopAction === "discard") {
      _showPopupToast("이번 녹음을 폐기했습니다. 자막은 만들지 않습니다.");
    } else if (result?.stopAction === "keep") {
      _showPopupToast("미완성 녹음을 녹음 기록에 보관했습니다.");
    }
  } finally {
    btnRecord.disabled = false;
  }
}

async function startRecordingFlow(tab) {
  const btnRecord = document.getElementById("btnRecord");
  btnRecord.disabled = true;
  btnRecord.textContent = "시작 중...";

  try {
    // 1. 서버 연결 상태 확인
    await _ensureRecordingServerReady();

    // 2. 작품명 확인 후 영상·시리즈에 맞는 프리셋 복원을 기다립니다.
    const titleResult = await sendMessage({
      target: "background",
      type: "RESOLVE_RECORDING_TITLE",
      tabId: tab.id,
      title: tab.title || "",
    });
    const resolvedTitle = titleResult?.title || tab.title || "";
    const targetTitleEl = document.getElementById("recordingTargetTitle");
    if (targetTitleEl && resolvedTitle) {
      targetTitleEl.textContent = resolvedTitle;
      targetTitleEl.title = resolvedTitle;
    }
    await _contextHintReady;
    const contextHint = document.getElementById("contextHint").value.trim();
    const labels = _parseLabelInput(document.getElementById("sessionLabels")?.value || "");
    const languageSettings = await getSelectiveLanguageSettings();

    // 3. 세션 생성이 최대 30초 걸릴 수 있으므로 스트림 ID보다 먼저 끝낸다.
    const prepared = await sendMessage({
      target: "background",
      type: "PREPARE_RECORDING_SESSION",
      tabId: tab.id,
      title: resolvedTitle,
      contextHint,
      labels,
      languageSettings,
    });
    if (prepared.error || !prepared.sessionId) {
      if (!prepared.error) prepared.error = "녹음 세션을 준비하지 못했습니다.";
      if (prepared.errorCode?.startsWith("recording_server_")) {
        _setServerOfflineBanner(true);
        _showPopupToast("지마쿠 서버가 꺼져 있습니다. 서버를 켠 후 다시 시도해 주세요.", true);
      }
      _notifyPopup(prepared.errorCode?.startsWith("recording_server_")
        ? prepared.error
        : "녹음 시작 실패: " + prepared.error);
      return;
    }

    // 4. MV3: 세션이 준비된 직후 사용자 제스처 안에서 ID를 발급하고 바로 녹음을 시작한다.
    // Chromium 스트림 ID는 약 10초 뒤 만료된다.
    let streamId;
    try {
      streamId = await chrome.tabCapture.getMediaStreamId({
        targetTabId: tab.id,
      });
    } catch (captureError) {
      await sendMessage({
        target: "background",
        type: "ABORT_PREPARED_SESSION",
        sessionId: prepared.sessionId,
      });
      throw captureError;
    }

    const result = await sendMessage({
      target: "background",
      type: "START_RECORDING",
      tabId: tab.id,
      title: resolvedTitle,
      sessionId: prepared.sessionId,
      streamId: streamId,
      contextHint: contextHint,
      labels,
      languageSettings,
    });

    if (result.error) {
      if (result.errorCode?.startsWith("recording_server_")) {
        _setServerOfflineBanner(true);
        _showPopupToast("지마쿠 서버가 꺼져 있습니다. 서버를 켠 후 다시 시도해 주세요.", true);
      }
      _notifyPopup(result.errorCode?.startsWith("recording_server_")
        ? result.error
        : "녹음 시작 실패: " + result.error);
    } else if (result.videoSync?.pendingManualPlay) {
      _notifyPopup(
        "녹음은 시작되었습니다. 사이트가 자동 재생을 차단했습니다.\n"
        + "영상의 재생 버튼을 누르면 그 시점을 기준으로 자막 싱크가 자동 저장됩니다.",
        "warning",
      );
    } else if (result.videoSync?.skipped) {
      _notifyPopup(
        "녹음은 시작되었지만 영상 요소를 찾지 못해 자동 싱크를 적용하지 못했습니다.\n"
        + "기존 자막 오프셋 조절 기능을 사용할 수 있습니다.",
        "warning",
      );
    }
  } catch (e) {
    if (e.code?.startsWith("recording_server_")) {
      _notifyPopup(e.message);
    } else {
      _notifyPopup(`탭 소리를 가져오지 못했습니다. 영상 탭에서 다시 시도해 주세요. (${e.message})`);
    }
  } finally {
    await refreshState();
    await refreshSessionList();
  }
}

function _recordingServerError(code, message) {
  const error = new Error(message);
  error.code = code;
  return error;
}

async function _ensureRecordingServerReady() {
  const apiBase = await getApiBase();
  const retryDelaysMs = [0, 750, 1500];
  let lastError = null;

  for (const delayMs of retryDelaysMs) {
    if (delayMs > 0) {
      await new Promise(resolve => setTimeout(resolve, delayMs));
    }

    try {
      const response = await fetch(`${apiBase}/health`, {
        cache: "no-store",
        signal: AbortSignal.timeout(7500),
      });
      let data = null;
      try {
        data = await response.json();
      } catch (_error) {}

      if (response.ok && data?.status === "healthy") {
        return;
      }
      lastError = _recordingServerError(
        "recording_server_unhealthy",
        RECORDING_SERVER_UNHEALTHY_MESSAGE,
      );
    } catch (error) {
      lastError = error?.name === "TimeoutError" || error?.name === "AbortError"
        ? _recordingServerError("recording_server_timeout", RECORDING_SERVER_TIMEOUT_MESSAGE)
        : _recordingServerError("recording_server_unavailable", RECORDING_SERVER_UNAVAILABLE_MESSAGE);
    }
  }

  checkBackendConnection().catch(() => {});
  throw lastError || _recordingServerError(
    "recording_server_unavailable",
    RECORDING_SERVER_UNAVAILABLE_MESSAGE,
  );
}

async function refreshState() {
  const state = await getState();
  // 서비스 워커가 응답하지 못한 순간의 빈 상태로 화면을 "대기 중" 으로 되돌리지 않습니다.
  if (state.errorCode === "extension_message_failed") {
    // 시작이 통신 실패로 끝났을 때 버튼이 "시작 중..." 에 남지 않게 되돌립니다.
    const idleBtn = document.getElementById("btnRecord");
    if (idleBtn && !_recordingActionBusy && !_latestRecordingState?.isRecording) {
      idleBtn.disabled = typeof _serverOfflineLock !== "undefined" && _serverOfflineLock;
      idleBtn.innerHTML = '<span class="record-icon"></span> 녹음 시작';
    }
    return;
  }
  _latestRecordingState = state;
  const btnRecord = document.getElementById("btnRecord");
  const recordingInfo = document.getElementById("recordingInfo");
  const statusBadge = document.getElementById("statusBadge");
  const errorBanner = document.getElementById("recordingErrorBanner");

  if (!_recordingActionBusy) btnRecord.disabled = Boolean(_serverOfflineLock && !state.isRecording);
  if (errorBanner) {
    const errorBannerText = document.getElementById("recordingErrorBannerText");
    if (state.recordingError?.message) {
      const msg = `녹음 저장 실패: ${state.recordingError.message} 다시 녹음하기 전에 서버 상태를 확인하세요.`;
      if (errorBannerText) {
        errorBannerText.textContent = msg;
      } else {
        errorBanner.textContent = msg;
      }
      errorBanner.hidden = false;
    } else {
      if (errorBannerText) errorBannerText.textContent = "";
      errorBanner.hidden = true;
    }
  }

  const adSkipStatsRow = document.getElementById("adSkipStatsRow");
  const adSkipStatsValue = document.getElementById("adSkipStatsValue");
  const modeBtnRecord = document.getElementById("modeBtnRecord");
  const modeBtnRecordSub = modeBtnRecord?.querySelector(".mode-btn__sub");

  if (state.isRecording) {
    if (!_recordingActionBusy) btnRecord.innerHTML = '<span class="record-icon"></span> 녹음 중지';
    btnRecord.classList.add("recording");
    recordingInfo.style.display = "block";
    if (modeBtnRecord) modeBtnRecord.classList.add("is-recording");
    if (modeBtnRecordSub) {
      modeBtnRecordSub.textContent = state.isAdPaused
        ? "광고 대기 중"
        : "녹음 중";
    }
    if (state.isAdPaused) {
      statusBadge.textContent = "광고 대기 중";
      statusBadge.className = "status-badge ad-paused";
    } else {
      statusBadge.textContent = "녹음 중";
      statusBadge.className = "status-badge recording";
    }

    document.getElementById("sessionId").textContent = state.currentSessionId || "-";
    document.getElementById("chunkCount").textContent = state.chunkIndex || 0;
    document.getElementById("currentUrl").textContent = state.currentUrl || "-";

    if (adSkipStatsRow && adSkipStatsValue) {
      const skippedCount = Number(state.skippedAdCount || 0);
      const skippedSec = Math.round(Number(state.skippedAdDurationSeconds || 0));
      if (state.isAdPaused) {
        adSkipStatsRow.style.display = "";
        adSkipStatsValue.textContent = skippedCount > 0
          ? `광고 재생 중 (일시정지 · 누적 ${skippedCount}회 / ${skippedSec}초 제외)`
          : "광고 재생 중 (녹음 일시정지됨)";
      } else if (skippedCount > 0) {
        adSkipStatsRow.style.display = "";
        adSkipStatsValue.textContent = `광고 ${skippedCount}회 자동 제외 (${skippedSec}초)`;
      } else {
        adSkipStatsRow.style.display = "none";
      }
    }

    // 녹음 타이머
    startRecordingTimer(state.recordingStartTime);
  } else {
    if (!_recordingActionBusy) btnRecord.innerHTML = '<span class="record-icon"></span> 녹음 시작';
    btnRecord.classList.remove("recording");
    recordingInfo.style.display = "none";
    if (modeBtnRecord) modeBtnRecord.classList.remove("is-recording");
    if (modeBtnRecordSub) modeBtnRecordSub.textContent = _watchCardContext.speechBlocked
      ? "녹음 파일 보관" : "음성 인식과 싱크 보정";
    if (adSkipStatsRow) adSkipStatsRow.style.display = "none";
    const isOffline = !document.getElementById("serverOfflineBanner")?.hidden;
    if (state.recordingError) {
      statusBadge.textContent = "녹음 오류";
      statusBadge.className = "status-badge error";
    } else if (isOffline) {
      statusBadge.textContent = "서버 꺼짐";
      statusBadge.className = "status-badge error";
    } else {
      statusBadge.textContent = "대기 중";
      statusBadge.className = "status-badge";
    }

    stopRecordingTimer();
  }

  _syncWatchCardWithRecordingState(state);
  _syncPipelineActivityUI();
}

function startRecordingTimer(startTime) {
  // 1.5초마다 상태를 새로 그리므로 같은 시작 시각이면 타이머를 다시 만들지 않습니다.
  // 매번 다시 만들면 첫 1초를 기다리는 동안 표시가 멈춰 초가 건너뜁니다.
  if (recordingTimer && recordingTimerStart === startTime) return;
  stopRecordingTimer();
  const timeEl = document.getElementById("recordingTime");
  recordingTimerStart = startTime;

  const render = () => {
    // 시작 시각을 모르는 복원 상태에서 Date.now() - null 이 수십만 시간으로 보이지 않게 합니다.
    if (!Number.isFinite(Number(startTime)) || !startTime) {
      timeEl.textContent = "--:--:--";
      return;
    }
    const elapsed = Math.max(0, Math.floor((Date.now() - startTime) / 1000));
    const h = Math.floor(elapsed / 3600).toString().padStart(2, "0");
    const m = Math.floor((elapsed % 3600) / 60).toString().padStart(2, "0");
    const s = (elapsed % 60).toString().padStart(2, "0");
    timeEl.textContent = `${h}:${m}:${s}`;
  };
  render();
  recordingTimer = setInterval(render, 1000);
}

function stopRecordingTimer() {
  recordingTimerStart = null;
  if (recordingTimer) {
    clearInterval(recordingTimer);
    recordingTimer = null;
  }
}

function _startRecordingStatePolling() {
  if (recordingStatePollTimer) return;
  recordingStatePollTimer = setInterval(() => {
    refreshState().catch(() => {});
  }, 1500);
}

// ─── 세션 기록 ───

function _formatStatusText(status) {
  return STATUS_TEXT_MAP[status] || status || "대기 중";
}

function _getActiveBackgroundJob() {
  return _latestBackgroundJobs.find(item => !WAITING_PIPELINE_STATUSES.has(item.status))
    || _latestBackgroundJobs[0]
    || null;
}

function _isSessionReportedActive(sessionId) {
  if (!sessionId) return false;
  return _latestBackgroundJobs.some(item => item.session_id === sessionId);
}

function _isQueuedSession(item) {
  if (!item) return false;
  if (item.status === "queued") return true;
  const detail = String(item.detail || "");
  return item.status === "unknown"
    && (detail.includes("대기열") || detail.includes("이전 파이프라인 작업"));
}

function _getSessionDisplayState(item) {
  if (item.status === "done") return { statusClass: "done", statusText: _formatStatusText(item.status), isProcessing: false };
  if (item.status === "done_ko_only") return { statusClass: "partial", statusText: _formatStatusText(item.status), isProcessing: false };
  if (_isQueuedSession(item)) return { statusClass: "processing", statusText: _formatStatusText("queued"), isProcessing: true };
  if (item.status === "error" || item.status === "unknown") return { statusClass: "error", statusText: _formatStatusText(item.status), isProcessing: false };
  if (item.status === "incomplete" || item.status === "ready" || item.status === "canceled") return { statusClass: "incomplete", statusText: _formatStatusText(item.status), isProcessing: false };

  const hasProcessingStatus = PROCESSING_STATUSES.has(item.status);
  if (hasProcessingStatus && _backgroundJobsLoaded && !_isSessionReportedActive(item.session_id)) {
    return { statusClass: "stale", statusText: "중단됨", isProcessing: false };
  }

  return {
    statusClass: hasProcessingStatus ? "processing" : "incomplete",
    statusText: _formatStatusText(item.status),
    isProcessing: hasProcessingStatus,
  };
}

function _formatBackgroundJobMeta(item) {
  // CPU/메모리 사용률은 일반 화면에 필요 없어 경과 시간만 보입니다.
  return item.elapsed ? `${item.elapsed}` : "";
}

function _syncPipelineActivityUI() {
  const badge = document.getElementById("statusBadge");
  const panel = document.getElementById("pipelineSummary");
  const active = _getActiveBackgroundJob();

  if (_latestRecordingState.isRecording) {
    if (panel) panel.style.display = "none";
    return;
  }

  if (_latestRecordingState.recordingError) {
    const errSessionId = _latestRecordingState.recordingError?.sessionId;
    const sessionResolved = Boolean(errSessionId && (
      _latestBackgroundJobs.some(j => j.session_id === errSessionId) ||
      _latestSessionItems.some(s => s.session_id === errSessionId && (s.status === "done" || s.status === "done_ko_only" || PROCESSING_STATUSES.has(s.status)))
    ));
    // 오류가 난 세션과 무관한 작업이 돌고 있다고 해서 오류 안내를 지우지 않습니다.
    if (sessionResolved) {
      _latestRecordingState.recordingError = null;
      if (chrome?.runtime?.sendMessage) {
        chrome.runtime.sendMessage({ target: "background", type: "CLEAR_RECORDING_ERROR" }).catch(() => {});
      }
      const errorBanner = document.getElementById("recordingErrorBanner");
      if (errorBanner) errorBanner.hidden = true;
    } else {
      badge.textContent = "녹음 오류";
      badge.className = "status-badge error";
      if (panel) panel.style.display = "none";
      return;
    }
  }

  if (!active) {
    const isOffline = !document.getElementById("serverOfflineBanner")?.hidden;
    const live = _watchCardContext.liveState;
    const liveVisible = !_watchCardContext.hasRecordedSubtitleLoaded && live
      && (_isLiveTranslationRunning(live) || live.status === "done");
    badge.textContent = isOffline ? "서버 꺼짐" : liveVisible ? (live.passthrough ? "공식 자막" : "번역 자막") : "대기 중";
    badge.className = isOffline ? "status-badge error" : liveVisible ? "status-badge done" : "status-badge";
    if (panel) panel.style.display = "none";
    return;
  }

  const activeStatusText = active.status ? _formatStatusText(active.status) : "작업 중";
  badge.textContent = activeStatusText;
  badge.className = "status-badge processing";

  if (!panel) return;

  const titleEl = document.getElementById("pipelineSummaryTitle");
  const statusEl = document.getElementById("pipelineSummaryStatus");
  const detailEl = document.getElementById("pipelineSummaryDetail");
  const metaEl = document.getElementById("pipelineSummaryMeta");
  const progressWrapEl = document.getElementById("pipelineSummaryProgress");
  const fillEl = document.getElementById("pipelineSummaryFill");
  const pctEl = document.getElementById("pipelineSummaryPct");

  titleEl.textContent = active.title || active.session_id || "자막 파이프라인";
  statusEl.textContent = activeStatusText;
  detailEl.textContent = active.detail || activeStatusText;
  metaEl.textContent = _formatBackgroundJobMeta(active);

  if (active.progress != null && Number.isFinite(Number(active.progress))) {
    const pct = Math.max(0, Math.min(100, Number(active.progress)));
    progressWrapEl.style.display = "flex";
    fillEl.style.width = `${pct}%`;
    pctEl.textContent = `${pct}%`;
  } else {
    progressWrapEl.style.display = "none";
    fillEl.style.width = "0%";
    pctEl.textContent = "";
  }

  panel.style.display = "block";
}

function _formatSessionMeta(item) {
  const parts = [];

  // 재생 시간
  if (item.duration_seconds) {
    const totalSec = Math.round(item.duration_seconds);
    const hours = Math.floor(totalSec / 3600);
    const minutes = Math.floor((totalSec % 3600) / 60);
    if (hours > 0) {
      parts.push(`${hours}시간 ${minutes}분`);
    } else {
      const seconds = totalSec % 60;
      parts.push(`${minutes}분 ${seconds}초`);
    }
  }

  // 청크 수
  parts.push(`청크: ${item.chunk_count}개`);

  return parts.join(" | ");
}

function _serverErrorMessage(error, fallback) {
  // 서버 다운 시 fetch TypeError("Failed to fetch")가 그대로 화면에 나가면
  // 원인을 알 수 없습니다. 네트워크 실패만 한글로 바꾸고, 서버가 준 문구는
  // 그대로 보여줍니다.
  const raw = error?.message ?? error;
  const message = typeof raw === "string" ? raw : "";
  if (/failed to fetch|networkerror|err_connection|err_failed|err_network/i.test(message)) {
    return "지마쿠 서버에 연결할 수 없습니다. 서버를 가동한 뒤 다시 시도해 주세요.";
  }
  return message || fallback;
}

function _sessionErrorDetailHtml(item) {
  if (item.status !== "error" || !item.detail) return "";
  return `<div class="session-error-detail" tabindex="0">${escapeHtml(item.detail)}</div>`;
}

let _lastSessionListHtml = "";
let _lastBackgroundJobsHtml = "";

// 앞 요청이 끝나기 전에는 새 요청을 보내지 않고 같은 결과를 함께 기다립니다.
// 응답이 늦어도 요청이 쌓이지 않고, 순서가 뒤바뀐 낡은 응답이 덮어쓰지 않습니다.
let _sessionListPromise = null;
function refreshSessionList() {
  if (!_sessionListPromise) {
    _sessionListPromise = _refreshSessionListOnce().finally(() => {
      _sessionListPromise = null;
    });
  }
  return _sessionListPromise;
}

async function _refreshSessionListOnce() {
  const apiBase = await getApiBase();
  const listEl = document.getElementById("sessionList");
  try {
    const response = await fetchWithTimeout(`${apiBase}/api/recording/list`, { cache: "no-store" });
    if (!response.ok) {
      throw new Error(`녹음 기록 조회 실패 (${response.status})`);
    }
    const items = await response.json();
    // 배너는 팝업을 열 때만 검사했기 때문에 서버가 뒤늦게 켜져도 "서버 꺼짐"이 남았습니다.
    if (!document.getElementById("serverOfflineBanner")?.hidden) {
      checkBackendConnection();
    }
    const recordingOnlyItems = (Array.isArray(items) ? items : []).filter(
      item => !String(item?.session_id || "").startsWith("live_"),
    );
    _latestSessionItems = recordingOnlyItems;
    await refreshBackgroundJobs();

    if (_latestSessionItems.length === 0) {
      const emptyHtml = '<p class="empty-message">녹음을 시작하면 여기에 진행 상태가 표시됩니다.</p>';
      if (_lastSessionListHtml !== emptyHtml) {
        listEl.innerHTML = emptyHtml;
        _lastSessionListHtml = emptyHtml;
      }
      return;
    }

    const nextHtml = _latestSessionItems.map(item => {
      const { statusClass, statusText, isProcessing } = _getSessionDisplayState(item);
      const titlePending = !item.title || JimakuVideoState.isAdPlaceholderTitle(item.title);
      const sessionTitle = titlePending
        ? (item.status === "recording" ? "제목 확인 중" : "제목 미확인")
        : item.title;
      const editTitleHtml = titlePending && item.status !== "recording"
        ? `<button type="button" class="btn-edit-session-title" data-session-id="${escapeHtml(item.session_id)}" aria-label="녹음 제목 입력">제목 입력</button>`
        : "";

      // 프로그레스 바 + detail (처리 중인 세션만)
      // 진행률은 숫자로 클램프합니다. 서버 문자열이 그대로 style에 들어가면
      // 깨지거나 주입 통로가 됩니다.
      const rawProgress = item.progress == null ? NaN : Number(item.progress);
      const clampedProgress = Number.isFinite(rawProgress) ? Math.max(0, Math.min(100, rawProgress)) : null;
      let progressHtml = "";
      if (isProcessing && (clampedProgress != null || item.detail)) {
        const detail = item.detail || statusText;
        progressHtml = `
          <div class="progress-section">
            <div class="progress-detail">${escapeHtml(detail)}</div>
            ${clampedProgress != null ? `
            <div class="progress-bar">
              <div class="progress-fill" style="width: ${clampedProgress}%"></div>
            </div>
            <div class="progress-pct">${clampedProgress}%</div>
            ` : ""}
          </div>
        `;
      }

      // 오류·미완성·자동 처리 꺼짐 세션에 대해 재시작 버튼 렌더링 (완료 세션은 미노출)
      let retryBtnHtml = "";
      const isStaleProcessing = PROCESSING_STATUSES.has(item.status)
        && _backgroundJobsLoaded
        && !_isSessionReportedActive(item.session_id);
      if (item.status === "error" || item.status === "incomplete" || item.status === "ready" || isStaleProcessing) {
        retryBtnHtml = `
          <button type="button" class="btn-retry-session" data-session-id="${escapeHtml(item.session_id)}" title="중단된 지점부터 이어서 다시 시도">
            ${RETRY_BUTTON_INNER_HTML}
          </button>
        `;
      }

      return `
        <div class="session-item ${isProcessing ? 'session-item--active' : ''}">
          <div class="session-item-header">
            <div class="item-info">
              <div class="item-title" title="${escapeHtml(sessionTitle)}">${escapeHtml(sessionTitle)}</div>
              <div class="item-meta">${_formatSessionMeta(item)} ${editTitleHtml}</div>
            </div>
            <div class="session-item-actions">
              ${retryBtnHtml}
              <span class="item-status ${statusClass}">${escapeHtml(statusText)}</span>
            </div>
          </div>
          ${progressHtml}
          ${_sessionErrorDetailHtml(item)}
        </div>
      `;
    }).join("");

    // 내용이 바뀐 경우에만 DOM을 교체해 오류 문구 스크롤·텍스트 선택·트랜지션이 3초마다 끊기지 않게 합니다.
    if (nextHtml !== _lastSessionListHtml) {
      listEl.innerHTML = nextHtml;
      _lastSessionListHtml = nextHtml;
    }

  } catch (e) {
    _latestSessionItems = [];
    const errorHtml = `<p class="empty-message">${escapeHtml(_serverErrorMessage(e, "녹음 기록을 불러오지 못했습니다"))}</p>`;
    if (_lastSessionListHtml !== errorHtml) {
      listEl.innerHTML = errorHtml;
      _lastSessionListHtml = errorHtml;
    }
    // fetch 의 네트워크 실패는 TypeError 입니다. 팝업을 연 채 서버가 꺼지면 배너를 띄웁니다.
    if (e instanceof TypeError && document.getElementById("serverOfflineBanner")?.hidden) {
      checkBackendConnection();
    }
    await refreshBackgroundJobs();
  }
}

let _backgroundJobsPromise = null;
function refreshBackgroundJobs() {
  if (!_backgroundJobsPromise) {
    _backgroundJobsPromise = _refreshBackgroundJobsOnce().finally(() => {
      _backgroundJobsPromise = null;
    });
  }
  return _backgroundJobsPromise;
}

async function _refreshBackgroundJobsOnce() {
  const apiBase = await getApiBase();
  const listEl = document.getElementById("backgroundJobList");
  if (!listEl) return;

  try {
    const response = await fetchWithTimeout(`${apiBase}/api/recording/background-jobs`, { cache: "no-store" });
    if (!response.ok) {
      throw new Error(`백그라운드 작업 조회 실패 (${response.status})`);
    }
    const items = await response.json();
    const jobs = Array.isArray(items) ? items : [];
    _latestBackgroundJobs = jobs;
    _backgroundJobsLoaded = true;
    _syncPipelineActivityUI();

    if (jobs.length === 0) {
      const emptyHtml = '<p class="empty-message">실행 중인 자막 백그라운드 작업이 없습니다</p>';
      if (_lastBackgroundJobsHtml !== emptyHtml) {
        listEl.innerHTML = emptyHtml;
        _lastBackgroundJobsHtml = emptyHtml;
      }
      return;
    }

    const nextHtml = jobs.map(item => {
      const title = item.title || item.session_id || "자막 작업";
      const meta = _formatBackgroundJobMeta(item);
      const progress = Number.isFinite(item.progress) ? Math.max(0, Math.min(100, Number(item.progress))) : null;
      const progressHtml = progress != null ? `
        <div class="progress-section">
          <div class="progress-detail">${escapeHtml(item.detail || "")}</div>
          <div class="progress-bar">
            <div class="progress-fill" style="width: ${progress}%"></div>
          </div>
          <div class="progress-pct">${progress}%</div>
        </div>
      ` : `
        <div class="progress-section">
          <div class="progress-detail">${escapeHtml(item.detail || "")}</div>
        </div>
      `;
      return `
        <div class="session-item session-item--active background-job-item">
          <div class="session-item-header">
            <div class="item-info">
              <div class="item-title">${escapeHtml(title)}</div>
              <div class="item-meta">${escapeHtml(meta || "진행 중")}</div>
            </div>
            <span class="item-status processing">작업 중</span>
          </div>
          ${progressHtml}
        </div>
      `;
    }).join("");
    if (nextHtml !== _lastBackgroundJobsHtml) {
      listEl.innerHTML = nextHtml;
      _lastBackgroundJobsHtml = nextHtml;
    }
  } catch (e) {
    const errorHtml = `<p class="empty-message">${escapeHtml(_serverErrorMessage(e, "백그라운드 작업 정보를 가져올 수 없습니다"))}</p>`;
    if (_lastBackgroundJobsHtml !== errorHtml) {
      listEl.innerHTML = errorHtml;
      _lastBackgroundJobsHtml = errorHtml;
    }
  }
}

function _startBackgroundJobPolling() {
  if (backgroundJobPollTimer) return;
  backgroundJobPollTimer = setInterval(() => {
    // 백그라운드 작업 카드뿐 아니라 녹음 기록도 함께 갱신합니다.
    // stale 상태를 "중단됨"으로 표시한 뒤 목록 폴링이 멈춰 완료 상태와
    // 최신 청크 수를 영구히 놓치는 문제를 방지합니다.
    refreshSessionList().catch(() => {});
    // 3초마다 세션 목록은 새로 받는다. 백그라운드 작업의 OS 프로세스 스캔은
    // 서버 캐시가 이 간격보다 길다. 주기를 바꾸면 서버 TTL도 함께 본다.
    // docs/worknotes/background-job-polling.md
  }, 3000);
}

// ─── 자막 관리 ───

let _subtitleDataCache = null;
let _subtitleDataCachedAt = 0;
let _subtitleListSeq = 0;
// 탭에 들어올 때마다 Drive 폴더를 다시 훑지 않도록 목록을 이 시간 동안 재사용합니다.
const SUBTITLE_LIST_CACHE_TTL_MS = 30000;

async function refreshSubtitleList({ useCache = false, maxAgeMs = null } = {}) {
  await _loadWatchHistory();
  const langs = ["ja", "ko", "en", "zh"];

  let driveState;
  let mergedByLang;
  let localOkByLang;

  const cacheFresh = _subtitleDataCache
    && (maxAgeMs == null || Date.now() - _subtitleDataCachedAt < maxAgeMs);
  if (useCache && cacheFresh) {
    ({ driveState, mergedByLang, localOkByLang } = _subtitleDataCache);
  } else {
    // 요청이 겹칠 때 늦게 끝난 낡은 응답이 최신 목록을 덮지 못하게 번호를 매깁니다.
    const seq = ++_subtitleListSeq;
    driveState = await _getGDriveState();
    let driveFileMap = null;
    let driveMetadata = null;

    if (driveState.connected && driveState.folderId) {
      if (!driveState.metadataUrl) {
        // Drive 오류가 나도 로컬 자막 목록은 그려야 하므로 여기서 멈추지 않습니다.
        try {
          const foundUrl = await jimakuGDrive.findMetadataInFolder(driveState.folderId);
          if (foundUrl) {
            driveState.metadataUrl = foundUrl;
            chrome.storage.local.set({ gdriveMetadataUrl: foundUrl });
          }
        } catch (e) {
          console.warn("Google Drive 메타데이터 탐색 실패:", e);
        }
      }
      try {
        driveFileMap = await jimakuGDrive.scanSubtitleFiles(driveState.folderId);
      } catch (e) {
        console.warn("Google Drive 폴더 스캔 실패:", e);
      }
      if (driveState.metadataUrl) {
        try {
          driveMetadata = await jimakuGDrive.fetchMetadata(driveState.metadataUrl);
        } catch (e) {
          console.warn("Google Drive 메타데이터 로드 실패, URL 재탐색:", e);
          try {
            const freshUrl = await jimakuGDrive.findMetadataInFolder(driveState.folderId);
            if (freshUrl && freshUrl !== driveState.metadataUrl) {
              driveState.metadataUrl = freshUrl;
              chrome.storage.local.set({ gdriveMetadataUrl: freshUrl });
              driveMetadata = await jimakuGDrive.fetchMetadata(freshUrl);
            }
          } catch {
            // 재탐색도 실패 — metadata 없이 진행
          }
        }
      }
    }

    const apiBase = await getApiBase();
    // 4개 언어 목록을 병렬 요청해 자막 탭 진입·갱신 지연 시간을 줄입니다.
    const localResults = await Promise.all(
      langs.map(async (lang) => {
        try {
          const response = await fetchWithTimeout(`${apiBase}/api/subtitles/list?language=${lang}`);
          if (response.ok) {
            const data = await response.json();
            return { lang, subs: data.subtitles || [], ok: true };
          }
        } catch {
          // 백엔드 미연결
        }
        return { lang, subs: [], ok: false };
      }),
    );

    mergedByLang = {};
    localOkByLang = {};
    for (const { lang, subs: localSubs, ok: localOk } of localResults) {
      localOkByLang[lang] = localOk;
      let driveSubs = [];
      if (driveFileMap) {
        driveSubs = _buildDriveSubtitleList(driveFileMap[lang] || [], driveMetadata || {}, lang);
      } else if (driveState.connected && driveState.metadataUrl && driveMetadata) {
        driveSubs = jimakuGDrive.getSubtitleList(driveMetadata, lang) || [];
      }

      const driveFilenames = new Set(driveSubs.map(s => s.filename));
      const driveFileByFilename = new Map(driveSubs.map(s => [s.filename, s]));
      const localFilenames = new Set(localSubs.map(s => s.filename));
      const merged = [];

      for (const localSub of localSubs) {
        const existsOnDrive = driveFilenames.has(localSub.filename);
        const driveSub = existsOnDrive ? driveFileByFilename.get(localSub.filename) : null;
        merged.push({
          ...localSub,
          _source: "local",
          hasLocal: true,
          hasCloud: existsOnDrive,
          download_url: driveSub ? driveSub.download_url : null,
        });
      }
      for (const driveSub of driveSubs) {
        if (localFilenames.has(driveSub.filename)) continue;
        merged.push({
          ...driveSub,
          _source: "gdrive",
          hasLocal: false,
          hasCloud: true,
        });
      }

      for (const item of merged) {
        const sid = (item.session_id || item.filename || "").replace(/\.srt$/i, "");
        if (sid && !_catalogMetaBySessionId.has(sid)) {
          _catalogMetaBySessionId.set(sid, {
            title: _getSubtitleCatalog(item).title,
            url: item.url || "",
            duration_seconds: item.duration_seconds || null,
          });
        }
      }
      mergedByLang[lang] = merged;
    }

    if (seq !== _subtitleListSeq) return;
    _subtitleDataCache = { driveState, mergedByLang, localOkByLang };
    _subtitleDataCachedAt = Date.now();
  }

  let resultCount = 0;
  let visibleTracks = 0;
  for (const lang of langs) {
    const listEl = document.getElementById(`${lang}SubtitleList`);
    if (!listEl) continue;
    const merged = mergedByLang[lang] || [];
    const localOk = Boolean(localOkByLang[lang]);

    const sourceFiltered = _subtitleFilter === "all" ? merged
      : _subtitleFilter === "local" ? merged.filter(s => s.hasLocal)
      : merged.filter(s => s.hasCloud);
    const searchFiltered = _filterSubtitleBySearch(sourceFiltered);
    const filtered = _subtitleViewMode === "watched"
      ? searchFiltered.filter(s => Boolean(_getWatchRecordForSubtitle(s)))
      : searchFiltered;

    // 성공적으로 조회한 빈 언어만 접고, 조회 오류는 결과가 없어도 남겨 둡니다.
    const section = listEl.closest?.(".section");
    const count = document.getElementById(`${lang}Count`);
    const showTrack = filtered.length > 0 || !localOk;
    if (section) section.hidden = !showTrack;
    if (count) count.textContent = filtered.length ? String(filtered.length) : "";
    if (showTrack) visibleTracks++;
    resultCount += filtered.length;
    if (filtered.length === 0) {
      const msg = _subtitleViewMode === "watched" && merged.length > 0
        ? (_subtitleSearchQuery ? "검색된 시청 기록이 없습니다" : "아직 시청한 자막 기록이 없습니다")
        : sourceFiltered.length === 0 && merged.length > 0
          ? `${_subtitleFilter === "local" ? "로컬" : "클라우드"} 자막이 없습니다`
          : sourceFiltered.length > 0 && _subtitleSearchQuery
            ? "검색 결과가 없습니다"
          : (!localOk && !driveState.connected ? "서버에 연결할 수 없습니다" : "아직 불러올 자막이 없습니다. 영상 파일 자막화나 녹음으로 먼저 만들어 주세요.");
      listEl.innerHTML = `<p class="empty-message">${msg}</p>`;
      continue;
    }

    _renderSubtitleItems(listEl, filtered, lang);
  }

  const count = document.getElementById("resultCount");
  const empty = document.getElementById("emptyLibrary");
  if (count) count.textContent = `${resultCount}개`;
  if (empty) {
    empty.hidden = visibleTracks > 0;
    empty.textContent = _subtitleSearchQuery ? "검색 결과가 없습니다. 다른 작품명이나 라벨로 찾아보세요."
      : _subtitleViewMode === "watched" ? "조건에 맞는 시청 기록이 없습니다."
      : _subtitleFilter === "gdrive" && !driveState.connected ? "설정에서 Google Drive를 연결하면 클라우드 자막이 표시됩니다."
      : _subtitleFilter !== "all" ? "이 위치에 자막이 없습니다. ‘전체’를 선택해 보세요."
      : "자막이 없습니다. 영상 파일이나 한국어 SRT로 첫 자막을 만들어 보세요.";
  }

  // 활성 자막 마커 복원 및 최근 시청 패널 갱신
  await _restoreActiveSubtitleMarker();
  await _renderRecentWatchPanel();
  await _renderWatchCardResume();
}

/**
 * 폴더 스캔 결과 + metadata를 합쳐서 자막 목록을 생성합니다.
 * 스캔에 있는 파일만 포함 (stale URL 자동 제거).
 * 스캔의 download URL을 사용 (항상 최신 파일 ID 기반).
 */
function _buildDriveSubtitleList(scanFiles, metadata, lang) {
  return scanFiles.map(file => {
    const sessionId = file.filename.replace(".srt", "");
    const meta = metadata[sessionId] || {};

    // metadata에 제목이 없으면 파일명에서 날짜라도 추출
    let title = meta.title || null;
    let createdAt = meta.created_at || null;
    let updatedAt = meta.updated_at || file.modifiedTime || null;
    if (!title && !createdAt && !updatedAt) {
      updatedAt = _parseDateFromFilename(sessionId);
    }

    return {
      filename: file.filename,
      language: lang,
      session_id: sessionId,
      title,
      program_name: meta.program_name || null,
      episode_label: meta.episode_label || null,
      labels: Array.isArray(meta.labels) ? meta.labels : [],
      url: meta.url || null,
      duration_seconds: meta.duration_seconds || null,
      subtitle_sync_offset_seconds: meta.subtitle_sync_offset_seconds != null
        && Number.isFinite(Number(meta.subtitle_sync_offset_seconds))
        ? Number(meta.subtitle_sync_offset_seconds)
        : null,
      updated_at: updatedAt,
      created_at: createdAt,
      size_bytes: file.size || null,
      download_url: file.downloadUrl, // 폴더 스캔 기반 (항상 유효)
    };
  });
}

/**
 * 세션 ID 형식(YYYYMMDD_HHMMSS_xxxxxx)에서 날짜를 추출합니다.
 */
function _parseDateFromFilename(sessionId) {
  const match = sessionId.match(/^(\d{4})(\d{2})(\d{2})_(\d{2})(\d{2})(\d{2})_/);
  if (!match) return null;
  const [, y, mo, d, h, mi, s] = match;
  return `${y}-${mo}-${d}T${h}:${mi}:${s}`;
}

/**
 * title이 없을 때 파일명에서 읽기 좋은 제목을 생성합니다.
 * "20260210_130050_8e5795.srt" → "녹음 2026.02.10 13:00"
 */
function _formatFallbackTitle(filename) {
  const stem = filename.replace(/\.srt$/, "");
  const match = stem.match(/^(\d{4})(\d{2})(\d{2})_(\d{2})(\d{2})(\d{2})_/);
  if (!match) return filename;
  const [, y, mo, d, h, mi] = match;
  return `녹음 ${y}.${mo}.${d} ${h}:${mi}`;
}

/**
 * Google Drive 연결 상태를 chrome.storage에서 가져옵니다.
 */
function _getGDriveState() {
  return new Promise((resolve) => {
    chrome.storage.local.get(["gdriveMetadataUrl", "gdriveConnected", "gdriveFolderId"], (result) => {
      resolve({
        connected: result.gdriveConnected === true,
        metadataUrl: result.gdriveMetadataUrl || "",
        folderId: result.gdriveFolderId || "",
      });
    });
  });
}

function _renderSubtitleItems(listEl, items, lang) {
  if (_subtitleViewMode === "grouped") {
    const groups = _groupSubtitleItems(items);
    const isSearchMode = Boolean(_subtitleSearchQuery.trim());
    listEl.innerHTML = groups.map(([groupName, groupItems]) => {
      const groupId = `${lang}:${groupName}`;
      const isOpen = isSearchMode || _subtitleGroupState[groupId] === true;
      const body = _sortSubtitleItems(groupItems, "title")
        .map(sub => _renderSubtitleItem(sub, lang))
        .join("");
      const groupMetaText = _buildGroupWatchSummary(groupItems);
      return `
        <div class="subtitle-group${isOpen ? "" : " is-collapsed"}" data-group-id="${escapeHtml(groupId)}">
          <button class="subtitle-group-header" type="button" data-group-id="${escapeHtml(groupId)}" aria-expanded="${isOpen ? "true" : "false"}">
            <span class="subtitle-group-title">${escapeHtml(groupName)}</span>
            <span class="subtitle-group-meta">${escapeHtml(groupMetaText)}</span>
            <span class="subtitle-group-chevron">${isOpen ? "▾" : "▸"}</span>
          </button>
          <div class="subtitle-group-body"${isOpen ? "" : " hidden"}>${body}</div>
        </div>
      `;
    }).join("");
  } else {
    listEl.innerHTML = _sortSubtitleItems(items, _subtitleViewMode)
      .map(sub => _renderSubtitleItem(sub, lang))
      .join("");
  }
}

function _toggleSubtitleGroup(headerBtn) {
  const groupEl = headerBtn.closest(".subtitle-group");
  if (!groupEl) return;

  const groupId = headerBtn.dataset.groupId || groupEl.dataset.groupId || "";
  const bodyEl = groupEl.querySelector(".subtitle-group-body");
  const chevronEl = headerBtn.querySelector(".subtitle-group-chevron");
  const nextOpen = headerBtn.getAttribute("aria-expanded") !== "true";

  if (groupId) {
    _subtitleGroupState[groupId] = nextOpen;
  }
  headerBtn.setAttribute("aria-expanded", nextOpen ? "true" : "false");
  groupEl.classList.toggle("is-collapsed", !nextOpen);
  if (bodyEl) {
    bodyEl.hidden = !nextOpen;
  }
  if (chevronEl) {
    chevronEl.textContent = nextOpen ? "▾" : "▸";
  }
}

function _renderSubtitleItem(sub, lang) {
  const catalog = _getSubtitleCatalog(sub);
  const meta = formatSubtitleMeta(sub);
  const isCloud = sub.hasCloud === true;
  const driveAttr = (!sub.hasLocal && _isAllowedDriveUrl(sub.download_url))
    ? `data-source="gdrive" data-download-url="${escapeHtml(sub.download_url)}"`
    : `data-source="local"`;
  const urlAttr = sub.url ? `data-url="${escapeHtml(sub.url)}"` : "";
  const titleAttr = catalog.title ? `data-title="${escapeHtml(catalog.title)}"` : "";
  const labelsAttr = catalog.labels.length > 0
    ? `data-labels="${escapeHtml(catalog.labels.join('|'))}"`
    : "";
  const syncOffsetAttr = sub.subtitle_sync_offset_seconds != null
    && Number.isFinite(Number(sub.subtitle_sync_offset_seconds))
    ? `data-sync-offset="${Number(sub.subtitle_sync_offset_seconds)}"`
    : "";
  const sessionId = sub.session_id || sub.filename.replace(/\.srt$/i, "");
  const updatedAt = sub.updated_at || sub.created_at || "";
  const watchRec = _getWatchRecordForSubtitle(sub);
  const watchSummary = watchRec ? _computeWatchSummary(watchRec, sub.duration_seconds) : null;

  const tags = [];
  if (_subtitleViewMode !== "grouped" && catalog.programName) {
    tags.push(`<span class="item-tag item-tag--program">${escapeHtml(catalog.programName)}</span>`);
  }
  if (catalog.episodeLabel) {
    tags.push(`<span class="item-tag">${escapeHtml(catalog.episodeLabel)}</span>`);
  }
  for (const label of catalog.labels) {
    if (label === catalog.programName || label === catalog.episodeLabel) continue;
    tags.push(`<span class="item-tag">#${escapeHtml(label)}</span>`);
  }

  const watchBadgeHtml = watchSummary
    ? `<span class="watch-status-badge ${watchSummary.completed ? "watch-status-badge--done" : "watch-status-badge--progress"}" title="${escapeHtml(watchSummary.detailLine)}">${escapeHtml(watchSummary.badgeText)}</span>`
    : "";
  const watchMetaHtml = watchSummary
    ? `<div class="item-watch-meta" title="${escapeHtml(watchSummary.detailLine)}">${escapeHtml(watchSummary.detailLine)}</div>`
    : "";
  const watchQuoteHtml = watchSummary?.lastCueText
    ? `<div class="item-watch-quote" title="마지막으로 표시된 대사">"${escapeHtml(watchSummary.lastCueText)}"</div>`
    : "";
  const watchBarHtml = watchSummary && watchSummary.pct > 0
    ? `<div class="item-watch-bar" aria-hidden="true"><div class="item-watch-bar__fill${watchSummary.completed ? " item-watch-bar__fill--done" : ""}" style="width:${Math.max(4, watchSummary.pct)}%"></div></div>`
    : "";
  const seekTargetUrl = sub.url || watchRec?.url || "";
  const subActionsHtml = watchSummary
    ? `<div class="subtitle-item-subactions">
        ${watchSummary.resumeSeconds >= 15
          ? `<button type="button" class="btn-watch-mini btn-watch-mini--accent btn-watch-seek" data-session-id="${escapeHtml(sessionId)}" data-position="${watchSummary.resumeSeconds}" data-url="${escapeHtml(seekTargetUrl)}" title="마지막 시청 위치(${escapeHtml(watchSummary.resumeClock)})로 바로 이동">⏩ ${escapeHtml(watchSummary.resumeClock)}</button>`
          : ""}
        <button type="button" class="btn-watch-mini btn-watch-reset" data-session-id="${escapeHtml(sessionId)}" title="이 자막의 시청 기록 초기화">↺</button>
      </div>`
    : "";

  return `
    <div class="subtitle-item subtitle-item--rich">
      <div class="item-info">
        <div class="subtitle-item-title-row">
          <div class="item-title">${escapeHtml(catalog.title)}</div>
          ${watchBadgeHtml}
          <span class="active-subtitle-badge" hidden>현재 적용 중</span>
        </div>
        <div class="item-meta">${escapeHtml(meta)}${isCloud ? " | 클라우드" : ""}</div>
        ${watchMetaHtml}
        ${watchQuoteHtml}
        ${tags.length > 0 ? `<div class="item-tags">${tags.join("")}</div>` : ""}
        ${watchBarHtml}
      </div>
      <div class="subtitle-item-actions">
        <button class="btn btn-small btn-load"
          data-lang="${lang}"
          data-filename="${escapeHtml(sub.filename)}"
          data-session-id="${escapeHtml(sessionId)}"
          data-updated-at="${escapeHtml(updatedAt)}"
          ${urlAttr}
          ${titleAttr}
          ${labelsAttr}
          ${syncOffsetAttr}
          ${driveAttr}>
          자막 표시
        </button>
        ${subActionsHtml}
      </div>
    </div>
  `;
}

// ─── 자막 시청 기록 (언제·어떤 자막·어디까지) 헬퍼 ───

async function _loadWatchHistory() {
  try {
    const stored = await chrome.storage.local.get(WATCH_HISTORY_STORAGE_KEY);
    _watchHistoryCache = stored?.[WATCH_HISTORY_STORAGE_KEY] || {};
  } catch {
    _watchHistoryCache = {};
  }
  return _watchHistoryCache;
}

function _getWatchRecordForSubtitle(sub) {
  if (!sub) return null;
  const sid = String(sub.session_id || sub.filename || "").trim().replace(/\.srt$/i, "");
  if (!sid) return null;
  const rec = _watchHistoryCache?.[sid];
  if (!rec || rec.clearedAt) return null;
  return rec;
}

function _formatWatchDurationClock(seconds) {
  const s = Math.max(0, Math.floor(Number(seconds) || 0));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const r = s % 60;
  if (h > 0) {
    return `${h}:${String(m).padStart(2, "0")}:${String(r).padStart(2, "0")}`;
  }
  return `${m}:${String(r).padStart(2, "0")}`;
}

function _formatRelativeWatchDate(isoStr, nowMs = Date.now()) {
  const ts = Date.parse(isoStr || "");
  if (!Number.isFinite(ts)) return "";
  const diffSec = Math.max(0, Math.floor((nowMs - ts) / 1000));
  if (diffSec < 90) return "방금 전";
  if (diffSec < 3600) return `${Math.floor(diffSec / 60)}분 전`;

  const d = new Date(ts);
  const now = new Date(nowMs);
  const hh = String(d.getHours()).padStart(2, "0");
  const mm = String(d.getMinutes()).padStart(2, "0");

  const startOfToday = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
  const startOfYesterday = startOfToday - 86400000;
  if (ts >= startOfToday) return `오늘 ${hh}:${mm}`;
  if (ts >= startOfYesterday) return `어제 ${hh}:${mm}`;

  const mo = String(d.getMonth() + 1).padStart(2, "0");
  const day = String(d.getDate()).padStart(2, "0");
  if (d.getFullYear() === now.getFullYear()) return `${mo}.${day} ${hh}:${mm}`;
  return `${d.getFullYear()}.${mo}.${day}`;
}

function _formatDisplayedMinutes(totalSeconds) {
  const sec = Math.max(0, Math.round(Number(totalSeconds) || 0));
  if (sec < 10) return "";
  if (sec < 60) return `${sec}초 표시`;
  if (sec < 3600) return `${Math.round(sec / 60)}분 표시`;
  const h = Math.floor(sec / 3600);
  const m = Math.round((sec % 3600) / 60);
  return m > 0 ? `${h}시간 ${m}분 표시` : `${h}시간 표시`;
}

function _computeWatchSummary(rec, fallbackDurationSeconds = null) {
  if (!rec) return null;
  const maxPos = Math.max(0, Math.floor(Number(rec.maxPositionSeconds) || 0));
  const lastPos = Math.max(0, Math.floor(Number(rec.lastPositionSeconds) || 0));
  const bestPos = Math.max(maxPos, lastPos);
  const resumeSec = lastPos > 0 ? lastPos : bestPos;
  const dur = Math.max(0, Math.round(Number(rec.durationSeconds) || Number(fallbackDurationSeconds) || 0));
  const ratioFromDur = dur > 0 ? Math.min(1, bestPos / dur) : 0;
  const ratio = Math.max(ratioFromDur, Math.min(1, Math.max(0, Number(rec.progressRatio) || 0)));
  const pct = Math.min(100, Math.round(ratio * 100));
  const resumePct = dur > 0 ? Math.min(100, Math.round((resumeSec / dur) * 100)) : pct;
  const completed = Boolean(rec.completed || pct >= 90);
  const resumeClock = _formatWatchDurationClock(resumeSec);
  const durClock = dur > 0 ? _formatWatchDurationClock(dur) : "";

  const badgeText = completed
    ? "✓ 시청 완료"
    : resumeSec > 0
      ? `▶ ${resumeClock}${resumePct > 0 ? ` (${resumePct}%)` : ""}`
      : "열람함";

  const whenText = _formatRelativeWatchDate(rec.lastWatchedAt);
  const parts = [];
  if (whenText) parts.push(`${whenText} 시청`);
  if (resumeSec > 0 && dur > 0) {
    parts.push(`${resumeClock} / ${durClock} (${resumePct}%)`);
    if (resumePct < pct) parts.push(`최고 ${pct}%`);
  } else if (resumeSec > 0) {
    parts.push(`위치 ${resumeClock}`);
  }
  const cueCount = Number(rec.displayedCueCount) || 0;
  const totalCues = Number(rec.totalCues) || 0;
  if (cueCount > 0 && totalCues > 0) {
    parts.push(`대사 ${cueCount}/${totalCues}`);
  }
  const dispText = _formatDisplayedMinutes(rec.totalDisplayedSeconds);
  if (dispText) parts.push(dispText);

  return {
    completed,
    pct,
    resumePct,
    resumeSeconds: resumeSec,
    resumeClock,
    durationSeconds: dur,
    whenText,
    badgeText,
    detailLine: parts.join(" · ") || "시청 기록 있음",
    lastCueText: String(rec.lastCueText || "").trim(),
  };
}

function _buildGroupWatchSummary(groupItems) {
  if (!Array.isArray(groupItems) || groupItems.length === 0) return "0개";
  let watchedCount = 0;
  let latestItem = null;
  let latestRec = null;
  let latestTs = 0;

  for (const item of groupItems) {
    const rec = _getWatchRecordForSubtitle(item);
    if (!rec) continue;
    watchedCount += 1;
    const ts = Date.parse(rec.lastWatchedAt || "") || 0;
    if (ts >= latestTs) {
      latestTs = ts;
      latestItem = item;
      latestRec = rec;
    }
  }
  if (watchedCount === 0) return `${groupItems.length}개`;

  let latestSuffix = "";
  if (latestItem && latestRec) {
    const cat = _getSubtitleCatalog(latestItem);
    const ep = cat.episodeLabel || cat.title.slice(0, 12);
    const summary = _computeWatchSummary(latestRec, latestItem.duration_seconds);
    if (summary) {
      latestSuffix = summary.completed
        ? ` · 최근 ${ep} 완주`
        : summary.pct > 0
          ? ` · 최근 ${ep} ${summary.pct}%`
          : ` · 최근 ${ep}`;
    }
  }
  return `${watchedCount}/${groupItems.length}개 시청${latestSuffix}`;
}

function _getSortedWatchHistoryEntries() {
  return Object.values(_watchHistoryCache || {})
    .filter((rec) => rec && !rec.clearedAt && rec.id)
    .sort((a, b) => (Date.parse(b.lastWatchedAt || "") || 0) - (Date.parse(a.lastWatchedAt || "") || 0));
}

async function _renderRecentWatchPanel() {
  const panel = document.getElementById("recentWatchPanel");
  if (!panel) return;
  const entries = _getSortedWatchHistoryEntries();
  if (entries.length === 0) {
    panel.hidden = true;
    return;
  }

  const latest = entries[0];
  const catalogFallback = _catalogMetaBySessionId.get(latest.id) || {};
  const summary = _computeWatchSummary(latest, catalogFallback.duration_seconds);
  if (!summary) {
    panel.hidden = true;
    return;
  }

  const displayTitle = latest.title || catalogFallback.title || _formatFallbackTitle(latest.filename || latest.id);
  const targetUrl = latest.url || catalogFallback.url || "";

  document.getElementById("recentWatchWhen").textContent = summary.whenText || "";
  document.getElementById("recentWatchTitle").textContent = displayTitle;
  document.getElementById("recentWatchMeta").textContent = summary.detailLine;

  const quoteEl = document.getElementById("recentWatchQuote");
  if (quoteEl) {
    if (summary.lastCueText) {
      quoteEl.textContent = `"${summary.lastCueText}"`;
      quoteEl.hidden = false;
    } else {
      quoteEl.hidden = true;
    }
  }

  const barFill = document.getElementById("recentWatchBarFill");
  if (barFill) {
    barFill.style.width = `${Math.max(4, summary.pct)}%`;
  }

  const actionsEl = document.getElementById("recentWatchActions");
  if (actionsEl) {
    const btns = [];
    if (summary.resumeSeconds >= 15) {
      btns.push(
        `<button type="button" class="btn-watch-mini btn-watch-mini--accent" data-action="seek" data-session-id="${escapeHtml(latest.id)}" data-language="${escapeHtml(latest.language || "")}" data-position="${summary.resumeSeconds}" data-url="${escapeHtml(targetUrl)}">⏩ ${escapeHtml(summary.resumeClock)} 이어보기</button>`,
      );
    } else if (targetUrl) {
      btns.push(
        `<button type="button" class="btn-watch-mini btn-watch-mini--accent" data-action="seek" data-session-id="${escapeHtml(latest.id)}" data-language="${escapeHtml(latest.language || "")}" data-position="0" data-url="${escapeHtml(targetUrl)}">영상 열기</button>`,
      );
    }
    if (_subtitleViewMode !== "watched" && entries.length > 1) {
      btns.push(
        `<button type="button" class="btn-watch-mini" data-action="view-watched">시청기록 ${entries.length}개 보기</button>`,
      );
    }
    btns.push(
      `<button type="button" class="btn-watch-mini" data-action="reset" data-session-id="${escapeHtml(latest.id)}">↺ 기록 삭제</button>`,
    );
    actionsEl.innerHTML = btns.join("");
  }

  panel.hidden = false;
}

function _matchWatchEntryForTab(entries, tabUrl, tabTitle = "", activeSessionId = "") {
  if (!Array.isArray(entries) || entries.length === 0) return null;
  const normalize = (value) => {
    if (!value) return "";
    return typeof JimakuGDrive?.normalizeUrl === "function"
      ? JimakuGDrive.normalizeUrl(value)
      : String(value);
  };
  const sid = String(activeSessionId || "").trim().replace(/\.srt$/i, "");
  if (sid) {
    const byId = entries.find((entry) => entry.id === sid);
    if (byId) return byId;
  }
  const normalizedTab = normalize(tabUrl);
  if (!normalizedTab) return null;
  const sameUrl = entries.filter((entry) => {
    const url = entry.url || _catalogMetaBySessionId.get(entry.id)?.url || "";
    return normalize(url) === normalizedTab;
  });
  if (sameUrl.length === 1) return sameUrl[0];
  if (sameUrl.length > 1 && typeof JimakuGDrive?.extractEpisodeNumber === "function") {
    const tabEpisode = JimakuGDrive.extractEpisodeNumber(tabTitle || "");
    if (tabEpisode != null) {
      const byEpisode = sameUrl.filter((entry) => {
        const meta = _catalogMetaBySessionId.get(entry.id) || {};
        return JimakuGDrive.extractEpisodeNumber(
          entry.title || meta.title || entry.filename || "",
        ) === tabEpisode;
      });
      if (byEpisode.length === 1) return byEpisode[0];
    }
  }
  // 같은 URL에 여러 회차가 있고 제목으로도 구분할 수 없으면 "이 영상"이라고
  // 단정하지 않습니다(다른 회차의 시청 위치로 이동하는 사고 방지).
  return null;
}

async function _renderWatchCardResume() {
  const resumeEl = document.getElementById("watchCardResume");
  if (!resumeEl) return;
  if (!Object.keys(_watchHistoryCache || {}).length) {
    await _loadWatchHistory();
  }
  const entries = _getSortedWatchHistoryEntries();
  if (entries.length === 0) {
    resumeEl.hidden = true;
    return;
  }

  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  const tabUrl = tab?.url || "";
  const active = tab ? await _getActiveSubtitleForTab(tab) : null;
  const matchedForTab = _matchWatchEntryForTab(
    entries,
    tabUrl,
    tab?.title || "",
    active?.sessionId || active?.filename || "",
  );

  const targetEntry = matchedForTab || entries[0];
  const fallback = _catalogMetaBySessionId.get(targetEntry.id) || {};
  const summary = _computeWatchSummary(targetEntry, fallback.duration_seconds);
  if (!summary || summary.resumeSeconds < 15) {
    resumeEl.hidden = true;
    return;
  }

  const title = targetEntry.title || fallback.title || _formatFallbackTitle(targetEntry.filename || targetEntry.id);
  const url = targetEntry.url || fallback.url || "";
  const prefix = matchedForTab ? "이 영상" : `최근 시청 · ${title}`;
  const label = `${prefix}: ${summary.resumeClock}${summary.resumePct > 0 ? ` (${summary.resumePct}%)` : ""}${summary.whenText ? ` · ${summary.whenText}` : ""}`;

  resumeEl.innerHTML = `
    <span class="watch-card__resume-text" title="${escapeHtml(label)}">${escapeHtml(label)}</span>
    <button type="button" class="btn-watch-mini btn-watch-mini--accent" data-action="seek" data-position="${summary.resumeSeconds}" data-url="${escapeHtml(url)}" aria-label="${escapeHtml(label)} 이어보기">이어보기 ${escapeHtml(summary.resumeClock)}</button>
  `;
  resumeEl.hidden = false;
}

async function _handleWatchSeekAction(positionSeconds, targetUrl = "", loadBtn = null) {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  if (!tab?.id) return;

  const normTab = tab.url && typeof JimakuGDrive?.normalizeUrl === "function"
    ? JimakuGDrive.normalizeUrl(tab.url)
    : (tab.url || "");
  const normTarget = targetUrl && typeof JimakuGDrive?.normalizeUrl === "function"
    ? JimakuGDrive.normalizeUrl(targetUrl)
    : targetUrl;

  if (targetUrl && normTarget && normTab !== normTarget) {
    if (!_isHttpUrl(targetUrl)) {
      _showPopupToast("열 수 없는 영상 주소입니다.", true);
      return;
    }
    await chrome.tabs.create({ url: targetUrl });
    return;
  }

  if (loadBtn && !loadBtn.classList.contains("btn-active")) {
    await loadSubtitle(loadBtn.dataset.lang || "ja", loadBtn.dataset.filename || "", loadBtn);
    // loadSubtitle 은 내부 실패를 alert 로 처리하고 반환합니다. 실제 적용
    // 여부를 확인하지 않고 이동하면 실패 직후 영상만 점프합니다.
    const applied = await chrome.tabs.sendMessage(
      tab.id,
      { type: "GET_ACTIVE_SUBTITLE_STATE" },
      { frameId: 0 },
    ).catch(() => null);
    if (!applied?.loaded) {
      _showPopupToast("자막을 불러오지 못해 위치를 이동하지 않았습니다.", true);
      return;
    }
  }

  if (positionSeconds > 0) {
    try {
      const resp = await chrome.tabs.sendMessage(
        tab.id,
        { type: "SEEK_VIDEO_TO", positionSeconds: Number(positionSeconds) },
        { frameId: 0 },
      );
      if (resp?.status === "ok") {
        _showPopupToast(`${_formatWatchDurationClock(positionSeconds)} 위치로 이동했습니다.`);
      } else {
        _showPopupToast(resp?.error || "영상 위치를 이동할 수 없습니다.", true);
      }
    } catch {
      _showPopupToast("현재 탭에서 재생 중인 영상을 찾지 못했습니다.", true);
    }
  }
}

async function _resetWatchHistoryForSession(sessionId) {
  const sid = String(sessionId || "").trim().replace(/\.srt$/i, "");
  if (!sid) return;
  if (!confirm("이 자막의 시청 기록을 초기화할까요? 되돌릴 수 없습니다.")) return;
  try {
    const stored = await chrome.storage.local.get(WATCH_HISTORY_STORAGE_KEY);
    const map = { ...(stored?.[WATCH_HISTORY_STORAGE_KEY] || {}) };
    map[sid] = { id: sid, clearedAt: new Date().toISOString() };
    _watchHistoryCache = map;
    await chrome.storage.local.set({ [WATCH_HISTORY_STORAGE_KEY]: map });

    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    if (tab?.id) {
      chrome.tabs.sendMessage(tab.id, { type: "RESET_WATCH_HISTORY_SESSION", sessionId: sid }, { frameId: 0 }).catch(() => {});
    }
    _showPopupToast("시청 기록을 초기화했습니다.");
    await refreshSubtitleList();
  } catch (err) {
    _showPopupToast("시청 기록 초기화 실패: " + err.message, true);
  }
}

function _groupSubtitleItems(items) {
  const groups = new Map();

  for (const sub of items) {
    const programName = _getSubtitleCatalog(sub).programName || "기타";
    if (!groups.has(programName)) {
      groups.set(programName, []);
    }
    groups.get(programName).push(sub);
  }

  return [...groups.entries()].sort((a, b) => _compareText(a[0], b[0]));
}

function _sortSubtitleItems(items, mode = "title") {
  const sorted = [...items];

  if (mode === "watched") {
    sorted.sort((a, b) => {
      const aRec = _getWatchRecordForSubtitle(a);
      const bRec = _getWatchRecordForSubtitle(b);
      const aTime = Date.parse(aRec?.lastWatchedAt || "") || 0;
      const bTime = Date.parse(bRec?.lastWatchedAt || "") || 0;
      if (aTime !== bTime) return bTime - aTime;
      return _compareText(_getSubtitleCatalog(a).title, _getSubtitleCatalog(b).title);
    });
    return sorted;
  }

  if (mode === "recent") {
    sorted.sort((a, b) => {
      const aDate = new Date(a.updated_at || a.created_at || 0).getTime();
      const bDate = new Date(b.updated_at || b.created_at || 0).getTime();
      if (aDate !== bDate) return bDate - aDate;
      return _compareText(_getSubtitleCatalog(a).title, _getSubtitleCatalog(b).title);
    });
    return sorted;
  }

  sorted.sort((a, b) => _compareText(_getSubtitleCatalog(a).title, _getSubtitleCatalog(b).title));
  return sorted;
}

function _filterSubtitleBySearch(items) {
  const query = _subtitleSearchQuery.trim().toLowerCase();
  if (!query) return items;

  return items.filter(sub => {
    const catalog = _getSubtitleCatalog(sub);
    const host = _getUrlHost(sub.url);
    const watchRec = _getWatchRecordForSubtitle(sub);
    const watchSummary = watchRec ? _computeWatchSummary(watchRec, sub.duration_seconds) : null;
    const watchKeywords = watchSummary
      ? (watchSummary.completed ? "시청완료 완주 본자막 시청기록" : "시청중 이어보기 본자막 시청기록")
      : "미시청 안봄";
    const haystack = [
      sub.filename,
      catalog.title,
      catalog.programName,
      catalog.episodeLabel,
      host,
      watchKeywords,
      watchRec?.lastCueText || "",
      ...(catalog.labels || []),
    ]
      .filter(Boolean)
      .join(" ")
      .toLowerCase();
    return haystack.includes(query);
  });
}

function _getSubtitleCatalog(sub) {
  const title = sub.title || _formatFallbackTitle(sub.filename);
  const programName = sub.program_name || _extractProgramNameFromTitle(title);
  const episodeLabel = sub.episode_label || _extractEpisodeLabelFromTitle(title);
  const labels = _dedupeStrings([
    ...(Array.isArray(sub.labels) ? sub.labels : []),
    ..._extractBracketLabels(title),
  ]);

  return {
    title,
    programName,
    episodeLabel,
    labels,
  };
}

function _extractProgramNameFromTitle(title) {
  if (!title || /^녹음 \d{4}\./.test(title)) return "";
  const cleaned = title
    .replace(/^\s*\d+\.\s*/, "")
    .replace(/\s+\|\s+[^|]+$/, "")
    .trim();
  const match = cleaned.match(/^(.*?)\s+(?:EP\.?\s*\d+|제?\s*\d+\s*(?:화|회))(?:\s*[-:]\s*.*)?$/i);
  return (match?.[1] || cleaned).trim();
}

function _extractEpisodeLabelFromTitle(title) {
  if (!title) return "";
  const epMatch = title.match(/\bEP\.?\s*(\d+)\b/i);
  if (epMatch) return `EP${epMatch[1]}`;
  const hwahoeMatch = title.match(/\b(제\s*\d+\s*(?:화|회)|\d+\s*(?:화|회))\b/);
  return hwahoeMatch ? hwahoeMatch[1].replace(/\s+/g, "") : "";
}

function _extractBracketLabels(title) {
  return [...title.matchAll(/\[([^\[\]]+)\]/g)]
    .map(match => (match[1] || "").trim())
    .filter(Boolean);
}

function _dedupeStrings(values) {
  const deduped = [];
  const seen = new Set();
  for (const value of values) {
    const cleaned = (value || "").toString().trim();
    if (!cleaned) continue;
    const key = cleaned.toLowerCase();
    if (seen.has(key)) continue;
    seen.add(key);
    deduped.push(cleaned);
  }
  return deduped;
}

function _compareText(a, b) {
  return (a || "").localeCompare((b || ""), "ko", { numeric: true, sensitivity: "base" });
}

function _getUrlHost(url) {
  if (!url) return "";
  try {
    return new URL(url).hostname.replace("www.", "");
  } catch {
    return "";
  }
}

/**
 * 자막 메타데이터를 표시용 문자열로 포맷
 */
function formatSubtitleMeta(sub) {
  const parts = [];

  // 날짜 (updated_at 우선, 없으면 created_at)
  const displayAt = sub.updated_at || sub.created_at;
  if (displayAt) {
    const d = new Date(displayAt);
    const mm = String(d.getMonth() + 1).padStart(2, "0");
    const dd = String(d.getDate()).padStart(2, "0");
    const hh = String(d.getHours()).padStart(2, "0");
    const mi = String(d.getMinutes()).padStart(2, "0");
    parts.push(`${mm}/${dd} ${hh}:${mi}`);
  }

  // 길이
  if (sub.duration_seconds) {
    const totalSec = Math.round(sub.duration_seconds);
    const h = Math.floor(totalSec / 3600);
    const m = Math.floor((totalSec % 3600) / 60);
    const s = totalSec % 60;
    if (h > 0) {
      parts.push(`${h}시간 ${m}분`);
    } else if (m > 0) {
      parts.push(`${m}분 ${s}초`);
    } else {
      parts.push(`${s}초`);
    }
  }

  // URL 호스트명
  const host = _getUrlHost(sub.url);
  if (host) {
    parts.push(host);
  }

  // 파일 크기 (메타데이터가 없으면 파일 크기라도 표시)
  if (parts.length === 0 && sub.size_bytes && isFinite(sub.size_bytes)) {
    parts.push(`${(sub.size_bytes / 1024).toFixed(1)}KB`);
  }

  return parts.join(" | ") || "정보 없음";
}

/**
 * 자막 토글 핸들러
 * - "자막 표시" 클릭 → 자막 로드 (다른 표시 중인 자막은 자동 해제)
 * - "표시 중 ✓" 클릭 → 자막 해제
 */
async function handleSubtitleToggle(btn) {
  const isActive = btn.classList.contains("btn-active");

  if (isActive) {
    // 현재 표시 중인 자막을 해제
    await hideCurrentSubtitle(); // activeSubtitle도 함께 제거됨
    resetSubtitleButton(btn);
  } else {
    // 다른 표시 중인 자막이 있으면 먼저 해제
    resetAllSubtitleButtons();
    await loadSubtitle(btn.dataset.lang, btn.dataset.filename, btn);
  }
}

/**
 * 모든 자막 버튼을 "자막 표시" 상태로 초기화
 */
function resetAllSubtitleButtons() {
  document.querySelectorAll(".btn-load.btn-active").forEach(btn => {
    resetSubtitleButton(btn);
  });
}

/**
 * 개별 자막 버튼을 "자막 표시" 상태로 되돌림
 */
function resetSubtitleButton(btn) {
  btn.textContent = "자막 표시";
  btn.classList.remove("btn-active");
  btn.style.background = "";
  btn.style.borderColor = "";
  btn.disabled = false;
  const item = btn.closest(".subtitle-item");
  item?.classList.remove("subtitle-item--active");
  const badge = item?.querySelector(".active-subtitle-badge");
  if (badge) badge.hidden = true;
}

/**
 * 자막 버튼을 "표시 중 ✓" 상태로 마킹
 */
function _markActiveButton(btn) {
  btn.textContent = "표시 중 ✓";
  btn.classList.add("btn-active");
  btn.style.background = "#1a5276";
  btn.style.borderColor = "#64ffda";
  btn.disabled = false;
  const item = btn.closest(".subtitle-item");
  item?.classList.add("subtitle-item--active");
  const badge = item?.querySelector(".active-subtitle-badge");
  if (badge) badge.hidden = false;
}

/**
 * 활성 자막 정보를 chrome.storage에 저장
 */
async function _saveActiveSubtitle({
  title,
  filename,
  source,
  language,
  sessionId,
  url,
  subtitleKey,
  tabId,
  updatedAt,
}) {
  const activeSubtitle = {
    title,
    filename,
    source,
    language,
    sessionId,
    url,
    subtitleKey,
    tabId,
    updatedAt,
    selectionMode: "manual",
    loadedAt: Date.now(),
  };
  const stored = await chrome.storage.local.get("activeSubtitlesByTab");
  const activeSubtitlesByTab = stored.activeSubtitlesByTab || {};
  activeSubtitlesByTab[String(tabId)] = activeSubtitle;
  await chrome.storage.local.set({ activeSubtitlesByTab, activeSubtitle });
}

async function _getActiveSubtitleForTab(tab) {
  const storage = await chrome.storage.local.get(["activeSubtitle", "activeSubtitlesByTab"]);
  const tabScoped = storage.activeSubtitlesByTab?.[String(tab.id)];
  if (tabScoped) return tabScoped;

  const legacy = storage.activeSubtitle;
  if (!legacy) return null;
  if (legacy.tabId != null) {
    return Number(legacy.tabId) === Number(tab.id) ? legacy : null;
  }
  return legacy.url && tab.url && legacy.url === tab.url ? legacy : null;
}

function _hideActiveSubtitlePanel() {
  const panel = document.getElementById("activeSubtitlePanel");
  if (panel) panel.hidden = true;
}

function _showActiveSubtitlePanel(active, subtitleCount = 0, watchProgress = null) {
  const panel = document.getElementById("activeSubtitlePanel");
  if (!panel) return;

  document.getElementById("activeSubtitleTitle").textContent = active.title || active.filename || "현재 자막";
  document.getElementById("activeSubtitleMode").textContent = active.selectionMode === "manual"
    ? "직접 선택"
    : active.selectionMode === "live"
      ? "자막 파일 번역"
      : "최신 자막 자동 선택";
  const languageLabel = SELECTIVE_LANGUAGE_LABELS[active.language] || active.language;
  const sourceLabel = active.source === "gdrive"
    ? "클라우드"
    : active.source === "live_translation" ? "실시간 번역" : "로컬";
  const countLabel = subtitleCount > 0 ? ` · ${subtitleCount}개` : "";
  document.getElementById("activeSubtitleMeta").textContent = `${languageLabel} · ${sourceLabel}${countLabel}`;
  document.getElementById("activeSubtitleFilename").textContent = active.filename || active.sessionId || "";

  const watchInfoEl = document.getElementById("activeSubtitleWatchInfo");
  const watchActionsEl = document.getElementById("activeSubtitleWatchActions");
  const sid = (active.sessionId || active.filename || "").replace(/\.srt$/i, "");
  const effectiveWatch = watchProgress || _getWatchRecordForSubtitle({ session_id: sid });
  if (watchInfoEl && watchActionsEl && effectiveWatch) {
    const summary = _computeWatchSummary(effectiveWatch);
    const quotePart = summary.lastCueText ? `<br>"${escapeHtml(summary.lastCueText)}"` : "";
    watchInfoEl.innerHTML = `${escapeHtml(summary.detailLine)}${quotePart}`;
    watchInfoEl.hidden = false;

    const actions = [];
    if (summary.resumeSeconds >= 15) {
      actions.push(
        `<button type="button" class="btn-watch-mini btn-watch-mini--accent" data-action="seek" data-position="${summary.resumeSeconds}" data-url="${escapeHtml(active.url || effectiveWatch.url || "")}">⏩ ${escapeHtml(summary.resumeClock)} 위치로 이동</button>`,
      );
    }
    if (sid) {
      actions.push(
        `<button type="button" class="btn-watch-mini" data-action="reset" data-session-id="${escapeHtml(sid)}">↺ 시청 기록 초기화</button>`,
      );
    }
    watchActionsEl.innerHTML = actions.join("");
    watchActionsEl.hidden = actions.length === 0;
  } else {
    if (watchInfoEl) watchInfoEl.hidden = true;
    if (watchActionsEl) watchActionsEl.hidden = true;
  }

  panel.hidden = false;
}

function _expandActiveSubtitleGroup(btn) {
  const group = btn.closest(".subtitle-group");
  if (!group) return;
  const header = group.querySelector(".subtitle-group-header");
  const body = group.querySelector(".subtitle-group-body");
  const chevron = group.querySelector(".subtitle-group-chevron");
  group.classList.remove("is-collapsed");
  if (header) header.setAttribute("aria-expanded", "true");
  if (body) body.hidden = false;
  if (chevron) chevron.textContent = "▾";
  const groupId = group.dataset.groupId || "";
  if (groupId) _subtitleGroupState[groupId] = true;
}

/**
 * 렌더링된 자막 리스트에서 활성 자막을 찾아 "표시 중 ✓"로 마킹
 */
async function _restoreActiveSubtitleMarker() {
  resetAllSubtitleButtons();
  _hideActiveSubtitlePanel();
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  if (!tab) return;
  const active = await _getActiveSubtitleForTab(tab);
  if (!active) return;

  let contentState;
  try {
    contentState = await chrome.tabs.sendMessage(tab.id, { type: "GET_ACTIVE_SUBTITLE_STATE" }, { frameId: 0 });
  } catch {
    return;
  }
  if (!contentState?.loaded) return;
  if (active.subtitleKey && contentState.subtitleKey !== active.subtitleKey) return;

  let matchedButton = null;
  document.querySelectorAll(".btn-load").forEach(btn => {
    const btnFilename = btn.dataset.filename || "";
    const btnLang = btn.dataset.lang || "";
    const btnSessionId = btn.dataset.sessionId || "";
    const sessionMatches = active.sessionId && btnSessionId === active.sessionId;
    if (!matchedButton && btnLang === active.language
        && (sessionMatches || btnFilename === active.filename)) {
      matchedButton = btn;
    }
  });
  if (matchedButton) {
    _markActiveButton(matchedButton);
    _expandActiveSubtitleGroup(matchedButton);
  }
  if (contentState.watchProgress?.id) {
    const cached = _watchHistoryCache[contentState.watchProgress.id];
    // 팝업에서 방금 초기화한 기록은 content 의 0 진행 스냅샷으로 되살리지 않습니다.
    if (!cached?.clearedAt) {
      _watchHistoryCache[contentState.watchProgress.id] = contentState.watchProgress;
    }
  }
  const restoredWatch = contentState.watchProgress?.id
    && _watchHistoryCache[contentState.watchProgress.id]?.clearedAt
    ? null
    : (contentState.watchProgress || null);
  _showActiveSubtitlePanel(active, Number(contentState.subtitleCount) || 0, restoredWatch);
}

/**
 * 현재 표시 중인 자막을 content script에서 숨김
 */
async function hideCurrentSubtitle() {
  let activeTabId = null;
  try {
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    if (tab) {
      activeTabId = tab.id;
      await chrome.tabs.sendMessage(tab.id, { type: "HIDE_SUBTITLE" }, { frameId: 0 });
    }
  } catch {
    // content script가 없으면 무시
  }
  const stored = await chrome.storage.local.get(["activeSubtitle", "activeSubtitlesByTab"]);
  const activeSubtitlesByTab = stored.activeSubtitlesByTab || {};
  if (activeTabId != null) delete activeSubtitlesByTab[String(activeTabId)];
  const updates = { activeSubtitlesByTab };
  if (Number(stored.activeSubtitle?.tabId) === Number(activeTabId)
      || stored.activeSubtitle?.tabId == null) {
    await chrome.storage.local.remove("activeSubtitle");
  }
  await chrome.storage.local.set(updates);
  _hideActiveSubtitlePanel();
}

async function loadSubtitle(language, filename, clickedBtn) {
  if (clickedBtn) {
    clickedBtn.textContent = "로딩 중...";
    clickedBtn.disabled = true;
  }

  try {
    // 소스 확인: 로컬 vs Google Drive
    const source = clickedBtn?.dataset?.source || "local";
    const downloadUrl = clickedBtn?.dataset?.downloadUrl || "";

    let srtContent = null;

    if (source === "gdrive" && downloadUrl) {
      if (!_isAllowedDriveUrl(downloadUrl)) {
        _notifyPopup("허용되지 않은 자막 다운로드 주소입니다. Google Drive 주소만 사용할 수 있습니다.");
        if (clickedBtn) resetSubtitleButton(clickedBtn);
        return;
      }
      // Google Drive에서 직접 다운로드
      try {
        srtContent = await jimakuGDrive.downloadSubtitle(downloadUrl);
      } catch (e) {
        const is404 = e.message.includes("404");
        const msg = is404
          ? "자막 파일을 찾을 수 없습니다 (404).\n다운로드 링크가 오래되었을 수 있습니다.\n새로고침하여 최신 목록을 확인해주세요."
          : `Google Drive 에서 자막을 가져오지 못했습니다. (${e.message})`;
        _notifyPopup(msg);
        if (clickedBtn) resetSubtitleButton(clickedBtn);
        return;
      }
    } else {
      // 로컬 백엔드에서 가져오기
      const result = await sendMessage({
        target: "background",
        type: "GET_SUBTITLES",
        language,
        filename,
      });

      if (result.error) {
        _notifyPopup(`자막을 불러오지 못했습니다. (${result.error})`);
        if (clickedBtn) resetSubtitleButton(clickedBtn);
        return;
      }

      srtContent = result.content;
    }

    if (!srtContent || srtContent.length < 10) {
      _notifyPopup("자막 내용이 비어있습니다.");
      if (clickedBtn) resetSubtitleButton(clickedBtn);
      return;
    }

    // 2. Content Script에 자막 데이터 전송
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    if (!tab) {
      _notifyPopup("활성 탭을 찾을 수 없습니다.");
      if (clickedBtn) resetSubtitleButton(clickedBtn);
      return;
    }

    const subtitleSettings = await getSubtitleSettings();
    const sessionId = clickedBtn?.dataset?.sessionId || filename.replace(/\.srt$/i, "");
    const subtitleUrl = clickedBtn?.dataset?.url || tab.url || "";
    const subtitleKey = JimakuGDrive.buildSubtitlePreferenceKey({
      url: subtitleUrl,
      language,
      sessionId,
      filename,
      source,
    });
    const selectedSyncOffset = clickedBtn?.dataset?.syncOffset;
    const syncOffsetSeconds = selectedSyncOffset !== undefined
      && selectedSyncOffset !== ""
      && Number.isFinite(Number(selectedSyncOffset))
      ? Number(selectedSyncOffset)
      : null;
    // 동시 자막(dualContent) 로드
    let dualSrtContent = null;
    if (subtitleSettings.showDualSubtitles && ["ja", "ko"].includes(language)) {
      const dualLang = language === "ja" ? "ko" : "ja";
      if (source === "local") {
        const dualResult = await sendMessage({
          target: "background",
          type: "GET_SUBTITLES",
          language: dualLang,
          filename,
        });
        if (!dualResult.error) {
          dualSrtContent = dualResult.content;
        }
      } else if (source === "gdrive") {
        try {
          const driveState = await _getGDriveState();
          if (driveState.connected && driveState.folderId) {
            const driveFileMap = await jimakuGDrive.scanSubtitleFiles(driveState.folderId);
            const list = driveFileMap[dualLang] || [];
            const targetFile = list.find(f => f.filename === filename);
            if (targetFile?.downloadUrl) {
              dualSrtContent = await jimakuGDrive.downloadSubtitle(targetFile.downloadUrl);
            }
          }
        } catch (e) {
          console.warn("GDrive dual subtitle load failed:", e);
        }
      }
    }

    // 수동 자막을 적용할 때는 실행 중인 실시간 번역 폴링을 멈추고 이전 자막을 숨깁니다.
    try {
      await sendMessage({
        target: "background",
        type: "STOP_LIVE_TRANSLATION",
        tabId: tab.id,
      });
    } catch {
      // 무시
    }
    try {
      await chrome.tabs.sendMessage(tab.id, { type: "HIDE_SUBTITLE" }, { frameId: 0 });
    } catch {
      // 무시
    }

    const itemTitle = clickedBtn?.closest(".subtitle-item")?.querySelector(".item-title")?.textContent || filename;
    const subtitleMetaPayload = {
      title: itemTitle,
      sessionId,
      filename,
      language,
      source,
      url: subtitleUrl,
    };

    const loadMessage = {
      type: "LOAD_SUBTITLE",
      content: srtContent,
      dualContent: dualSrtContent,
      settings: subtitleSettings,
      syncOffsetSeconds,
      subtitleKey,
      legacySubtitleKey: filename,
      subtitleMeta: subtitleMetaPayload,
    };

    try {
      const loadResult = await chrome.tabs.sendMessage(tab.id, loadMessage, { frameId: 0 });
      if (loadResult?.status !== "ok") {
        throw new Error(loadResult?.error || loadResult?.status || "자막 적용 확인 실패");
      }

      // 성공 — "표시 중 ✓" 상태로 전환
      if (clickedBtn) {
        _markActiveButton(clickedBtn);
      }
      // 활성 자막 정보 저장
      await _saveActiveSubtitle({
        title: itemTitle,
        filename,
        source,
        language,
        sessionId,
        url: subtitleUrl,
        subtitleKey,
        tabId: tab.id,
        updatedAt: clickedBtn?.dataset?.updatedAt || "",
      });
    } catch (e) {
      // Content Script가 로드되지 않은 경우 — 주입 후 재시도
      console.warn("Content script 미로드, 주입 시도:", e.message);

      try {
        await chrome.scripting.executeScript({
          target: { tabId: tab.id },
          files: ["video-state.js", "cc-sync.js", "content.js"],
        });
        await chrome.scripting.insertCSS({
          target: { tabId: tab.id },
          files: ["content.css"],
        });

        // 약간 대기 후 재전송
        await new Promise(resolve => setTimeout(resolve, 300));
        const retryResult = await chrome.tabs.sendMessage(tab.id, loadMessage, { frameId: 0 });
        if (retryResult?.status !== "ok") {
          throw new Error(retryResult?.error || retryResult?.status || "자막 적용 확인 실패");
        }

        if (clickedBtn) {
          _markActiveButton(clickedBtn);
        }
        const itemTitle2 = clickedBtn?.closest(".subtitle-item")?.querySelector(".item-title")?.textContent || filename;
        await _saveActiveSubtitle({
          title: itemTitle2,
          filename,
          source,
          language,
          sessionId,
          url: subtitleUrl,
          subtitleKey,
          tabId: tab.id,
          updatedAt: clickedBtn?.dataset?.updatedAt || "",
        });
      } catch (e2) {
        _notifyPopup("자막 표시 실패: 이 페이지에서는 자막을 표시할 수 없습니다.\n페이지를 새로고침한 후 다시 시도해주세요.");
        if (clickedBtn) resetSubtitleButton(clickedBtn);
      }
    }

  } catch (e) {
    _notifyPopup(`자막을 불러오지 못했습니다. (${e.message})`);
    if (clickedBtn) resetSubtitleButton(clickedBtn);
  }
}

// ─── 한·일 동시 자막 변환기 ───

let _convertedDualSubtitle = null;

function initSubtitleConverter() {
  const dropZone = document.getElementById("srtDropZone");
  const fileInput = document.getElementById("srtFileInput");
  const dropText = document.getElementById("srtDropText");
  const progressContainer = document.getElementById("convertProgressContainer");
  const progressBar = document.getElementById("convertProgressBar");
  const statusText = document.getElementById("convertStatusText");
  const resultContainer = document.getElementById("convertResultContainer");
  const resultTitle = document.getElementById("convertResultTitle");
  const btnDownload = document.getElementById("btnDownloadDual");
  const btnApply = document.getElementById("btnApplyDualToTab");
  let conversionInFlight = false;
  let pollGeneration = 0;

  if (!dropZone || !fileInput) return;

  dropZone.addEventListener("click", () => fileInput.click());
  dropZone.addEventListener("keydown", (event) => {
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      fileInput.click();
    }
  });

  dropZone.addEventListener("dragover", (e) => {
    e.preventDefault();
    dropZone.classList.add("dragover");
  });

  dropZone.addEventListener("dragleave", () => {
    dropZone.classList.remove("dragover");
  });

  dropZone.addEventListener("drop", (e) => {
    e.preventDefault();
    dropZone.classList.remove("dragover");
    const file = e.dataTransfer?.files?.[0];
    if (file) handleConvertFile(file);
  });

  fileInput.addEventListener("change", (e) => {
    const file = e.target.files?.[0];
    if (file) handleConvertFile(file);
  });

  function setConversionBusy(busy) {
    conversionInFlight = busy;
    fileInput.disabled = busy;
    if (busy) {
      dropZone.setAttribute("aria-busy", "true");
    } else {
      dropZone.removeAttribute("aria-busy");
    }
  }

  function showCompletedConversion(data) {
    _convertedDualSubtitle = data;
    progressBar.style.width = "100%";
    statusText.textContent = data.detail || `총 ${data.total_lines}개 대사 변환 완료!`;
    resultTitle.textContent = `[${data.filename}] 동시 자막 변환 완료 (${data.total_lines}개)`;
    resultContainer.hidden = false;
    dropText.textContent = `${data.original_filename || data.filename} 변환 완료`;
  }

  // 서버가 5xx 를 계속 돌려주면 재시도로 풀리지 않으므로 이 횟수에서 포기합니다.
  const MAX_CONVERSION_HTTP_FAILURES = 5;

  async function pollConversionJob(jobId, apiBase) {
    let httpFailures = 0;
    const generation = ++pollGeneration;
    setConversionBusy(true);
    progressContainer.hidden = false;
    resultContainer.hidden = true;

    while (generation === pollGeneration) {
      try {
        const response = await fetchWithTimeout(
          `${apiBase}/api/subtitle-conversions/${encodeURIComponent(jobId)}`,
          { cache: "no-store" },
        );
        if (!response.ok) {
          const error = await response.json().catch(() => ({ detail: response.statusText }));
          if (response.status === 404) {
            await chrome.storage.local.remove(SUBTITLE_CONVERSION_STORAGE_KEY);
          }
          const httpError = new Error(error.detail || "변환 작업 조회 실패");
          httpError.httpStatus = response.status;
          throw httpError;
        }

        httpFailures = 0;
        const job = await response.json();
        const progress = Math.max(0, Math.min(100, Number(job.progress) || 0));
        progressBar.style.width = `${progress}%`;
        statusText.textContent = job.detail || `자막 변환 중 (${progress}%)`;
        dropText.textContent = `${job.original_filename || job.filename} (${progress}%)`;

        if (job.status === "done") {
          showCompletedConversion(job);
          await chrome.storage.local.remove(SUBTITLE_CONVERSION_STORAGE_KEY);
          setConversionBusy(false);
          await refreshSubtitleList().catch(() => {});
          return;
        }
        if (job.status === "error") {
          await chrome.storage.local.remove(SUBTITLE_CONVERSION_STORAGE_KEY);
          throw new Error(job.error || job.detail || "자막 변환 실패");
        }
      } catch (error) {
        // 일시적인 서버 연결 실패라면 작업 ID를 보존하고 재연결합니다.
        if (error.httpStatus) httpFailures += 1;
        if (httpFailures >= MAX_CONVERSION_HTTP_FAILURES) {
          await chrome.storage.local.remove(SUBTITLE_CONVERSION_STORAGE_KEY);
        }
        const stored = await chrome.storage.local.get(SUBTITLE_CONVERSION_STORAGE_KEY);
        if (stored[SUBTITLE_CONVERSION_STORAGE_KEY]?.jobId === jobId) {
          statusText.textContent = `서버 연결 대기 중: ${error.message}`;
          await new Promise(resolve => setTimeout(resolve, 2000));
          continue;
        }
        setConversionBusy(false);
        throw error;
      }
      await new Promise(resolve => setTimeout(resolve, 1500));
    }
  }

  async function restoreConversionJob() {
    const stored = await chrome.storage.local.get(SUBTITLE_CONVERSION_STORAGE_KEY);
    const job = stored[SUBTITLE_CONVERSION_STORAGE_KEY];
    if (!job?.jobId) return;
    dropText.textContent = `${job.originalFilename || job.filename || "SRT"} 작업 복구 중...`;
    await pollConversionJob(job.jobId, job.apiBase || await getApiBase());
  }

  async function handleConvertFile(file) {
    if (conversionInFlight) {
      _notifyPopup("현재 자막 변환이 끝난 뒤 다시 시도해 주세요.");
      return;
    }
    if (!file.name.toLowerCase().endsWith(".srt")) {
      _notifyPopup("한국어 .srt 파일만 지원됩니다.");
      return;
    }

    setConversionBusy(true);
    _convertedDualSubtitle = null;
    fileInput.value = "";
    dropText.textContent = `${file.name} (변환 진행 중...)`;
    progressContainer.hidden = false;
    resultContainer.hidden = true;
    progressBar.style.width = "0%";
    statusText.textContent = "서버에 영속 변환 작업을 등록하는 중...";

    try {
      const formData = new FormData();
      formData.append("file", file);
      formData.append("max_chars_per_line", "26");

      const apiBase = await getApiBase();
      const resp = await fetch(`${apiBase}/api/subtitles/convert-bilingual`, {
        method: "POST",
        body: formData,
      });

      if (!resp.ok) {
        const err = await resp.json().catch(() => ({ detail: resp.statusText }));
        throw new Error(err.detail || "변환 실패");
      }

      const job = await resp.json();
      if (!job.job_id) throw new Error("서버가 변환 작업 ID를 반환하지 않았습니다.");
      await chrome.storage.local.set({
        [SUBTITLE_CONVERSION_STORAGE_KEY]: {
          jobId: job.job_id,
          filename: job.filename,
          originalFilename: file.name,
          apiBase,
        },
      });
      await pollConversionJob(job.job_id, apiBase);
    } catch (err) {
      console.error("[Converter Error]", err);
      progressBar.style.width = "0%";
      statusText.textContent = `변환 실패: ${err.message}`;
      _notifyPopup(`자막 변환에 실패했습니다. (${err.message})`);
      dropText.textContent = "한국어 .srt 파일을 여기로 드래그하거나 클릭";
    } finally {
      setConversionBusy(false);
    }
  }

  restoreConversionJob().catch((error) => {
    console.error("[Converter Restore Error]", error);
    progressBar.style.width = "0%";
    statusText.textContent = `변환 작업 복구 실패: ${error.message}`;
    dropText.textContent = "한국어 .srt 파일을 여기로 드래그하거나 클릭";
    setConversionBusy(false);
  });

  // 1. 다운로드 버튼
  btnDownload?.addEventListener("click", () => {
    if (!_convertedDualSubtitle) return;
    const blob = new Blob([_convertedDualSubtitle.dual_content], { type: "text/plain;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `${_convertedDualSubtitle.filename}.dual.srt`;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    URL.revokeObjectURL(url);
  });

  // 2. 현재 탭 영상에 즉시 적용
  btnApply?.addEventListener("click", async () => {
    if (!_convertedDualSubtitle) return;
    try {
      const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
      if (!tab?.id) {
        _notifyPopup("현재 활성화된 탭을 찾을 수 없습니다.");
        return;
      }

      const subtitleSettings = {
        ...await getSubtitleSettings(),
        // dual_content 자체에 두 언어가 들어 있으므로 보조 트랙을 다시 겹치지 않습니다.
        showDualSubtitles: false,
      };
      const subtitleKey = `converted:${_convertedDualSubtitle.filename}`;
      const message = {
        type: "LOAD_SUBTITLE",
        content: _convertedDualSubtitle.dual_content,
        settings: subtitleSettings,
        subtitleKey,
        legacySubtitleKey: `${_convertedDualSubtitle.filename}.dual.srt`,
      };

      let loadResult;
      try {
        await sendMessage({
          target: "background",
          type: "STOP_LIVE_TRANSLATION",
          tabId: tab.id,
        }).catch(() => {});
        loadResult = await chrome.tabs.sendMessage(tab.id, message, { frameId: 0 });
      } catch (_error) {
        await chrome.scripting.executeScript({
          target: { tabId: tab.id },
          files: ["video-state.js", "cc-sync.js", "content.js"],
        });
        await chrome.scripting.insertCSS({
          target: { tabId: tab.id },
          files: ["content.css"],
        });
        await new Promise(resolve => setTimeout(resolve, 300));
        loadResult = await chrome.tabs.sendMessage(tab.id, message, { frameId: 0 });
      }
      if (loadResult?.status !== "ok") {
        throw new Error(loadResult?.error || loadResult?.status || "자막 적용 확인 실패");
      }
      await _saveActiveSubtitle({
        title: _convertedDualSubtitle.filename,
        filename: `${_convertedDualSubtitle.filename}.dual.srt`,
        source: "converted",
        language: "dual",
        sessionId: _convertedDualSubtitle.filename,
        url: tab.url || "",
        subtitleKey,
        tabId: tab.id,
        updatedAt: new Date().toISOString(),
      });

      _notifyPopup("현재 탭 영상에 한·일 동시 자막을 적용했습니다.", "success");
    } catch (err) {
      console.error("[Apply Subtitles Error]", err);
      _notifyPopup(`영상 탭에 적용하지 못했습니다. (${err.message})`);
    }
  });
}

// ─── 자막 표시 설정 ───

function initSubtitleSettings() {
  const fontSize = document.getElementById("fontSize");
  const fontSizeValue = document.getElementById("fontSizeValue");
  const bgOpacity = document.getElementById("bgOpacity");
  const bgOpacityValue = document.getElementById("bgOpacityValue");

  // 영상 탭이 없는 경우에도 적용 전 자막 크기·위치·두 줄 배치를 확인합니다.
  const position = document.getElementById("subtitlePosition");
  const dual = document.getElementById("showDualSubtitles");
  const preview = document.getElementById("captionPreview");
  const previewSample = () => {
    preview.style.setProperty("--caption-size", `${Number(fontSize.value) * 0.65}px`);
    preview.style.setProperty("--caption-bg", `${Number(bgOpacity.value)}%`);
    preview.dataset.position = position.value;
    document.getElementById("captionPreviewDual").hidden = !dual.checked;
  };
  for (const field of [fontSize, bgOpacity, position, dual]) field.addEventListener("input", previewSample);
  previewSample();

  // 슬라이더를 움직이는 동안 영상 위 자막에 바로 보여 줍니다. 저장과 동시 자막 처리는 "설정 적용" 이 합니다.
  let previewTimer = null;
  const previewOnVideo = () => {
    clearTimeout(previewTimer);
    previewTimer = setTimeout(async () => {
      try {
        const stored = (await chrome.storage.local.get("subtitleSettings")).subtitleSettings || {};
        const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
        if (!tab) return;
        const settings = {
          ...(await getSubtitleSettings()),
          showDualSubtitles: Boolean(stored.showDualSubtitles),
        };
        chrome.tabs.sendMessage(tab.id, { type: "UPDATE_SUBTITLE_SETTINGS", settings }, { frameId: 0 }).catch(() => {});
      } catch {
        // 미리보기는 실패해도 괜찮습니다. "설정 적용" 이 최종 경로입니다.
      }
    }, 150);
  };

  fontSize.addEventListener("input", () => {
    fontSizeValue.textContent = `${fontSize.value}px`;
    previewOnVideo();
  });

  bgOpacity.addEventListener("input", () => {
    bgOpacityValue.textContent = `${bgOpacity.value}%`;
    previewOnVideo();
  });

  document.getElementById("subtitlePosition")?.addEventListener("change", previewOnVideo);

  document.getElementById("btnApplySubSettings").addEventListener("click", async () => {
    const settings = await getSubtitleSettings();
    const previousSettings = (await chrome.storage.local.get("subtitleSettings")).subtitleSettings || {};
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    if (tab) {
      chrome.tabs.sendMessage(tab.id, {
        type: "UPDATE_SUBTITLE_SETTINGS",
        settings,
      }, { frameId: 0 }).catch(() => {});
    }

    // 설정 저장
    chrome.storage.local.set({ subtitleSettings: settings });

    // 동시 자막 켜기·끄기가 바뀐 때만 자막을 다시 불러옵니다. 글꼴·위치 설정은 위에서 이미 전달했습니다.
    // 실시간 번역·변환·클라우드 전용 자막은 다시 불러오면 오류가 나거나 번역이 꺼지므로 건드리지 않습니다.
    if (tab && Boolean(previousSettings.showDualSubtitles) !== settings.showDualSubtitles) {
      const active = await _getActiveSubtitleForTab(tab);
      if (active) {
        let activeBtn = null;
        document.querySelectorAll(".btn-load").forEach(btn => {
          if (btn.dataset.filename === active.filename && btn.dataset.lang === active.language) {
            activeBtn = btn;
          }
        });
        if (_canReloadActiveSubtitle(active, activeBtn)) {
          await loadSubtitle(active.language, active.filename, activeBtn);
        }
      }
    }
    _showPopupToast("자막 표시 설정을 적용했습니다.");
  });

  // 저장된 설정 불러오기
  chrome.storage.local.get("subtitleSettings", (result) => {
    if (result.subtitleSettings) {
      const s = result.subtitleSettings;
      fontSize.value = s.fontSize ?? 24;
      fontSizeValue.textContent = `${fontSize.value}px`;
      bgOpacity.value = s.bgOpacity ?? 70;
      bgOpacityValue.textContent = `${bgOpacity.value}%`;
      document.getElementById("subtitlePosition").value = s.position || "bottom";
      document.getElementById("showDualSubtitles").checked = s.showDualSubtitles === true;
      previewSample();
    }
  });

  // ── 오프셋 컨트롤 (기본 + 활성 자막 패널 콤팩트 바 동기화) ──
  const offsetInput = document.getElementById("offsetValue");
  const btnOffsetMinus = document.getElementById("btnOffsetMinus");
  const btnOffsetPlus = document.getElementById("btnOffsetPlus");
  const btnOffsetReset = document.getElementById("btnOffsetReset");
  const quickOffsetValue = document.getElementById("quickOffsetValue");
  const btnQuickOffsetMinus = document.getElementById("btnQuickOffsetMinus");
  const btnQuickOffsetPlus = document.getElementById("btnQuickOffsetPlus");
  const btnQuickOffsetReset = document.getElementById("btnQuickOffsetReset");
  const btnOffsetMinus5 = document.getElementById("btnOffsetMinus5");
  const btnOffsetPlus5 = document.getElementById("btnOffsetPlus5");
  const btnQuickOffsetMinus5 = document.getElementById("btnQuickOffsetMinus5");
  const btnQuickOffsetPlus5 = document.getElementById("btnQuickOffsetPlus5");
  const btnAutoSync = document.getElementById("btnAutoSync");
  const btnQuickAutoSync = document.getElementById("btnQuickAutoSync");
  const autoSyncStatus = document.getElementById("autoSyncStatus");
  const quickAutoSyncStatus = document.getElementById("quickAutoSyncStatus");

  function _syncOffsetControls(val) {
    const num = Number.isFinite(Number(val)) ? Math.round(Number(val) * 10) / 10 : 0;
    const formatted = num.toFixed(1);
    offsetInput.value = formatted;
    if (quickOffsetValue) {
      quickOffsetValue.textContent = `${num > 0 ? "+" : ""}${formatted}s`;
    }
    const isZero = Math.abs(num) < 0.05;
    if (btnOffsetReset) btnOffsetReset.disabled = isZero;
    if (btnQuickOffsetReset) btnQuickOffsetReset.disabled = isZero;
  }

  document.getElementById("linkShortcutSettings")?.addEventListener("click", (event) => {
    event.preventDefault();
    chrome.tabs.create({ url: "chrome://extensions/shortcuts" });
  });

  // 저장된 오프셋 불러오기
  chrome.storage.local.get("subtitleOffset", (result) => {
    _syncOffsetControls(result.subtitleOffset ?? 0);
  });

  function updateOffset(newValue) {
    // 소수점 1자리로 반올림
    newValue = Math.round(newValue * 10) / 10;
    _syncOffsetControls(newValue);

    // chrome.storage에 저장
    chrome.storage.local.set({ subtitleOffset: newValue });

    // Content Script에 전달
    chrome.tabs.query({ active: true, currentWindow: true }, (tabs) => {
      if (tabs[0]) {
        chrome.tabs.sendMessage(tabs[0].id, {
          type: "UPDATE_OFFSET",
          offset: newValue,
        }, { frameId: 0 }).catch(() => {});
      }
    });
  }

  const nudgeOffset = (delta) => {
    const current = parseFloat(offsetInput.value) || 0;
    updateOffset(current + delta);
  };

  btnOffsetMinus.addEventListener("click", () => nudgeOffset(-0.5));
  btnOffsetPlus.addEventListener("click", () => nudgeOffset(0.5));
  btnOffsetReset.addEventListener("click", () => updateOffset(0));
  btnQuickOffsetMinus?.addEventListener("click", () => nudgeOffset(-0.5));
  btnQuickOffsetPlus?.addEventListener("click", () => nudgeOffset(0.5));
  btnQuickOffsetReset?.addEventListener("click", () => updateOffset(0));

  btnOffsetMinus5?.addEventListener("click", () => nudgeOffset(-5));
  btnOffsetPlus5?.addEventListener("click", () => nudgeOffset(5));
  btnQuickOffsetMinus5?.addEventListener("click", () => nudgeOffset(-5));
  btnQuickOffsetPlus5?.addEventListener("click", () => nudgeOffset(5));

  // ── 자동 싱크 (한국어 CC 자막과 대조) ──
  let _autoSyncBusy = false;
  let _autoSyncStatusTimer = null;
  const audioButtons = ["btnAudioSync", "btnQuickAudioSync"].map(id => document.getElementById(id)).filter(Boolean);
  const _autoSyncButtons = [btnAutoSync, btnQuickAutoSync, ...audioButtons].filter(Boolean);
  const _autoSyncStatusEls = [autoSyncStatus, quickAutoSyncStatus].filter(Boolean);

  function _setAutoSyncStatus(message, state) {
    for (const el of _autoSyncStatusEls) {
      el.textContent = message || "";
      el.hidden = !message;
      el.classList.remove("busy", "success", "error");
      if (state) el.classList.add(state);
    }
  }

  async function fetchSyncLevels(sessionId, position) {
    const apiBase = await getApiBase();
    const path = `/api/recording/${encodeURIComponent(sessionId)}/sync-levels?position=${position}`;
    const response = await fetchWithTimeout(apiBase + path, { cache: "no-store" });
    const data = await response.json();
    if (!response.ok) throw new Error(typeof data.detail === "string" && data.detail !== "Not Found"
      ? data.detail : "서버의 녹음 WAV를 확인할 수 없습니다.");
    return data;
  }

  async function triggerAutoSync(useAudio = false) {
    if (_autoSyncBusy) return;
    _autoSyncBusy = true;
    for (const btn of _autoSyncButtons) btn.disabled = true;
    if (_autoSyncStatusTimer) {
      clearTimeout(_autoSyncStatusTimer);
      _autoSyncStatusTimer = null;
    }
    _setAutoSyncStatus("싱크 확인 중...", "busy");
    try {
      const tabs = await chrome.tabs.query({ active: true, currentWindow: true });
      let response = null;
      if (tabs?.[0] && useAudio) {
        const state = await getState();
        if (state.error || state.isRecording) throw new Error("녹음이 끝난 뒤 소리로 맞추기를 사용해 주세요.");
        response = await JimakuAudioSync.syncTab(tabs[0].id, fetchSyncLevels, () => {
          _setAutoSyncStatus("탭 소리 비교 중 · 7초 동안 팝업을 열어 두세요.", "busy");
        });
      } else if (tabs && tabs[0]) {
        try {
          response = await chrome.tabs.sendMessage(
            tabs[0].id,
            { type: "AUTO_SYNC_SUBTITLE_NOW" },
            { frameId: 0 },
          );
        } catch (_error) {
          response = { error: "현재 영상 탭에서 자막이 로드되어 있지 않습니다." };
        }
      }
      if (response && response.ok) {
        const offset = Number(response.offset);
        if (Number.isFinite(offset)) {
          _syncOffsetControls(offset);
          const sign = offset > 0 ? "+" : "";
          _setAutoSyncStatus(`${useAudio ? "소리" : "한국어 CC"} 맞춤 완료 (${sign}${offset.toFixed(1)}초)`, "success");
        } else {
          _setAutoSyncStatus("자동 싱크 결과를 확인할 수 없습니다.", "error");
        }
      } else {
        _setAutoSyncStatus(response?.error || "현재 영상 탭에서 자막이 로드되어 있지 않습니다.", "error");
      }
    } catch (error) {
      const hint = /[가-힣]/.test(error?.message) ? error.message : "소리를 확인할 수 없습니다. 영상 탭에서 팝업을 다시 열어 주세요.";
      _setAutoSyncStatus(hint, "error");
    } finally {
      _autoSyncStatusTimer = setTimeout(() => _setAutoSyncStatus("", null), 5000);
      for (const btn of _autoSyncButtons) btn.disabled = false;
      _autoSyncBusy = false;
    }
  }

  for (const btn of audioButtons) btn.addEventListener("click", () => { triggerAutoSync(true); });
  btnAutoSync?.addEventListener("click", () => { triggerAutoSync(); });
  btnQuickAutoSync?.addEventListener("click", () => { triggerAutoSync(); });

  offsetInput.addEventListener("change", () => {
    const val = parseFloat(offsetInput.value);
    if (!isNaN(val)) {
      updateOffset(val);
    }
  });

  // Content Script에서 오프셋이 변경되었을 때 (단축키로 변경 시) 팝업 동기화
  chrome.storage.onChanged.addListener((changes) => {
    if (changes.subtitleOffset) {
      const newVal = changes.subtitleOffset.newValue;
      if (newVal !== undefined) {
        _syncOffsetControls(newVal);
      }
    }
  });
}

// 목록 버튼으로 다시 불러올 수 있는 자막인지 판단합니다.
function _canReloadActiveSubtitle(active, activeBtn) {
  if (!active || !activeBtn) return false;
  if (!["ja", "ko"].includes(active.language)) return false;
  return active.source === "local" || active.source === "gdrive";
}

async function getSubtitleSettings() {
  return {
    fontSize: parseInt(document.getElementById("fontSize").value),
    bgOpacity: parseInt(document.getElementById("bgOpacity").value),
    position: document.getElementById("subtitlePosition").value,
    showDualSubtitles: document.getElementById("showDualSubtitles").checked === true,
  };
}

// ─── 설정 탭 ───

function initSettingsTab() {
  // ── Google Drive 클라우드 동기화 및 GCP 크레딧 설정 ──
  initGDriveSettings();
  initSelectiveLanguageSettings();
  initGcpCreditControls();
  initEngineSettings();

  // 자동 자막 로드 토글
  const autoSubtitleCheckbox = document.getElementById("autoSubtitle");

  chrome.storage.local.get("autoSubtitle", (result) => {
    // 기본값은 true (체크됨)
    autoSubtitleCheckbox.checked = result.autoSubtitle !== false;
  });

  autoSubtitleCheckbox.addEventListener("change", () => {
    chrome.storage.local.set({ autoSubtitle: autoSubtitleCheckbox.checked });
  });

  // ── 파이프라인 토글 (VAD / Demucs / AI 교정) ──
  initPipelineToggles();

  // 연결 테스트
  document.getElementById("btnTestConnection").addEventListener("click", async () => {
    const url = document.getElementById("serverUrl").value;
    const statusEl = document.getElementById("connectionStatus");

    statusEl.textContent = "연결 중...";
    statusEl.className = "connection-status";

    try {
      const response = await fetch(`${url}/health`, { signal: AbortSignal.timeout(5000) });
      const data = await response.json();

      if (data.status === "healthy") {
        statusEl.textContent = "연결 성공";
        statusEl.className = "connection-status success";
        await checkBackendConnection();

        // 서버 URL 저장
        chrome.storage.local.set({ serverUrl: url });

        // 엔진 정보 및 GCP 크레딧 정보 가져오기
        await Promise.allSettled([
          refreshEngineInfo(url),
          refreshGcpStatus(),
        ]);
      } else {
        statusEl.textContent = "응답 이상";
        statusEl.className = "connection-status error";
      }
    } catch (e) {
      statusEl.textContent = "연결 실패";
      statusEl.className = "connection-status error";
    }
  });

  // 저장된 서버 URL 불러오기
  chrome.storage.local.get("serverUrl", (result) => {
    if (result.serverUrl) {
      document.getElementById("serverUrl").value = result.serverUrl;
    }
  });
}

// ─── 넷플릭스·티빙·프라임 기존 자막 실시간 번역 ───

const LIVE_TRANSLATION_STATUS_LABELS = {
  queued: ["대기", "processing"],
  waiting: ["대기", "processing"],
  running: ["번역 중", "processing"],
  done: ["완료", "done"],
  stopped: ["멈춤", "incomplete"],
  error: ["오류", "error"],
};

function _subtitleServiceForUrl(rawUrl) {
  try {
    const url = new URL(rawUrl);
    if (/(^|\.)netflix\.com$/i.test(url.hostname) && /^\/watch\/\d+/.test(url.pathname)) return "netflix";
    if (/(^|\.)tving\.com$/i.test(url.hostname) && /^\/player\/[A-Za-z0-9_-]+/.test(url.pathname)) return "tving";
    if (/(^|\.)primevideo\.com$/i.test(url.hostname) && /(?:^|\/)detail\/[A-Za-z0-9_-]+/.test(url.pathname)) return "prime";
  } catch (_error) {}
  return "";
}

function _liveTargetLanguageLabel(language) {
  return SELECTIVE_LANGUAGE_LABELS[language] || language || "번역어";
}

// preview(자막 트랙 정보)와 저장된 서비스별 선호를 합쳐 실제 쓸 원문·번역
// 언어를 정합니다. 저장값이 트랙에 없으면 제안값으로 돌아갑니다.
function _resolveLiveLanguageChoice(preview, storedPrefs) {
  const service = preview?.service || "";
  const saved = ((storedPrefs || {}).liveTranslatePrefs || {})[service] || {};
  const sourceOptions = (preview?.sourceOptions?.length ? preview.sourceOptions : [preview?.sourceLanguage]).filter(Boolean);
  const targetOptions = preview?.targetOptions?.length ? preview.targetOptions : ["ja", "ko"];
  const suggestedSource = preview?.suggestedSource || preview?.sourceLanguage || sourceOptions[0] || "";
  const suggestedTarget = preview?.targetLanguage || "ja";
  return {
    service,
    sourceOptions,
    targetOptions,
    source: sourceOptions.includes(saved.source) ? saved.source : suggestedSource,
    target: targetOptions.includes(saved.target) ? saved.target : suggestedTarget,
  };
}

// 뒤늦은 폴링 응답이 사용자의 시작·중지 동작을 덮지 못하게 합니다.
let _liveRefreshRevision = 0;
let _livePreviewCache = null;
let _livePreviewKey = "";
let _livePrefsCache = {};

function _liveChoiceKey(preview) {
  return `${preview?.service || ""}|${preview?.trackLabel || ""}|${preview?.sourceLanguage || ""}`;
}

function _fillLiveLanguageSelects(choice) {
  const sourceEl = document.getElementById("liveSourceLang");
  const targetEl = document.getElementById("liveTargetLang");
  const row = document.getElementById("liveLangRow");
  if (!sourceEl || !targetEl || !row) return;
  const fill = (el, options, value) => {
    el.innerHTML = "";
    for (const option of options) {
      const item = document.createElement("option");
      item.value = option;
      item.textContent = _liveTargetLanguageLabel(option);
      el.appendChild(item);
    }
    el.value = options.includes(value) ? value : (options[0] || "");
  };
  fill(sourceEl, choice.sourceOptions, choice.source);
  fill(targetEl, choice.targetOptions, choice.target);
  row.hidden = false;
}

// 선택 UI에 표시된 현재 원문·번역 언어입니다. 아직 고르지 않았으면 제안값입니다.
function _currentLiveChoice() {
  const sourceEl = document.getElementById("liveSourceLang");
  const targetEl = document.getElementById("liveTargetLang");
  const row = document.getElementById("liveLangRow");
  if (_livePreviewCache && sourceEl && targetEl && row && !row.hidden && sourceEl.value) {
    return { service: _livePreviewCache.service, source: sourceEl.value, target: targetEl.value || "ja" };
  }
  const resolved = _resolveLiveLanguageChoice(_livePreviewCache, { liveTranslatePrefs: _livePrefsCache });
  return { service: resolved.service, source: resolved.source, target: resolved.target };
}

function _isLiveTranslationRunning(live) {
  return Boolean(live && !["done", "error", "stopped"].includes(live.status));
}

function _setLiveTranslationStatus(label, className) {
  const statusEl = document.getElementById("liveTranslationStatus");
  if (!statusEl) return;
  statusEl.textContent = label;
  statusEl.className = `item-status ${className || ""}`.trim();
}

function _renderLiveTranslationPreview(preview) {
  const detailEl = document.getElementById("liveTranslationDetail");
  const button = document.getElementById("btnLiveTranslate");
  if (!detailEl || !button) return;
  if (preview?.error) {
    _setLiveTranslationStatus("확인 필요", "incomplete");
    detailEl.textContent = preview.error;
    button.disabled = true;
    button.classList.remove("stop");
    document.getElementById("liveLangRow").hidden = true;
    return;
  }
  if (!preview?.captured) {
    _setLiveTranslationStatus("자막 정보 없음", "incomplete");
    detailEl.textContent = preview?.service === "tving"
      ? "티빙 자막 트랙을 아직 찾지 못했습니다. 영상을 재생하고 플레이어의 자막(CC)을 한 번 켜세요."
      : "자막 정보를 아직 받지 못했습니다. 영상 탭을 새로고침하고 재생해 주세요.";
    button.disabled = true;
    button.classList.remove("stop");
    document.getElementById("liveLangRow").hidden = true;
    return;
  }
  if (!preview.available) {
    _setLiveTranslationStatus("텍스트 자막 없음", "incomplete");
    detailEl.textContent = preview.service === "tving"
      ? "티빙 자막이 아직 비어 있습니다. 영상을 조금 재생한 뒤 팝업을 다시 열어 주세요. 계속 비어 있으면 녹음으로 만들어 주세요."
      : "번역할 수 있는 텍스트 자막이 없습니다. 아래 녹음으로 자막을 만들어 주세요.";
    button.disabled = true;
    button.classList.remove("stop");
    document.getElementById("liveLangRow").hidden = true;
    return;
  }
  const key = _liveChoiceKey(preview);
  if (key !== _livePreviewKey || document.getElementById("liveLangRow").hidden) {
    _livePreviewKey = key;
    _livePreviewCache = preview;
    _fillLiveLanguageSelects(
      _resolveLiveLanguageChoice(preview, { liveTranslatePrefs: _livePrefsCache }),
    );
  }
  _livePreviewCache = preview;
  const choice = _currentLiveChoice();
  const sourceLabel = _liveTargetLanguageLabel(choice.source);
  const targetLabel = _liveTargetLanguageLabel(choice.target);
  const official = choice.source === choice.target;
  _setLiveTranslationStatus("사용 가능", "partial");
  detailEl.textContent = official
    ? `공식 ${targetLabel} 자막이 있어 번역 없이 바로 표시합니다.`
    : `${sourceLabel} → ${targetLabel}${preview.cueCount ? ` · ${preview.cueCount.toLocaleString()}줄` : ""} · 지금 보는 장면부터 번역합니다.`;
  if (preview.service === "prime" && !official && choice.source === "ja") {
    detailEl.textContent += " 자막 보관함의 ‘표시’에서 한일 동시자막을 켜면 일본어 원문도 볼 수 있습니다.";
  }
  button.disabled = _serverOfflineLock;
  button.classList.remove("stop");
  button.textContent = official ? `공식 ${targetLabel} 자막 표시` : "번역 자막 표시";
}

function _renderLiveTranslationState(live) {
  const detailEl = document.getElementById("liveTranslationDetail");
  const button = document.getElementById("btnLiveTranslate");
  const progressEl = document.getElementById("liveTranslationProgress");
  const usageEl = document.getElementById("liveTranslationUsage");
  if (!detailEl || !button || !progressEl || !usageEl) return;

  const [label, className] = LIVE_TRANSLATION_STATUS_LABELS[live.status] || ["확인 중", "processing"];
  _setLiveTranslationStatus(live.passthrough ? "공식 자막" : label, live.passthrough ? "done" : className);
  const engineLabel = "실시간 번역";
  if (live.status === "error") {
    detailEl.textContent = live.error || live.detail || "번역에 실패했습니다.";
  } else if (live.passthrough) {
    detailEl.textContent = `공식 ${_liveTargetLanguageLabel(live.targetLanguage)} 자막을 번역 없이 표시하고 있습니다.`;
  } else {
    const counts = live.total ? ` · ${live.translated ?? "–"}/${live.total}줄` : "";
    detailEl.textContent = `${live.trackLabel || "원문"} → ${_liveTargetLanguageLabel(live.targetLanguage)} · ${engineLabel}${counts}${live.detail ? ` · ${live.detail}` : ""}`;
  }

  const progress = live.progress == null ? NaN : Number(live.progress);
  const showProgress = !live.passthrough && live.total > 0 && live.status !== "error" && Number.isFinite(progress);
  progressEl.hidden = !showProgress;
  if (showProgress) {
    const pct = Math.max(0, Math.min(100, progress));
    document.getElementById("liveTranslationFill").style.width = `${pct}%`;
    document.getElementById("liveTranslationPct").textContent = `${pct}%`;
  }

  const usage = live.usage;
  usageEl.hidden = !usage;
  if (usage) {
    // 부분 통계는 미수신 값을 0원 또는 0토큰으로 단정하지 않습니다.
    const formatCount = n => n != null && Number.isFinite(Number(n)) ? Number(n).toLocaleString() : "–";
    const cost = usage.estimated_usd != null && Number.isFinite(Number(usage.estimated_usd))
      ? ` · 추정 $${Number(usage.estimated_usd).toFixed(3)}` : "";
    usageEl.textContent = `API 요청 ${formatCount(usage.requests)}회 · 입력 ${formatCount(usage.prompt_tokens)} / 출력 ${formatCount(usage.output_tokens)} 토큰${cost}`;
  }

  const isStoppable = _isLiveTranslationRunning(live) || live.status === "done";
  const langRow = document.getElementById("liveLangRow");
  if (langRow && isStoppable) langRow.hidden = true;
  button.disabled = _serverOfflineLock && !isStoppable;
  button.classList.toggle("stop", isStoppable);
  button.textContent = isStoppable
    ? "번역 자막 끄기"
    : "다시 번역";
}

function _isRecordedSubtitleActive(activeSub) {
  if (!activeSub || activeSub.source === "live_translation") return false;
  const sid = String(activeSub.sessionId || activeSub.filename || "").replace(/\.srt$/i, "");
  return Boolean(sid) && !sid.startsWith("live_") && !sid.endsWith("_subtitles");
}

function _renderRecordedSubtitleActiveInLiveCard(activeSub) {
  const detailEl = document.getElementById("liveTranslationDetail");
  const button = document.getElementById("btnLiveTranslate");
  const progressEl = document.getElementById("liveTranslationProgress");
  const usageEl = document.getElementById("liveTranslationUsage");
  if (!detailEl || !button || !progressEl || !usageEl) return;

  _setLiveTranslationStatus("완성 자막 적용 중", "done");
  const titleSuffix = activeSub?.title ? ` ("${activeSub.title}")` : "";
  detailEl.textContent =
    `해당 영상은 자막이 존재하기 때문에 자막을 불러왔습니다${titleSuffix}. `
    + "실시간 번역 대신 완성된 고품질 자막이 표시되고 있습니다.";
  progressEl.hidden = true;
  usageEl.hidden = true;
  button.disabled = false;
  button.classList.add("stop");
  document.getElementById("liveLangRow").hidden = true;
  button.dataset.recordedSubtitleActive = "1";
  button.textContent = "불러온 자막 숨기기";
  _watchCardContext.hasRecordedSubtitleLoaded = true;
  _syncWatchCardWithRecordingState(_latestRecordingState);
}

async function _refreshLiveTranslation(tabId, { preview = false, tab = null } = {}) {
  const button = document.getElementById("btnLiveTranslate");
  const wasRecordedActive = button?.dataset?.recordedSubtitleActive === "1";
  const revision = ++_liveRefreshRevision;

  const activeTab = tab || (await chrome.tabs.query({ active: true, currentWindow: true }))[0] || { id: tabId };
  const activeSub = activeTab ? await _getActiveSubtitleForTab(activeTab) : null;
  if (revision !== _liveRefreshRevision) return { superseded: true };
  const hasRecorded = _isRecordedSubtitleActive(activeSub);
  if (hasRecorded) {
    _renderRecordedSubtitleActiveInLiveCard(activeSub);
    return { recordedSubtitleActive: true, activeSub };
  }

  const response = await sendMessage({ target: "background", type: "GET_LIVE_TRANSLATION_STATE", tabId });
  if (revision !== _liveRefreshRevision) return { superseded: true };
  if (response?.error || !Object.hasOwn(response || {}, "state")) {
    // 통신 중단을 작업 종료로 간주하지 않습니다.
    if (button?.disabled && !wasRecordedActive) {
      _setLiveTranslationStatus("다시 확인 중", "incomplete");
      document.getElementById("liveTranslationDetail").textContent = "확장 프로그램 응답을 기다리고 있습니다.";
    }
    _watchCardContext.livePending = true;
    return { pending: true };
  }
  if (button) delete button.dataset.recordedSubtitleActive;
  _watchCardContext.hasRecordedSubtitleLoaded = false;
  const live = response.state;
  const changed = _watchCardContext.liveState?.status !== live?.status;
  _watchCardContext.liveState = live;
  _syncWatchCardWithRecordingState(_latestRecordingState);
  if (changed) _syncPipelineActivityUI();
  if (live) {
    _renderLiveTranslationState(live);
    return live;
  }
  document.getElementById("liveTranslationProgress").hidden = true;
  document.getElementById("liveTranslationUsage").hidden = true;
  if (preview || wasRecordedActive || button?.classList.contains("stop") || _watchCardContext.livePending) {
    _watchCardContext.livePending = false;
    const nextPreview = _livePreviewCache
      || _watchCardContext.preview
      || await sendMessage({ target: "background", type: "PREVIEW_LIVE_SUBTITLES", tabId });
    if (revision !== _liveRefreshRevision) return { superseded: true };
    _renderLiveTranslationPreview(nextPreview);
  }
  return null;
}

const WATCH_MODE_BUTTONS = {
  netflix: "modeBtnNetflix",
  record: "modeBtnRecord",
};
const WATCH_MODE_PANELS = {
  netflix: "liveTranslationCard",
  record: "modePanelRecord",
};

function _setWatchMode(mode) {
  for (const [key, id] of Object.entries(WATCH_MODE_BUTTONS)) {
    const button = document.getElementById(id);
    button?.classList.toggle("active", key === mode);
    button?.setAttribute("aria-selected", String(key === mode));
    if (button) button.tabIndex = key === mode ? 0 : -1;
    const panel = document.getElementById(WATCH_MODE_PANELS[key]);
    if (panel) panel.hidden = key !== mode;
  }
}

let _watchCardContext = {
  subtitlesReady: false,
  preview: null,
  previewTargetLabel: "일본어",
  hasRecordedSubtitleLoaded: false,
  liveState: null,
};

function _setWatchSummary(status, statusClass, hint) {
  const statusEl = document.getElementById("watchStatus");
  if (statusEl) {
    statusEl.textContent = status;
    statusEl.className = `item-status ${statusClass || ""}`.trim();
  }
  const hintEl = document.getElementById("watchHint");
  if (hintEl) hintEl.textContent = hint;
}

function _syncWatchCardWithRecordingState(recordingState) {
  const netflixBtn = document.getElementById(WATCH_MODE_BUTTONS.netflix);
  const recordBtn = document.getElementById(WATCH_MODE_BUTTONS.record);
  const {
    subtitlesReady,
    preview,
    previewTargetLabel,
    hasRecordedSubtitleLoaded,
    liveState,
  } = _watchCardContext;

  if (_watchCardContext.noWebPage && !recordingState?.isRecording) {
    _setWatchSummary("영상 없음", "incomplete", "영상이 재생 중인 탭에서 팝업을 열거나 영상 파일을 선택하세요.");
    return;
  }
  const isRecordingThisTab = Boolean(
    recordingState?.isRecording
    && (!recordingState.currentTabId || !_watchCardContext.tabId || Number(recordingState.currentTabId) === Number(_watchCardContext.tabId)),
  );
  if (recordingState?.isRecording && !isRecordingThisTab) {
    netflixBtn?.classList.remove("recommended");
    recordBtn?.classList.remove("recommended");
    _setWatchSummary("다른 탭 녹음 중", "processing", "녹음 중지 버튼은 현재 탭이 아니라 녹음 중인 탭에 적용됩니다.");
    return;
  }
  if (isRecordingThisTab) {
    netflixBtn?.classList.remove("recommended");
    recordBtn?.classList.remove("recommended");
    if (recordingState.isAdPaused) {
      _setWatchSummary(
        "광고 일시정지",
        "partial",
        "광고가 끝날 때까지 녹음을 잠시 멈추고 본편 싱크를 보호하고 있습니다.",
      );
    } else {
      _setWatchSummary(
        "자막 제작 녹음 중",
        "processing",
        subtitlesReady
          ? "아직 완성된 자막이 없어 녹음 중입니다. 내장 대본도 함께 수집해 광고 후 싱크와 대사를 보강합니다."
          : (_watchCardContext.speechBlocked ? "음성을 녹음하고 있습니다. 완료하면 녹음 기록에 보관합니다."
            : "아직 완성된 자막이 없어 음성을 녹음 중입니다. 영상이 끝나면 고품질 자막이 자동으로 완성됩니다."),
      );
    }
    return;
  }

  if (_watchCardContext.speechBlocked && !subtitlesReady && !hasRecordedSubtitleLoaded && _watchCardContext.tabId) {
    _setWatchSummary("녹음 보관 가능", "partial", "원본 자막이 없습니다. 지금 녹음해 두고 음성 인식을 켠 뒤 자막을 만들 수 있습니다.");
    return;
  }

  if (hasRecordedSubtitleLoaded) {
    netflixBtn?.classList.remove("recommended");
    recordBtn?.classList.remove("recommended");
    _setWatchSummary(
      "완성 자막 적용 중",
      "done",
      "해당 영상은 자막이 존재하기 때문에 자막을 불러왔습니다.",
    );
    return;
  }

  const recommended = subtitlesReady ? "netflix" : "record";
  netflixBtn?.classList.toggle("recommended", recommended === "netflix");
  recordBtn?.classList.toggle("recommended", recommended === "record");

  if (liveState && (_isLiveTranslationRunning(liveState) || liveState.status === "done")) {
    _setWatchSummary(
      liveState.passthrough ? "공식 자막 시청 중" : "실시간 번역 시청 중",
      "done",
      liveState.passthrough ? "번역 없이 공식 자막을 표시하고 있습니다." : "재생 중인 장면에 맞춰 번역 자막을 표시합니다.",
    );
    return;
  }

  if (subtitlesReady) {
    _setWatchSummary(
      preview?.official ? `공식 ${previewTargetLabel} 자막 제공` : "완성 자막 없음 · 즉시 번역 가능",
      preview?.official ? "done" : "partial",
      preview?.official
        ? `스트리밍 사이트 자체에 공식 ${previewTargetLabel} 자막이 있어 바로 띄울 수 있습니다.`
        : `아직 제작된 자막 파일이 없습니다. 내장 자막을 번역하세요.`,
    );
  } else {
    _setWatchSummary(
      "완성 자막 없음 · 녹음 필요",
      "partial",
      `내장 대본이 없습니다. 영상의 음성을 녹음해 자막을 만드세요.`,
    );
  }
}

function _isAdSkipSupportedUrl(rawUrl) {
  if (!rawUrl || typeof rawUrl !== "string") return false;
  if (globalThis.JimakuVideoState?.isAdSupportedStreamingUrl) {
    return globalThis.JimakuVideoState.isAdSupportedStreamingUrl(rawUrl);
  }
  try {
    const host = new URL(rawUrl).hostname.toLowerCase();
    return (
      host === "netflix.com"
      || host.endsWith(".netflix.com")
      || host === "tving.com"
      || host.endsWith(".tving.com")
    );
  } catch (_error) {
    return false;
  }
}

async function initWatchCard() {
  const adSkipRow = document.getElementById("adSkipSyncRow");
  const adSkipToggle = document.getElementById("adSkipSyncEnabled");
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  const subtitleService = tab ? _subtitleServiceForUrl(tab.url || "") : "";
  const isWebPage = Boolean(tab && /^https?:/i.test(tab.url || ""));

  _watchCardContext.noWebPage = !isWebPage;
  const source = document.getElementById("studioSource");
  if (source) source.textContent = ({ netflix: "NETFLIX", tving: "TVING", prime: "PRIME VIDEO" })[subtitleService] || "현재 탭";

  if (adSkipRow) {
    adSkipRow.hidden = !_isAdSkipSupportedUrl(tab?.url || "");
  }

  for (const [mode, id] of Object.entries(WATCH_MODE_BUTTONS)) {
    document.getElementById(id)?.addEventListener("click", () => {
      _setWatchMode(mode);
    });
    // role="tablist" 이므로 좌우 화살표로 방식을 옮길 수 있게 합니다.
    document.getElementById(id)?.addEventListener("keydown", (event) => {
      if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
      const ids = Object.values(WATCH_MODE_BUTTONS);
      const step = event.key === "ArrowRight" ? 1 : -1;
      const nextId = ids[(ids.indexOf(id) + step + ids.length) % ids.length];
      const nextButton = document.getElementById(nextId);
      if (!nextButton || nextButton.disabled) return;
      event.preventDefault();
      nextButton.focus();
      _setWatchMode(Object.keys(WATCH_MODE_BUTTONS)[ids.indexOf(nextId)]);
    });
  }
  const translateButton = document.getElementById("modeBtnNetflix");
  if (translateButton && !subtitleService) {
    translateButton.disabled = true;
    const platforms = translateButton.querySelector(".mode-btn__sub");
    if (platforms) platforms.textContent = "넷플릭스·티빙·프라임 전용";
    translateButton.title = "넷플릭스·티빙·프라임 재생 화면에서만 쓸 수 있습니다";
  }

  const stored = await chrome.storage.local.get(["adSkipSyncEnabled"]);
  if (adSkipToggle) {
    adSkipToggle.checked = stored.adSkipSyncEnabled !== false;
    adSkipToggle.addEventListener("change", () => {
      chrome.storage.local.set({ adSkipSyncEnabled: adSkipToggle.checked });
    });
  }

  if (!tab || !isWebPage) {
    _setWatchSummary("영상 없음", "incomplete", "영상이 재생 중인 탭에서 팝업을 열어 주세요.");
    _setWatchMode("record");
    return;
  }

  const [recording, subtitleLive, activeSub] = await Promise.all([
    getState(),
    subtitleService
      ? sendMessage({ target: "background", type: "GET_LIVE_TRANSLATION_STATE", tabId: tab.id })
      : Promise.resolve({}),
    _getActiveSubtitleForTab(tab),
  ]);
  const preview = subtitleService
    ? await sendMessage({ target: "background", type: "PREVIEW_LIVE_SUBTITLES", tabId: tab.id })
    : null;
  const subtitlesReady = Boolean(preview?.available);
  const hasRecordedSubtitleLoaded = _isRecordedSubtitleActive(activeSub);
  const previewTargetLanguage = preview?.targetLanguage || (subtitleService === "prime" ? "ko" : "ja");
  const previewTargetLabel = _liveTargetLanguageLabel(previewTargetLanguage);

  // 새 객체로 바꾸면 refreshEngineInfo 가 먼저 넣은 speechBlocked 가 사라지므로 병합합니다.
  Object.assign(_watchCardContext, {
    tabId: tab.id,
    subtitlesReady,
    preview,
    previewTargetLabel,
    hasRecordedSubtitleLoaded,
    liveState: subtitleLive?.state || null,
  });
  _syncWatchCardWithRecordingState(recording);

  const recommended = subtitlesReady ? "netflix" : "record";
  let mode = recommended;
  if (recording.isRecording) mode = "record";
  else if (subtitleLive?.state || (subtitleService && hasRecordedSubtitleLoaded)) mode = "netflix";
  _setWatchMode(mode);

  if (subtitleService) {
    _initSubtitleTranslationPanel(tab, preview);
  }
  _renderWatchCardResume().catch(() => {});
}

function _initSubtitleTranslationPanel(tab, initialPreview) {
  const autoToggle = document.getElementById("liveTranslateAuto");
  const button = document.getElementById("btnLiveTranslate");

  chrome.storage.local.get(["liveTranslateAuto", "liveTranslatePrefs"]).then((stored) => {
    autoToggle.checked = stored.liveTranslateAuto === true;
    _livePrefsCache = stored.liveTranslatePrefs || {};
    if (_livePreviewCache && !_liveActionBusy && !button.classList.contains("stop")) {
      _renderLiveTranslationPreview(_livePreviewCache);
    }
  });
  autoToggle.addEventListener("change", () => {
    chrome.storage.local.set({ liveTranslateAuto: autoToggle.checked });
  });
  const rerenderOnLanguageChange = () => {
    if (_livePreviewCache && !_liveActionBusy && !button.classList.contains("stop")) {
      _renderLiveTranslationPreview(_livePreviewCache);
    }
  };
  document.getElementById("liveSourceLang")?.addEventListener("change", rerenderOnLanguageChange);
  document.getElementById("liveTargetLang")?.addEventListener("change", rerenderOnLanguageChange);

  button.addEventListener("click", async () => {
    if (_liveActionBusy) return;
    _liveActionBusy = true;
    ++_liveRefreshRevision;
    const stopRequested = button.classList.contains("stop");
    let rendered = false;
    button.disabled = true;
    try {
      if (button.dataset.recordedSubtitleActive === "1") {
        await hideCurrentSubtitle();
        delete button.dataset.recordedSubtitleActive;
        const updated = await _refreshLiveTranslation(tab.id, { preview: true, tab });
        rendered = !updated?.pending && !updated?.superseded;
        return;
      }
      const response = await sendMessage({ target: "background", type: "GET_LIVE_TRANSLATION_STATE", tabId: tab.id });
      if (response?.error || !Object.hasOwn(response || {}, "state")) {
        _showPopupToast("번역 상태를 확인하지 못해 작업을 변경하지 않았습니다. 다시 시도해 주세요.", true);
        return;
      }
      const current = response.state;
      const running = _isLiveTranslationRunning(current) || current?.status === "done";
      if (running !== stopRequested) {
        // 화면의 끄기 버튼이 새 유료 작업을 시작하거나, 켜기 버튼이 중지하지 않도록 합니다.
        if (current) _renderLiveTranslationState(current);
        else _renderLiveTranslationPreview(_livePreviewCache || initialPreview);
        rendered = true;
        _showPopupToast("번역 상태가 바뀌었습니다. 표시된 작업을 다시 확인하세요.", false, "warning");
        return;
      }
      if (running) {
        const stopped = await sendMessage({ target: "background", type: "STOP_LIVE_TRANSLATION", tabId: tab.id });
        if (stopped?.error) {
          _showPopupToast("번역 중지를 확인하지 못했습니다. 다시 시도해 주세요.", true);
          return;
        }
        const updated = await _refreshLiveTranslation(tab.id, { preview: true, tab });
        rendered = !updated?.pending && !updated?.superseded;
        return;
      }
      _setLiveTranslationStatus("준비 중", "processing");
      document.getElementById("liveTranslationDetail").textContent = "영상 자막을 받아 지마쿠 서버로 보내는 중입니다…";
      const choice = _currentLiveChoice();
      await _contextHintReady;
      const result = await sendMessage({
        target: "background",
        type: "START_LIVE_TRANSLATION",
        tabId: tab.id,
        engine: "local",
        sourceLanguage: choice.source,
        targetLanguage: choice.target,
        // 복원하거나 선택한 프리셋과 현재 수정 내용을 그대로 보냅니다.
        contextHint: document.getElementById("contextHint")?.value?.trim() || "",
      });
      if (result?.error) {
        _setLiveTranslationStatus("오류", "error");
        document.getElementById("liveTranslationDetail").textContent = result.error;
        if (/지마쿠 서버.*연결할 수 없습니다/i.test(result.error)) {
          _setServerOfflineBanner(true);
          _showPopupToast("지마쿠 서버가 꺼져 있습니다. 서버를 켠 후 다시 시도해 주세요.", true);
        }
        return;
      }
      if (choice.service) {
        _livePrefsCache = {
          ..._livePrefsCache,
          [choice.service]: { source: choice.source, target: choice.target },
        };
        await chrome.storage.local.set({ liveTranslatePrefs: _livePrefsCache });
      }
      await _refreshLiveTranslation(tab.id, { tab });
    } catch (error) {
      _showPopupToast(_serverErrorMessage(error, "번역 상태를 확인할 수 없습니다. 잠시 후 다시 시도하세요."), true);
    } finally {
      _liveActionBusy = false;
      // 대본 없음 등으로 새 화면이 잠근 버튼을 다시 열지 않습니다.
      if (!rendered) button.disabled = _serverOfflineLock && !button.classList.contains("stop");
    }
  });

  _refreshLiveTranslation(tab.id, { tab }).then((live) => {
    if (!live) _renderLiveTranslationPreview(initialPreview);
  });
  setInterval(() => _pollLiveTranslationTick(tab), 1500);
}

// 시작·중지 요청이 진행 중일 때는 폴링이 버튼과 문구를 덮어쓰지 않게 건너뜁니다.
let _liveActionBusy = false;
function _pollLiveTranslationTick(tab) {
  if (_liveActionBusy) return Promise.resolve(null);
  return _refreshLiveTranslation(tab.id, { tab }).catch(() => {});
}

function _updateSelectiveLanguageUi(settings) {
  const enabledToggle = document.getElementById("selectiveLanguageEnabled");
  const sourceSelect = document.getElementById("selectiveSourceLanguage");
  const outputSelect = document.getElementById("selectiveOutputLanguage");
  const description = document.getElementById("selectiveLanguageDescription");
  const badge = document.getElementById("selectiveLanguageRecordingBadge");
  if (!enabledToggle || !sourceSelect || !outputSelect) return;

  enabledToggle.checked = settings.enabled === true;
  sourceSelect.value = settings.sourceLanguage || "ja";
  outputSelect.value = settings.outputLanguage || "ja";
  sourceSelect.disabled = !enabledToggle.checked;
  outputSelect.disabled = !enabledToggle.checked;

  const sourceLabel = SELECTIVE_LANGUAGE_LABELS[sourceSelect.value] || sourceSelect.value;
  const outputLabel = SELECTIVE_LANGUAGE_LABELS[outputSelect.value] || outputSelect.value;
  if (description) {
    description.textContent = enabledToggle.checked
      ? `${sourceLabel} 발화만 골라 ${outputLabel} 자막으로 만듭니다. 혼합 언어 안전 프리셋이 자동 적용됩니다.`
      : "기본값은 꺼짐입니다. 일반 한국어 방송 자막화에는 영향을 주지 않습니다.";
  }
  if (badge) {
    badge.hidden = !enabledToggle.checked;
    badge.textContent = enabledToggle.checked
      ? `선택 언어 모드 · ${sourceLabel} 음성 → ${outputLabel} 자막`
      : "";
  }
}

function initSelectiveLanguageSettings() {
  const enabledToggle = document.getElementById("selectiveLanguageEnabled");
  const sourceSelect = document.getElementById("selectiveSourceLanguage");
  const outputSelect = document.getElementById("selectiveOutputLanguage");
  if (!enabledToggle || !sourceSelect || !outputSelect) return;

  chrome.storage.local.get("selectiveLanguageSettings", (result) => {
    _updateSelectiveLanguageUi(result.selectiveLanguageSettings || {
      enabled: false,
      sourceLanguage: "ja",
      outputLanguage: "ja",
    });
  });

  const save = () => {
    const settings = {
      enabled: enabledToggle.checked === true,
      sourceLanguage: sourceSelect.value || "ja",
      outputLanguage: outputSelect.value || "ja",
    };
    chrome.storage.local.set({ selectiveLanguageSettings: settings });
    _updateSelectiveLanguageUi(settings);
  };
  enabledToggle.addEventListener("change", save);
  sourceSelect.addEventListener("change", save);
  outputSelect.addEventListener("change", save);
}

function getSelectiveLanguageSettings() {
  const enabledToggle = document.getElementById("selectiveLanguageEnabled");
  const sourceSelect = document.getElementById("selectiveSourceLanguage");
  const outputSelect = document.getElementById("selectiveOutputLanguage");
  if (enabledToggle && sourceSelect && outputSelect) {
    return Promise.resolve({
      enabled: enabledToggle.checked === true,
      sourceLanguage: sourceSelect.value || "ja",
      outputLanguage: outputSelect.value || "ja",
    });
  }
  return new Promise((resolve) => {
    chrome.storage.local.get("selectiveLanguageSettings", (result) => {
      resolve(result.selectiveLanguageSettings || {
        enabled: false,
        sourceLanguage: "ja",
        outputLanguage: "ja",
      });
    });
  });
}

/**
 * 파이프라인 토글 초기화 (VAD / Demucs / 누락 복구 / AI 교정)
 * - 서버에서 현재 설정을 가져와 토글 상태를 반영
 * - 토글 변경 시 서버에 PUT 요청
 */
async function initPipelineToggles() {
  const toggleVad = document.getElementById("toggleVad");
  const toggleDemucs = document.getElementById("toggleDemucs");
  const toggleGapRescue = document.getElementById("toggleGapRescue");
  const statusEl = document.getElementById("pipelineSettingsStatus");
  const toggles = [toggleVad, toggleDemucs, toggleGapRescue];

  if (toggles.some(toggle => !toggle)) return;

  function setControlsEnabled(enabled) {
    toggles.forEach(toggle => {
      toggle.disabled = !enabled;
    });
  }

  function setStatus(message, state = "") {
    if (!statusEl) return;
    statusEl.textContent = message;
    statusEl.className = `pipeline-settings-status${state ? ` ${state}` : ""}`;
  }

  function applyConfig(config) {
    toggleVad.checked = config.vad_enabled ?? false;
    toggleDemucs.checked = config.demucs_enabled ?? true;
    toggleGapRescue.checked = config.stt_gap_rescue_enabled ?? true;
  }

  // 서버에서 현재 설정 로드
  setControlsEnabled(false);
  setStatus("서버 설정 확인 중...");
  try {
    const apiBase = await getApiBase();
    const response = await fetchWithTimeout(`${apiBase}/api/config`);
    if (!response.ok) throw new Error(`설정 조회 실패 (${response.status})`);
    applyConfig(await response.json());
    setControlsEnabled(true);
    setStatus("서버 설정과 동기화됨", "success");
  } catch (error) {
    setStatus("서버 연결 안 됨 · 설정 상태를 확인할 수 없음", "error");
    console.error("파이프라인 설정 조회 실패:", error);
  }

  // 토글 변경 이벤트
  async function updatePipelineConfig(toggle, field) {
    const value = toggle.checked;
    const previousValue = !value;
    toggle.disabled = true;
    setStatus("설정 저장 중...");
    try {
      const apiBase = await getApiBase();
      const response = await fetchWithTimeout(`${apiBase}/api/config`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ [field]: value }),
      });
      if (!response.ok) throw new Error(`설정 저장 실패 (${response.status})`);
      applyConfig(await response.json());
      refreshEngineInfo(apiBase).catch(() => {});
      setStatus("설정 저장 완료", "success");
    } catch (e) {
      toggle.checked = previousValue;
      setStatus("저장 실패 · 서버 연결을 확인하세요", "error");
      console.error("파이프라인 설정 업데이트 실패:", e);
    } finally {
      toggle.disabled = false;
    }
  }

  toggleVad.addEventListener("change", () => {
    updatePipelineConfig(toggleVad, "vad_enabled");
  });

  toggleDemucs.addEventListener("change", () => {
    updatePipelineConfig(toggleDemucs, "demucs_enabled");
  });

  toggleGapRescue.addEventListener("change", () => {
    updatePipelineConfig(toggleGapRescue, "stt_gap_rescue_enabled");
  });

}

/**
 * 백엔드에 Google Drive 폴더 ID를 동기화합니다.
 * 익스텐션에서 연결한 폴더를 백엔드 업로드 대상으로 통일하기 위함.
 * 실패해도 무시 (백엔드 미연결 시에도 익스텐션 단독 사용 가능).
 */
async function _syncGDriveFolderToBackend(folderId, enabled) {
  try {
    const apiBase = await getApiBase();
    await fetchWithTimeout(`${apiBase}/api/subtitles/config`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        gdrive_enabled: enabled,
        gdrive_folder_id: folderId || "",
      }),
    });
    console.log(`[Jimaku] 백엔드 GDrive 동기화: folder=${folderId}, enabled=${enabled}`);
    if (enabled && folderId) {
      fetchWithTimeout(`${apiBase}/api/gdrive/sync`, { method: "POST" }).catch(() => {});
    }
  } catch {
    // 백엔드 미연결 — 무시 (다음 팝업 열 때 재시도됨)
    console.warn("[Jimaku] 백엔드 GDrive 동기화 실패 (무시)");
  }
}

/**
 * Google Drive 클라우드 동기화 설정 초기화
 * 공개 공유 링크 사용 — OAuth 불필요
 * "연결" 버튼으로 연결/해제를 토글합니다.
 */
function initGDriveSettings() {
  const urlInput = document.getElementById("gdriveUrl");
  const btnConnect = document.getElementById("btnGdriveConnect");
  const connectStatus = document.getElementById("gdriveConnectStatus");

  // 저장된 설정 불러오기 & UI 반영 + 백엔드 동기화
  chrome.storage.local.get(["gdriveMetadataUrl", "gdriveInputUrl", "gdriveConnected", "gdriveFolderId"], async (result) => {
    if (result.gdriveInputUrl) {
      urlInput.value = result.gdriveInputUrl;
    }

    if (result.gdriveConnected) {
      let connectedFolderId = result.gdriveFolderId || "";
      const inputFileId = !String(result.gdriveInputUrl || "").includes("/folders/")
        ? jimakuGDrive.extractId(result.gdriveMetadataUrl || result.gdriveInputUrl)
        : null;
      if (inputFileId && (!connectedFolderId || connectedFolderId === inputFileId)) {
        let metadataDocument = null;
        try {
          metadataDocument = await jimakuGDrive.fetchMetadata(result.gdriveMetadataUrl);
        } catch {
          // 백엔드 복구 경로가 이어서 시도됩니다.
        }
        const recoveredParentId = await _resolveGDriveFolderId(
          result.gdriveMetadataUrl || result.gdriveInputUrl,
          metadataDocument,
        );
        if (recoveredParentId) {
          connectedFolderId = recoveredParentId;
          await _storageSet({ gdriveFolderId: connectedFolderId });
        }
      }
      _setGDriveConnectedUI(
        true,
        urlInput,
        btnConnect,
        connectStatus,
        result.gdriveMetadataUrl,
        connectedFolderId,
      );

      // 팝업 열릴 때마다 백엔드에 폴더 ID 동기화 (디바이스 간 .env 차이 해소)
      if (connectedFolderId) {
        _syncGDriveFolderToBackend(connectedFolderId, true)
          .then(() => _syncHintPresetsWithDrive({ push: true }));
      }
    } else if (result.gdriveConnected === undefined) {
      // 새 기기/프로필에서 사용자가 아직 해제하지 않았고 백엔드에 Google Drive가 이미 연결돼 있으면 자동 복원합니다.
      try {
        const apiBase = await getApiBase();
        const cfgResp = await fetchWithTimeout(`${apiBase}/api/config`, { cache: "no-store" });
        if (cfgResp.ok) {
          const cfg = await cfgResp.json();
          const folderId = String(cfg?.gdrive_folder_id || "").trim();
          if (cfg?.gdrive_enabled && folderId) {
            let metadataUrl = "";
            try {
              const metaResp = await fetchWithTimeout(
                `${apiBase}/api/gdrive/metadata-url?folder_id=${encodeURIComponent(folderId)}`,
                { cache: "no-store" },
              );
              if (metaResp.ok) {
                const metaData = await metaResp.json();
                metadataUrl = String(metaData?.url || "").trim();
              }
            } catch {
              // metadata-url 조회 실패 시 Drive API 폴백 시도
            }
            if (!metadataUrl) {
              metadataUrl = (await jimakuGDrive.findMetadataInFolder(folderId).catch(() => "")) || "";
            }
            const inputUrl = `https://drive.google.com/drive/folders/${folderId}`;
            await _storageSet({
              gdriveConnected: true,
              gdriveFolderId: folderId,
              gdriveInputUrl: inputUrl,
              gdriveMetadataUrl: metadataUrl,
            });
            urlInput.value = inputUrl;
            _setGDriveConnectedUI(true, urlInput, btnConnect, connectStatus, metadataUrl, folderId);
            await _syncHintPresetsWithDrive({ push: false }).catch(() => {});
            await refreshSubtitleList().catch(() => {});
          }
        }
      } catch {
        // 백엔드 미연결 시 조용히 수동 입력 대기 상태를 유지합니다.
      }
    }
  });

  // 연결 / 연결 해제 버튼
  btnConnect.addEventListener("click", async () => {
    const isConnected = btnConnect.dataset.connected === "true";

    if (isConnected) {
      // 연결 해제
      chrome.storage.local.set({ gdriveConnected: false });
      _setGDriveConnectedUI(false, urlInput, btnConnect, connectStatus);

      // 백엔드에 Google Drive 비활성화 전달
      await _syncGDriveFolderToBackend("", false);
      _setPresetSyncStatus("이 기기에 저장됨 · Google Drive 연결 시 자동 공유");

      await refreshSubtitleList();
      return;
    }

    // 연결 시도
    const inputUrl = urlInput.value.trim();
    if (!inputUrl) {
      connectStatus.textContent = "공유 폴더 URL을 입력하세요";
      connectStatus.className = "connection-status error";
      return;
    }

    connectStatus.textContent = "연결 중...";
    connectStatus.className = "connection-status";
    btnConnect.disabled = true;

    try {
      // 입력값 분석: metadata.json 직접 URL인지, 폴더 URL인지
      let metadataUrl = inputUrl;

      if (inputUrl.includes("/folders/")) {
        // ── 폴더 URL → metadata.json 검색 ──
        const folderId = jimakuGDrive.extractId(inputUrl);
        if (!folderId) {
          connectStatus.textContent = "올바른 Google Drive 폴더 URL이 아닙니다.";
          connectStatus.className = "connection-status error";
          btnConnect.disabled = false;
          return;
        }

        let foundUrl = null;

        // 1차: 백엔드 Drive API로 검색 (백엔드가 있는 경우)
        try {
          const apiBase = await getApiBase();
          const response = await fetchWithTimeout(`${apiBase}/api/gdrive/metadata-url?folder_id=${folderId}`);
          if (response.ok) {
            const data = await response.json();
            foundUrl = data.url || null;
          }
        } catch {
          // 백엔드 미연결 — 무시하고 다음 방법 시도
        }

        // 2차: Google Drive API + API 키로 직접 검색 (백엔드 없이도 작동)
        if (!foundUrl) {
          foundUrl = await jimakuGDrive.findMetadataInFolder(folderId);
        }

        if (foundUrl) {
          metadataUrl = foundUrl;
        } else {
          // metadata.json이 아직 없는 새 폴더 — 폴더 ID만으로 연결 허용
          const connectedFolderId = folderId;

          chrome.storage.local.set({
            gdriveMetadataUrl: "",  // 아직 없음 — 자막 생성 후 자동 감지
            gdriveInputUrl: inputUrl,
            gdriveConnected: true,
            gdriveFolderId: connectedFolderId,
          });
          _setGDriveConnectedUI(
            true,
            urlInput,
            btnConnect,
            connectStatus,
            "",
            connectedFolderId,
          );

          // 백엔드에 폴더 ID 동기화 (업로드 대상 통일)
          await _syncGDriveFolderToBackend(connectedFolderId, true);
          await _syncHintPresetsWithDrive({ push: true });

          await refreshSubtitleList();
          btnConnect.disabled = false;
          return;
        }
      }

      // metadata.json 다운로드 URL 형식으로 변환
      if (!metadataUrl.includes("usercontent.google.com") && !metadataUrl.includes("export=download")) {
        const fileId = jimakuGDrive.extractId(metadataUrl);
        if (fileId) {
          metadataUrl = jimakuGDrive.getDownloadUrl(fileId);
        }
      }

      const ok = await jimakuGDrive.testConnection(metadataUrl);
      if (ok) {
        // 폴더 링크는 바로 사용하고, 기존에 복사된 metadata.json 파일 링크는
        // 부모 폴더를 찾아 프리셋과 자막이 같은 공유 폴더를 사용하게 합니다.
        let connectedFolderId = inputUrl.includes("/folders/")
          ? (jimakuGDrive.extractId(inputUrl) || "")
          : "";
        if (!connectedFolderId) {
          let metadataDocument = null;
          try {
            metadataDocument = await jimakuGDrive.fetchMetadata(metadataUrl);
          } catch {
            // 연결 테스트가 성공했으므로 이 재조회 실패는 복구 API로 보완합니다.
          }
          connectedFolderId = await _resolveGDriveFolderId(metadataUrl, metadataDocument);
        }

        chrome.storage.local.set({
          gdriveMetadataUrl: metadataUrl,
          gdriveInputUrl: inputUrl,
          gdriveConnected: true,
          gdriveFolderId: connectedFolderId,
        });
        _setGDriveConnectedUI(
          true,
          urlInput,
          btnConnect,
          connectStatus,
          metadataUrl,
          connectedFolderId,
        );

        // 백엔드에 폴더 ID 동기화 (업로드 대상 통일)
        await _syncGDriveFolderToBackend(connectedFolderId, true);
        await _syncHintPresetsWithDrive({ push: true });

        await refreshSubtitleList();
      } else {
        connectStatus.textContent = "접근 실패 (공유 설정을 확인하세요)";
        connectStatus.className = "connection-status error";
        btnConnect.disabled = false;
      }
    } catch (e) {
      connectStatus.textContent = "실패: " + e.message;
      connectStatus.className = "connection-status error";
      btnConnect.disabled = false;
    }
  });
}

/**
 * Google Drive 연결 상태에 따라 UI를 업데이트합니다.
 */
function _setGDriveConnectedUI(
  connected,
  urlInput,
  btnConnect,
  connectStatus,
  metadataUrl,
  folderId = "",
) {
  if (connected) {
    btnConnect.textContent = "연결 해제";
    btnConnect.dataset.connected = "true";
    btnConnect.disabled = false;
    urlInput.disabled = true;

    // 다른 디바이스에는 metadata 파일보다 루트 공유 폴더 URL을 전달해야
    // 자막뿐 아니라 프리셋 파일도 함께 찾을 수 있습니다.
    const shareUrl = folderId
      ? `https://drive.google.com/drive/folders/${folderId}`
      : metadataUrl;
    let statusHtml = metadataUrl ? "연결됨 (클라우드)" : "연결됨 (자막 생성 후 동기화 시작)";
    if (shareUrl) {
      statusHtml += ` <a href="#" class="gdrive-copy-url" title="다른 디바이스에서 이 URL을 입력하세요">[URL 복사]</a>`;
    }
    connectStatus.innerHTML = statusHtml;
    connectStatus.className = "connection-status success";

    // URL 복사 이벤트
    const copyLink = connectStatus.querySelector(".gdrive-copy-url");
    if (copyLink) {
      copyLink.addEventListener("click", (e) => {
        e.preventDefault();
        navigator.clipboard.writeText(shareUrl).then(() => {
          copyLink.textContent = "[복사됨!]";
          setTimeout(() => { copyLink.textContent = "[URL 복사]"; }, 2000);
        });
      });
    }
  } else {
    btnConnect.textContent = "연결";
    btnConnect.dataset.connected = "false";
    btnConnect.disabled = false;
    urlInput.disabled = false;
    connectStatus.textContent = "";
    connectStatus.className = "connection-status";
  }
}

async function refreshEngineInfo(apiBase) {
  const infoEl = document.getElementById("engineInfo");
  if (!infoEl) return;

  try {
    const response = await fetchWithTimeout(`${apiBase}/api/config`);
    const config = await response.json();

    for (const id of ["toggleVad", "toggleDemucs"]) {
      const row = document.getElementById(id)?.closest(".toggle-row");
      if (row) row.hidden = Boolean(config.cloud_only);
    }
    _watchCardContext.speechBlocked = Boolean(config.cloud_only && !config.allow_gcp_free_trial_speech);
    try {
      _syncWatchCardWithRecordingState(_latestRecordingState);
    } catch (_error) { /* 시청 카드가 아직 준비되지 않았으면 다음 갱신에서 맞춥니다. */ }
    const recordDescription = document.querySelector(".recording-mode-desc");
    const recordSub = _latestRecordingState?.isRecording ? null : document.querySelector("#modeBtnRecord .mode-btn__sub");
    if (_watchCardContext.speechBlocked) {
      if (recordDescription) recordDescription.textContent = "클라우드 음성 인식이 꺼져 있습니다. 녹음은 보관되며 나중에 자막으로 만들 수 있습니다.";
      if (recordSub) recordSub.textContent = "녹음 파일 보관";
    } else {
      if (recordDescription) recordDescription.textContent = "영상이 끝나면 음성 인식과 번역을 시작합니다.";
      if (recordSub) recordSub.textContent = "음성 인식과 싱크 보정";
    }
    const sttLabel = config.stt_engine === "mlx" ?
                      (config.cohere_mlx_available ? "Cohere Transcribe 2 (한국어) · Whisper MLX" : "mlx-whisper (Apple Silicon)") :
                      config.stt_engine === "local" ? "faster-whisper (로컬)" :
                      config.stt_engine === "google_cloud_speech" ? "Google Cloud Speech-to-Text V2" :
                      config.stt_engine || "-";
    const translationLabel = config.translation_engine === "ollama"
      ? `Ollama 로컬 (${config.ollama_translation_model || "translategemma:12b"})`
      : config.translation_engine === "google_cloud_nmt"
      ? (config.google_cloud_translation_model === "general/translation-llm"
          ? "Google Cloud Translation (Translation LLM)"
          : "Google Cloud Translation (NMT)")
      : config.translation_engine === "opencode_go"
      ? `OpenCode Go (${config.opencode_go_translation_model || "gpt-6-luna"})`
      : config.translation_engine;
    const reviewModelName = (config.review_mode || "ollama") === "opencode_go"
      ? (() => {
          const jaModel = config.opencode_go_review_model || "gpt-6-luna";
          const koModel = config.opencode_go_ko_review_model || jaModel;
          return koModel !== jaModel ? `KO:${koModel} / JA:${jaModel}` : jaModel;
        })()
      : (config.ollama_review_model || "gemma4:12b");
    const reviewLabel = config.review_enabled
      ? `${config.review_mode || "ollama"} · ${reviewModelName} (ON)`
      : "사용 안 함 (OFF)";
    const ollamaStateClass = config.ollama_ready ? "ready" : "warning";
    const ollamaStateLabel = config.ollama_ready ? "준비됨" : (config.ollama_status_message || "확인 필요");
    const cloudProjectLabel = config.google_cloud_translation_project
      ? `${config.google_cloud_translation_project} (${config.google_cloud_translation_available ? "연결됨" : "인증 확인 필요"})`
      : "미설정";
    const ollamaLine = config.cloud_only ? "" : `
      <div><span class="label">Ollama 주소:</span> <span class="value">${escapeHtml(config.ollama_base_url)}</span></div>
      <div><span class="label">로컬 모델:</span> <span class="engine-state ${ollamaStateClass}">${escapeHtml(ollamaStateLabel)}</span></div>`;

    infoEl.innerHTML = `
      <div><span class="label">음성 인식 엔진:</span> <span class="value">${escapeHtml(sttLabel)}</span></div>
      ${config.cloud_only
        ? `<div><span class="label">음성 인식:</span> ${config.allow_gcp_free_trial_speech ? "사용 허용" : "사용 꺼짐 · 녹음 보관 가능"}</div>`
        : `<div><span class="label">${config.cohere_mlx_available ? "Whisper 복구 모델:" : "음성 인식 모델:"}</span> <span class="value">${escapeHtml(config.whisper_model_size)}</span></div>`}
      <div><span class="label">번역 엔진:</span> <span class="value">${escapeHtml(translationLabel)}</span></div>
      <div><span class="label">Cloud 프로젝트:</span> <span class="value">${escapeHtml(cloudProjectLabel)}</span></div>
      <div><span class="label">Adaptive MT:</span> <span class="value">${config.google_cloud_translation_adaptive_glossary !== false ? "사용" : "사용 안 함"}</span></div>
      ${ollamaLine}
      <div><span class="label">교정:</span> <span class="value">${escapeHtml(reviewLabel)}</span></div>
      <div><span class="label">오디오 청크:</span> <span class="value">${config.audio_chunk_minutes}분</span></div>
      <div><span class="label">음성 인식 작업 수:</span> <span class="value">${config.stt_max_workers}개</span></div>
      <div><span class="label">누락 대사 복구:</span> <span class="value">${config.stt_gap_rescue_enabled ? "사용" : "사용 안 함"}</span></div>
      <div><span class="label">번역 배치:</span> <span class="value">${config.translation_batch_size}개</span></div>
    `;
  } catch (e) {
    infoEl.innerHTML = '<p>설정 정보를 가져올 수 없습니다.</p>';
  }
}

// ─── 백엔드 연결 상태 ───

// 서버가 꺼져 있으면 새로 시작하는 버튼을 막습니다. 이미 도는 녹음의 "중지" 는 막지 않습니다.
let _serverOfflineLock = false;

function _applyServerOfflineLock() {
  const note = document.getElementById("offlineActionNote");
  const recording = Boolean(_latestRecordingState?.isRecording);
  const recordBtn = document.getElementById("btnRecord");
  if (recordBtn && !_recordingActionBusy && !recording) recordBtn.disabled = _serverOfflineLock;
  const liveBtn = document.getElementById("btnLiveTranslate");
  if (liveBtn && !liveBtn.classList.contains("stop")) {
    if (_serverOfflineLock) {
      // 다른 이유로 이미 잠긴 버튼은 표시하지 않아야 풀 때 함께 켜지지 않습니다.
      if (!liveBtn.disabled) liveBtn.dataset.offlineLocked = "1";
      liveBtn.disabled = true;
    } else if (liveBtn.dataset.offlineLocked === "1") {
      delete liveBtn.dataset.offlineLocked;
      liveBtn.disabled = false;
    }
  }
  if (note) note.hidden = !_serverOfflineLock;
}

function _setServerOfflineBanner(visible, message = "") {
  _serverOfflineLock = Boolean(visible);
  _applyServerOfflineLock();
  const banner = document.getElementById("serverOfflineBanner");
  if (banner) {
    banner.hidden = !visible;
    if (message) {
      const descEl = banner.querySelector(".server-offline-banner__desc");
      if (descEl) descEl.textContent = message;
    }
  }
  const badge = document.getElementById("statusBadge");
  if (badge && !_latestRecordingState?.isRecording && !_getActiveBackgroundJob()) {
    if (visible) {
      badge.textContent = "서버 꺼짐";
      badge.className = "status-badge error";
    } else if (badge.textContent === "서버 꺼짐") {
      badge.textContent = "대기 중";
      badge.className = "status-badge";
    }
  }
}

/**
 * 백엔드 서버 연결 상태를 확인하고 헤더 인디케이터와 배너를 업데이트합니다.
 */
async function checkBackendConnection() {
  const dot = document.getElementById("connDot");
  const statusText = document.getElementById("connStatusText");

  const setConnectionLabel = (label) => {
    if (dot) dot.title = label;
    if (statusText) statusText.textContent = label;
  };

  try {
    const apiBase = await getApiBase();
    setConnectionLabel("백엔드 연결 확인 중…");
    const response = await fetch(`${apiBase}/health`, { signal: AbortSignal.timeout(5000) });
    const data = await response.json();

    if (data.status === "healthy") {
      if (dot) dot.classList.add("connected");
      _setServerOfflineBanner(false);
      if (data.ollama === "unreachable") {
        if (dot) dot.classList.add("ollama-warning");
        setConnectionLabel("백엔드 연결됨, Ollama 연결 끊김");
      } else {
        if (dot) dot.classList.remove("ollama-warning");
        setConnectionLabel("백엔드 연결됨");
      }
      return true;
    } else {
      if (dot) {
        dot.classList.remove("connected");
        dot.classList.remove("ollama-warning");
      }
      setConnectionLabel("백엔드 응답 이상");
      _setServerOfflineBanner(true, "서버 응답이 비정상입니다. 서버를 다시 시작해 주세요.");
      return false;
    }
  } catch {
    if (dot) {
      dot.classList.remove("connected");
      dot.classList.remove("ollama-warning");
    }
    setConnectionLabel("백엔드 미연결");
    _setServerOfflineBanner(true, "자막 번역·녹음을 사용하려면 서버를 먼저 실행해 주세요.");
    return false;
  }
}

// ─── 유틸리티 ───

// 서버 요청에 제한 시간을 붙입니다. 호출부가 signal 을 직접 주면 그대로 씁니다.
function fetchWithTimeout(url, options = {}, timeoutMs = FETCH_TIMEOUT_MS) {
  if (options.signal) return fetch(url, options);
  return fetch(url, { ...options, signal: AbortSignal.timeout(timeoutMs) });
}

// 서비스 워커가 응답하지 못하면 lastError 가 남습니다. 빈 객체를 성공처럼 돌려주면
// 녹음 시작이 알림 없이 끝나므로 error 로 알립니다.
function sendMessage(message) {
  return new Promise((resolve) => {
    chrome.runtime.sendMessage(message, (response) => {
      const lastError = chrome.runtime.lastError;
      if (lastError) {
        resolve({
          error: lastError.message || "확장 프로그램 내부 통신에 실패했습니다.",
          errorCode: "extension_message_failed",
        });
        return;
      }
      resolve(response || {});
    });
  });
}

function getState() {
  return sendMessage({ target: "background", type: "GET_STATE" });
}

function _manualStopConfirmMessage(plan, elapsedLabel) {
  if (plan?.action === "finalize") {
    return `녹음을 끝내고 자막을 만들까요?${elapsedLabel}`;
  }
  const ratio = plan?.watchedRatio;
  const position = Number.isFinite(ratio) ? `영상의 ${Math.floor(ratio * 100)}% 지점입니다.\n` : "";
  if (plan?.action === "discard") {
    return position + `이번 녹음을 중지하고 폐기할까요?${elapsedLabel}\n`
      + "녹음 파일과 기록을 삭제하며 자막을 만들지 않습니다. 되돌릴 수 없습니다.\n취소하면 녹음을 계속합니다.";
  }
  return `녹음을 끝낼까요?${elapsedLabel}\n종료 여부를 확인할 수 없어 미완성으로 보관합니다. 자막은 만들지 않습니다.`;
}

let popupServerBaseResolver = null;
let popupServerBaseListenerInstalled = false;

function readPopupStoredServerBase() {
  return new Promise((resolve) => {
    chrome.storage.local.get("serverUrl", (result) => {
      resolve(result?.serverUrl || "");
    });
  });
}

function getPopupServerBaseResolver() {
  if (typeof JimakuApiBase === "undefined") return null;
  if (!popupServerBaseResolver) {
    popupServerBaseResolver = JimakuApiBase.createServerBaseResolver({
      readStoredServerBase: readPopupStoredServerBase,
      fetchImpl: (...args) => fetch(...args),
    });
  }
  if (!popupServerBaseListenerInstalled && chrome.storage?.onChanged?.addListener) {
    popupServerBaseListenerInstalled = true;
    chrome.storage.onChanged.addListener((changes, areaName) => {
      if (areaName === "local" && changes.serverUrl) {
        popupServerBaseResolver.invalidate();
      }
    });
  }
  return popupServerBaseResolver;
}

async function getApiBase() {
  const resolver = getPopupServerBaseResolver();
  if (!resolver) {
    return new Promise((resolve) => {
      chrome.storage.local.get("serverUrl", (result) => {
        resolve(result.serverUrl || API_BASE_DEFAULT);
      });
    });
  }
  try {
    return await resolver.resolve();
  } catch (_error) {
    return API_BASE_DEFAULT;
  }
}

function _parseLabelInput(raw) {
  if (!raw) return [];

  const values = [];
  const text = raw.replace(/\n/g, ",").trim();
  if (text.includes("#") && !text.includes(",")) {
    values.push(...(text.match(/#([^\s#,]+)/g) || []).map(v => v.replace(/^#/, "")));
    const residual = text.replace(/#[^\s#,]+/g, "").trim().replace(/^,|,$/g, "");
    if (residual) values.push(residual);
  } else {
    values.push(...text.split(","));
  }

  return _dedupeStrings(values.map(value => value.replace(/^#/, "").trim()));
}

// ─── GCP 무료 크레딧 · 실시간 동기화 ───

let _gcpBillingConsoleUrl = "https://console.cloud.google.com/billing";

function _gcpPhaseClass(phase) {
  const normalized = String(phase || "healthy").toLowerCase();
  if (normalized === "urgent" || normalized === "critical") return "is-critical";
  if (normalized === "warning") return "is-warning";
  if (normalized === "expired") return "is-expired";
  return "is-healthy";
}

function _formatGcpPillText(lifecycle) {
  if (!lifecycle || lifecycle.days_remaining == null) {
    return "GCP 크레딧";
  }
  const days = Number(lifecycle.days_remaining);
  const dday = days < 0 ? "만료" : `D-${days}`;
  const pctRaw = lifecycle.remaining_percent ?? lifecycle.synced_percent_remaining;
  if (pctRaw != null && Number.isFinite(Number(pctRaw))) {
    return `GCP ${dday} · ${Math.round(Number(pctRaw))}%`;
  }
  return `GCP ${dday}`;
}

function _formatGcpSyncTime(isoString) {
  if (!isoString) return "";
  const dt = new Date(isoString);
  if (Number.isNaN(dt.getTime())) return "";
  const hh = String(dt.getHours()).padStart(2, "0");
  const mm = String(dt.getMinutes()).padStart(2, "0");
  return `${hh}:${mm}`;
}

function _applyGcpLifecycleLinks(lifecycle) {
  const links = lifecycle?.lifecycle_links;
  if (!links || typeof links !== "object") return;

  const linkBindings = [
    ["linkGcpCredits", links.credits || links.credits_url || links.billing_credits],
    ["linkGcpCostBreakdown", links.cost_breakdown || links.reports || links.billing_reports],
    ["linkGcpManageBilling", links.manage_billing || links.billing_manage],
    ["linkCloudBilling", links.credits || links.billing_console || links.billing],
  ];

  for (const [id, href] of linkBindings) {
    if (!href) continue;
    const anchor = document.getElementById(id);
    if (anchor) anchor.href = href;
  }

  const primaryBillingUrl = links.credits || links.billing_console || links.billing;
  if (primaryBillingUrl) {
    _gcpBillingConsoleUrl = primaryBillingUrl;
  }
}

function _renderGcpChecklist(steps, doneIds) {
  const listEl = document.getElementById("gcpCancelChecklist");
  const progressEl = document.getElementById("gcpChecklistProgress");
  const safeSteps = Array.isArray(steps) ? steps : [];
  const doneSet = new Set(Array.isArray(doneIds) ? doneIds : []);
  const doneCount = safeSteps.filter((step) => doneSet.has(step.id)).length;

  if (progressEl) {
    progressEl.textContent = `${doneCount}/${safeSteps.length}`;
  }
  if (!listEl) return;
  if (safeSteps.length === 0) {
    listEl.innerHTML = '<p class="empty-message">체크리스트 항목을 불러오는 중입니다.</p>';
    return;
  }

  listEl.innerHTML = safeSteps.map((step) => {
    const checked = doneSet.has(step.id);
    const linkHtml = _isGoogleHttpsUrl(step.url)
      ? `<a href="${escapeHtml(step.url)}" target="_blank" rel="noopener noreferrer" class="gcp-checklist-link">콘솔 ↗</a>`
      : "";
    return `
      <label class="gcp-checklist-item${checked ? " is-done" : ""}">
        <input type="checkbox" class="gcp-checklist-checkbox" data-step-id="${escapeHtml(step.id)}" ${checked ? "checked" : ""}>
        <div class="gcp-checklist-body">
          <div class="gcp-checklist-title">
            <span>${escapeHtml(step.title || step.id)}</span>
            ${linkHtml}
          </div>
          ${step.desc ? `<div class="gcp-checklist-desc">${escapeHtml(step.desc)}</div>` : ""}
        </div>
      </label>
    `;
  }).join("");
}

function _renderGcpCreditSummary(payload) {
  const lifecycle = payload?.lifecycle || null;
  const creds = payload?.credentials || null;

  const pill = document.getElementById("gcpCreditPill");
  const pillText = document.getElementById("gcpCreditPillText");
  const ddayBadge = document.getElementById("gcpDdayBadge");
  const projectLabel = document.getElementById("gcpProjectLabel");
  const remainingEl = document.getElementById("gcpRemainingUsd");
  const spentEl = document.getElementById("gcpSpentUsd");
  const barEl = document.getElementById("gcpCreditBar");
  const endDateEl = document.getElementById("gcpEndDate");
  const authStateEl = document.getElementById("gcpCreditAuthState");
  const syncMetaEl = document.getElementById("gcpSyncMeta");
  const breakdownEl = document.getElementById("gcpUsageBreakdown");

  if (lifecycle && typeof lifecycle === "object") {
    const phaseClass = _gcpPhaseClass(lifecycle.phase);
    const days = lifecycle.days_remaining;
    const rawBudget = Number(lifecycle.credit_budget_usd ?? 300);
    const budget = Math.max(1, rawBudget);
    const spent = Math.max(0, Number(lifecycle.total_spent_usd ?? 0));
    const remaining = Math.max(0, Number(lifecycle.remaining_credit_usd ?? Math.max(0, budget - spent)));
    // 예산 0 은 아직 설정하지 않은 값입니다. 사용률 100% 로 보이지 않게 합니다.
    const usedPct = rawBudget > 0 ? Math.min(100, Math.max(0, (spent / budget) * 100)) : 0;
    const remainingPctRaw = lifecycle.remaining_percent ?? lifecycle.synced_percent_remaining;
    const hasRemainingPct = remainingPctRaw != null && Number.isFinite(Number(remainingPctRaw));

    if (lifecycle.billing_console_url) {
      _gcpBillingConsoleUrl = lifecycle.billing_console_url;
    }
    _applyGcpLifecycleLinks(lifecycle);

    if (pill && pillText) {
      pill.className = `gcp-pill ${phaseClass}`;
      pillText.textContent = _formatGcpPillText(lifecycle);
    }
    if (ddayBadge) {
      ddayBadge.className = `dday-badge ${phaseClass}`;
      ddayBadge.textContent = days == null ? "미설정" : (days < 0 ? "만료됨" : `D-${days}`);
    }
    if (projectLabel) {
      projectLabel.textContent = lifecycle.project_label || "내 GCP 무료 크레딧";
    }
    if (remainingEl) {
      remainingEl.textContent = lifecycle.display_remaining_formatted
        ? lifecycle.display_remaining_formatted
        : `$${remaining.toFixed(2)}`;
    }
    if (spentEl) {
      if (lifecycle.display_spent_formatted && lifecycle.display_original_formatted) {
        spentEl.textContent = `사용 ${lifecycle.display_spent_formatted} / ${lifecycle.display_original_formatted}`;
      } else if (lifecycle.display_spent_formatted) {
        spentEl.textContent = lifecycle.display_spent_formatted;
      } else {
        spentEl.textContent = `$${spent.toFixed(2)}`;
      }
    }
    if (barEl) {
      if (hasRemainingPct) {
        const clampedPct = Math.min(100, Math.max(0, Number(remainingPctRaw)));
        barEl.style.width = Number.isInteger(clampedPct)
          ? `${clampedPct}%`
          : `${clampedPct.toFixed(1)}%`;
      } else {
        barEl.style.width = `${usedPct.toFixed(1)}%`;
      }
    }
    if (endDateEl) {
      if (lifecycle.trial_end_date) {
        const ddaySuffix = days == null ? "" : (days < 0 ? " (만료됨)" : ` (D-${days})`);
        endDateEl.textContent = `만료일: ${lifecycle.trial_end_date}${ddaySuffix}`;
      } else {
        endDateEl.textContent = "만료일: -";
      }
    }
    const trialEndInput = document.getElementById("inputGcpTrialEndDate");
    if (trialEndInput && lifecycle.trial_end_date) {
      trialEndInput.value = lifecycle.trial_end_date;
    }
    const creditBudgetInput = document.getElementById("inputGcpCreditBudget");
    if (creditBudgetInput && lifecycle.credit_budget_usd != null) {
      creditBudgetInput.value = String(lifecycle.credit_budget_usd);
    }
    if (syncMetaEl) {
      if (lifecycle.last_synced_at || lifecycle.synced_credit_name) {
        const namePart = lifecycle.synced_credit_name ? ` · ${lifecycle.synced_credit_name}` : "";
        const pctPart = hasRemainingPct ? ` (${Math.round(Number(remainingPctRaw))}% 남음)` : "";
        const timePart = _formatGcpSyncTime(lifecycle.last_synced_at);
        syncMetaEl.textContent = `실시간 동기화됨${namePart}${pctPart}${timePart ? ` · ${timePart}` : ""}`;
        syncMetaEl.className = "gcp-sync-meta is-synced";
      } else {
        syncMetaEl.textContent = "";
        syncMetaEl.className = "gcp-sync-meta";
      }
    }
    if (breakdownEl) {
      const inChars = Math.max(0, Number(lifecycle.tracked_translation_input_chars || 0));
      const outChars = Math.max(0, Number(lifecycle.tracked_translation_output_chars || 0));
      const transSpent = Math.max(0, Number(lifecycle.tracked_translation_spent_usd || 0));
      const speechSpent = Math.max(0, Number(lifecycle.tracked_speech_spent_usd || 0));
      const parts = [];
      if (inChars > 0 || outChars > 0 || transSpent > 0) {
        const costText = transSpent > 0 && transSpent < 0.01 ? "<$0.01" : `$${transSpent.toFixed(2)}`;
        parts.push(`번역 입력 ${inChars.toLocaleString()}자 · 출력 ${outChars.toLocaleString()}자 (${costText})`);
      }
      if (speechSpent > 0) {
        const speechText = speechSpent < 0.01 ? "<$0.01" : `$${speechSpent.toFixed(2)}`;
        parts.push(`음성 인식 ${speechText}`);
      }
      breakdownEl.textContent = parts.length
        ? `자동 집계 · ${parts.join(" + ")}`
        : "";
    }

    if (Array.isArray(lifecycle.checklist_steps)) {
      _renderGcpChecklist(lifecycle.checklist_steps, lifecycle.cancel_checklist_done);
    }
  }

  if (authStateEl && creds && typeof creds === "object") {
    authStateEl.textContent = creds.nmt_available
      ? "GCP ADC 연결됨"
      : "GCP 인증 확인 필요";
  }
}

async function refreshGcpStatus() {
  const pill = document.getElementById("gcpCreditPill");
  const pillText = document.getElementById("gcpCreditPillText");
  try {
    const apiBase = await getApiBase();
    const response = await fetchWithTimeout(`${apiBase}/api/gcp/status`, { cache: "no-store" });
    if (response.ok) {
      const data = await response.json();
      _renderGcpCreditSummary(data);
      return data;
    }
  } catch (_error) {}

  if (pill && pillText) {
    pill.className = "gcp-pill is-offline";
    pillText.textContent = "GCP 오프라인";
  }
  return null;
}

// 만료일은 YYYY-MM-DD 만 보냅니다. 빈 값은 "만료일 지움" 이라는 뜻이므로 사용자가 확인해야 합니다.
// 예산 입력이 비어 있으면 0 으로 저장되지 않게 보내지 않습니다.
function _buildGcpTrialPayload(trialEndDate, budgetText) {
  const payload = {};
  if (trialEndDate === "") {
    payload.trial_end_date = "";
    payload.clearsEndDate = true;
  } else if (/^\d{4}-\d{2}-\d{2}$/.test(trialEndDate) && !Number.isNaN(Date.parse(trialEndDate))) {
    payload.trial_end_date = trialEndDate;
  } else {
    return { error: "만료일은 YYYY-MM-DD 형식의 날짜여야 합니다." };
  }
  if (budgetText !== "") {
    const budget = Number(budgetText);
    if (Number.isFinite(budget) && budget >= 0) payload.credit_budget_usd = budget;
  }
  return payload;
}

// 서버의 422 검증 문구를 그대로 보여 줍니다.
function _gcpLifecycleErrorText(detail, status) {
  const raw = detail?.detail;
  if (typeof raw === "string" && raw) return raw;
  if (Array.isArray(raw) && raw.length) {
    const messages = raw.map(item => item?.msg).filter(Boolean);
    if (messages.length) return messages.join(" / ");
  }
  return `저장 실패 (${status})`;
}

function initGcpCreditControls() {
  const pill = document.getElementById("gcpCreditPill");
  pill?.addEventListener("click", () => {
    const settingsTabBtn = document.getElementById("tab-button-settings");
    settingsTabBtn?.click();
    document.getElementById("gcpCreditCard")?.scrollIntoView({ behavior: "smooth", block: "nearest" });
  });

  document.getElementById("btnOpenGcpBilling")?.addEventListener("click", () => {
    chrome.tabs.create({
      url: _isGoogleHttpsUrl(_gcpBillingConsoleUrl)
        ? _gcpBillingConsoleUrl
        : "https://console.cloud.google.com/billing",
    });
  });

  const trialEditor = document.getElementById("gcpTrialEditor");
  const trialEndInput = document.getElementById("inputGcpTrialEndDate");
  const creditBudgetInput = document.getElementById("inputGcpCreditBudget");
  document.getElementById("btnEditGcpTrial")?.addEventListener("click", () => {
    if (!trialEditor) return;
    trialEditor.hidden = !trialEditor.hidden;
  });
  document.getElementById("btnCancelGcpTrial")?.addEventListener("click", () => {
    if (trialEditor) trialEditor.hidden = true;
  });
  document.getElementById("btnGcpTrialPlus90")?.addEventListener("click", () => {
    if (!trialEndInput) return;
    const target = new Date();
    target.setDate(target.getDate() + 90);
    const yyyy = target.getFullYear();
    const mm = String(target.getMonth() + 1).padStart(2, "0");
    const dd = String(target.getDate()).padStart(2, "0");
    trialEndInput.value = `${yyyy}-${mm}-${dd}`;
  });
  document.getElementById("btnSaveGcpTrial")?.addEventListener("click", async (event) => {
    const saveBtn = event.currentTarget;
    const trialEndDate = (trialEndInput?.value || "").trim();
    const budgetText = (creditBudgetInput?.value || "").trim();
    const payload = _buildGcpTrialPayload(trialEndDate, budgetText);
    if (payload.error) {
      _showPopupToast(payload.error, true);
      return;
    }
    if (payload.clearsEndDate && !confirm(
      "만료일을 지우면 무료 체험 만료 전 자동 전환 보호가 꺼집니다. 그래도 지울까요?",
    )) {
      return;
    }
    delete payload.error;
    delete payload.clearsEndDate;
    if (saveBtn) saveBtn.disabled = true;
    try {
      const apiBase = await getApiBase();
      const resp = await fetchWithTimeout(`${apiBase}/api/gcp/lifecycle`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (!resp.ok) {
        const detail = await resp.json().catch(() => ({}));
        throw new Error(_gcpLifecycleErrorText(detail, resp.status));
      }
      const updated = await resp.json();
      _renderGcpCreditSummary(updated);
      if (trialEditor) trialEditor.hidden = true;
      _showPopupToast("GCP 무료 체험 만료일을 저장했습니다.");
    } catch (err) {
      _showPopupToast(`만료일 저장 실패: ${err.message}`, true);
    } finally {
      if (saveBtn) saveBtn.disabled = false;
    }
  });

  document.getElementById("btnSyncGcpCredits")?.addEventListener("click", async (event) => {
    const btn = event.currentTarget;
    const syncMetaEl = document.getElementById("gcpSyncMeta");
    const creditsUrl =
      document.getElementById("linkGcpCredits")?.href
      || _gcpBillingConsoleUrl
      || "https://console.cloud.google.com/billing";

    if (btn) btn.disabled = true;
    try {
      const msg = { target: "background", type: "SYNC_GCP_CREDITS_FROM_TAB", creditsUrl };
      const res = await sendMessage(msg);

      if (res?.ok && res?.synced && res?.data) {
        _renderGcpCreditSummary(res.data);
        _showPopupToast("GCP 크레딧을 실시간 동기화했습니다.");
      } else if (res?.ok && res?.openedTab) {
        if (syncMetaEl) {
          syncMetaEl.textContent = "크레딧 페이지를 열었습니다. 불러오면 자동으로 반영됩니다.";
        }
        _showPopupToast("크레딧 페이지를 열었습니다. 불러오면 자동으로 반영됩니다.");
      } else {
        _showPopupToast(res?.error || "크레딧 동기화에 실패했습니다.", true);
      }
    } catch (err) {
      _showPopupToast(`크레딧 동기화 실패: ${err.message}`, true);
    } finally {
      if (btn) btn.disabled = false;
    }
  });

  const checklistEl = document.getElementById("gcpCancelChecklist");
  checklistEl?.addEventListener("change", async (event) => {
    const checkbox = event.target.closest?.(".gcp-checklist-checkbox");
    if (!checkbox) return;
    const allBoxes = Array.from(checklistEl.querySelectorAll(".gcp-checklist-checkbox"));
    const doneIds = allBoxes.filter((cb) => cb.checked).map((cb) => cb.dataset.stepId).filter(Boolean);
    const progressEl = document.getElementById("gcpChecklistProgress");

    checkbox.closest(".gcp-checklist-item")?.classList.toggle("is-done", checkbox.checked);
    if (progressEl) progressEl.textContent = `${doneIds.length}/${allBoxes.length}`;

    try {
      const apiBase = await getApiBase();
      const resp = await fetchWithTimeout(`${apiBase}/api/gcp/lifecycle`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ cancel_checklist_done: doneIds }),
      });
      if (!resp.ok) throw new Error(`체크리스트 저장 실패 (${resp.status})`);
      const updated = await resp.json();
      _renderGcpCreditSummary(updated);
    } catch (err) {
      checkbox.checked = !checkbox.checked;
      checkbox.closest(".gcp-checklist-item")?.classList.toggle("is-done", checkbox.checked);
      const revertedCount = allBoxes.filter((cb) => cb.checked).length;
      if (progressEl) progressEl.textContent = `${revertedCount}/${allBoxes.length}`;
      _showPopupToast(`체크리스트 저장 실패: ${err.message}`, true);
    }
  });

  if (chrome.runtime?.onMessage?.addListener) {
    chrome.runtime.onMessage.addListener((message) => {
      if (message?.type === "GCP_LIFECYCLE_UPDATED" && message?.data) {
        _renderGcpCreditSummary(message.data);
      }
    });
  }
}

// 속성값(data-title="…")에도 쓰이므로 따옴표까지 이스케이프합니다.
function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#039;");
}
