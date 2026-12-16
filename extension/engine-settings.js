// 음성 인식·번역·교정은 서로 다른 단계이므로 바뀐 단계의 설정만 저장합니다.
function engineSettingUpdate(id, value) {
  switch (id) {
    case "sttProvider": return { stt_engine: value };
    case "toggleGcpSpeechAutoFallback": return { gcp_speech_auto_fallback_enabled: value };
    case "gcpSpeechMinCreditPercent": return { gcp_speech_min_credit_percent: Number(value) };
    case "translationProvider": return { translation_engine: value };
    case "reviewProvider":
      return value === "off" ? { review_enabled: false } : { review_enabled: true, review_mode: value };
    case "cloudTranslationModel": return { google_cloud_translation_model: value };
    case "toggleAdaptiveGlossary": return { google_cloud_translation_adaptive_glossary: value };
    case "opencodeGoTranslationModel": return { opencode_go_translation_model: value };
    case "opencodeGoKoReviewModel": return { opencode_go_ko_review_model: value };
    case "opencodeGoReviewModel": return { opencode_go_review_model: value };
    default: return null;
  }
}

// 서버 설정이 말하는 음성 인식 상태를 드롭다운에 그대로 옮깁니다.
// 클라우드 전용 서버에서 구글 음성 인식이 허용되지 않으면 고를 수 있는 값이 없으므로
// 숨겨진 "로컬 MLX" 를 선택된 것처럼 보이지 않게 비워 둡니다.
function sttProviderView(config) {
  const googleAllowed = Boolean(config.allow_gcp_free_trial_speech && config.google_cloud_translation_available);
  const mlxHidden = Boolean(config.cloud_only);
  const mlxDisabled = mlxHidden || !config.ai_enabled;
  const speechOff = mlxHidden && !config.allow_gcp_free_trial_speech;
  let selected = config.stt_engine === "google_cloud_speech" ? "google_cloud_speech" : "mlx";
  if (speechOff) selected = "";
  return { selected, mlxHidden, mlxDisabled, googleDisabled: !googleAllowed, speechOff };
}

// 서버가 준 리셋 시각을 Date 로 바꿉니다. ISO 문자열과 에포크 숫자(초 또는 밀리초)를 받고,
// 읽을 수 없는 값은 null 로 돌려 "Invalid Date" 가 화면에 나오지 않게 합니다.
function parseResetDate(value) {
  if (value == null || value === "") return null;
  let input = value;
  if (typeof value === "string" && /^\d{9,13}$/.test(value.trim())) input = Number(value);
  if (typeof input === "number") input = input < 1e12 ? input * 1000 : input;
  const dt = new Date(input);
  return Number.isNaN(dt.getTime()) ? null : dt;
}

function formatResetClock(isoString) {
  const dt = parseResetDate(isoString);
  if (!dt) return "";
  const hh = String(dt.getHours()).padStart(2, "0");
  const mm = String(dt.getMinutes()).padStart(2, "0");
  return `${hh}:${mm}`;
}

function remainingPercentFromUsed(usedPercent) {
  return Math.max(0, Math.min(100, Math.round(100 - Number(usedPercent))));
}

function formatOpenCodeGoUsage(data) {
  if (!data || !data.available) {
    return data && data.error ? `OpenCode Go 잔여량: ${data.error}` : "OpenCode Go 잔여량 정보를 불러오지 못했습니다.";
  }
  const parts = [];
  if (typeof data.rolling?.percent === "number") {
    const remain = remainingPercentFromUsed(data.rolling.percent);
    const resetClock = formatResetClock(data.rolling?.resets_at);
    parts.push(resetClock ? `5h ${remain}% (${resetClock})` : `5h ${remain}%`);
  }
  if (typeof data.weekly?.percent === "number") {
    parts.push(`주 ${remainingPercentFromUsed(data.weekly.percent)}%`);
  }
  if (typeof data.monthly?.percent === "number") {
    parts.push(`월 ${remainingPercentFromUsed(data.monthly.percent)}%`);
  }
  return parts.length ? `OpenCode Go 잔여 · ${parts.join(" · ")}` : "OpenCode Go 연결됨";
}

function formatOpenCodeGoUsageTooltip(data) {
  if (!data || !data.available) return "";
  const lines = [];
  const labelMap = [
    ["5시간", data.rolling],
    ["주간", data.weekly],
    ["월간", data.monthly],
  ];
  for (const [label, win] of labelMap) {
    if (!win || typeof win.percent !== "number") continue;
    const remain = remainingPercentFromUsed(win.percent);
    const resetDate = parseResetDate(win.resets_at);
    const resetStr = resetDate ? resetDate.toLocaleString() : "";
    lines.push(
      resetStr
        ? `${label} 잔여: ${remain}% (사용 ${win.percent}% · 리셋: ${resetStr})`
        : `${label} 잔여: ${remain}% (사용 ${win.percent}%)`
    );
  }
  return lines.join("\n");
}

async function initEngineSettings() {
  const byId = id => document.getElementById(id);
  const fields = byId("engineSettings");
  const status = byId("engineSettingsStatus");
  const stt = byId("sttProvider");
  const gcpSpeechOptions = byId("gcpSpeechOptions");
  const gcpSpeechAutoFallback = byId("toggleGcpSpeechAutoFallback");
  const gcpSpeechMinCredit = byId("gcpSpeechMinCreditPercent");
  const gcpSpeechGuardHint = byId("gcpSpeechGuardHint");
  const translation = byId("translationProvider");
  const review = byId("reviewProvider");
  const modelFields = {
    opencodeGoTranslationModel: "opencode_go_translation_model",
    opencodeGoKoReviewModel: "opencode_go_ko_review_model",
    opencodeGoReviewModel: "opencode_go_review_model",
  };
  const choices = byId("goModelOptions").content.querySelector("select").options;
  for (const id of Object.keys(modelFields)) {
    byId(id).replaceChildren(...Array.from(choices, option => option.cloneNode(true)));
  }

  function render(config) {
    if (stt) {
      const view = sttProviderView(config);
      const currentStt = view.selected;
      for (const option of stt.options) {
        if (option.value === "mlx") {
          option.hidden = view.mlxHidden;
          option.disabled = view.mlxDisabled;
        } else if (option.value === "google_cloud_speech") {
          option.disabled = view.googleDisabled;
        }
      }
      if (currentStt) stt.value = currentStt;
      else stt.selectedIndex = -1;
      if (gcpSpeechOptions) {
        gcpSpeechOptions.hidden = currentStt !== "google_cloud_speech" || Boolean(config.cloud_only);
      }
      if (gcpSpeechAutoFallback) {
        gcpSpeechAutoFallback.checked = config.gcp_speech_auto_fallback_enabled !== false;
      }
      if (gcpSpeechMinCredit) {
        const pct = String(Math.round(Number(config.gcp_speech_min_credit_percent ?? 15)));
        if (!Array.from(gcpSpeechMinCredit.options).some(opt => opt.value === pct)) {
          gcpSpeechMinCredit.add(new Option(`잔여 ${pct}% 이하`, pct));
        }
        gcpSpeechMinCredit.value = pct;
        gcpSpeechMinCredit.disabled = config.gcp_speech_auto_fallback_enabled === false;
      }
      // 서버가 가드 동작을 "stop" 으로 알리면 로컬 전환 대신 호출 중단으로 안내합니다.
      // 필드가 없는 옛 서버는 지금까지의 "로컬 전환" 문구를 씁니다.
      const guardStops = config.gcp_speech_guard_action === "stop";
      const guardRow = gcpSpeechAutoFallback?.closest?.(".toggle-row");
      const guardLabel = guardRow?.querySelector?.(".toggle-label");
      const guardDesc = guardRow?.querySelector?.(".toggle-desc");
      const safetyLabel = document.querySelector('label[for="gcpSpeechMinCreditPercent"]');
      if (safetyLabel) safetyLabel.textContent = guardStops ? "크레딧 안전선" : "로컬 전환 안전선";
      if (guardLabel) {
        guardLabel.textContent = guardStops
          ? "크레딧이 부족하면 음성 인식 호출 멈춤"
          : "크레딧이 부족하면 이 컴퓨터로 자동 전환";
      }
      if (guardDesc) {
        guardDesc.textContent = guardStops
          ? "GCP 잔여 크레딧 부족·만료 임박(D-3)·오류 시 Cloud Speech 호출을 멈춥니다. 녹음은 보관됩니다."
          : "GCP 잔여 크레딧 부족·만료 임박(D-3)·오류 시 이 컴퓨터의 MLX 로 인식합니다";
      }
      if (gcpSpeechGuardHint) {
        if (config.gcp_speech_credit_guard_active && config.gcp_speech_credit_guard_reason) {
          gcpSpeechGuardHint.textContent = guardStops
            ? `Cloud Speech 호출을 멈췄습니다. 녹음은 보관됩니다. 사유: ${config.gcp_speech_credit_guard_reason}`
            : `자동 전환 가드 발동 중: ${config.gcp_speech_credit_guard_reason}`;
        } else if (config.gcp_speech_auto_fallback_enabled !== false) {
          gcpSpeechGuardHint.textContent = guardStops
            ? "크레딧 안전선 도달·만료 D-3·API 오류 시 Cloud Speech 호출을 멈춥니다. 녹음은 보관됩니다."
            : "크레딧 안전선 도달·만료 D-3·API 오류 시 자동으로 로컬 MLX로 전환됩니다.";
        } else {
          gcpSpeechGuardHint.textContent = "자동 전환이 꺼져 있습니다. 크레딧 소진 시 수동으로 변경해야 합니다.";
        }
      }
    }
    translation.value = config.translation_engine;
    review.value = config.review_enabled ? config.review_mode : "off";
    for (const select of [translation, review]) {
      for (const option of select.options) {
        option.hidden = option.value === "ollama" && config.cloud_only;
        const available = {
          google_cloud_nmt: config.google_cloud_translation_available,
          opencode_go: config.opencode_go_available,
          ollama: config.ai_enabled,
          off: true,
        };
        option.disabled = option.hidden || !available[option.value];
      }
    }
    byId("googleTranslationOptions").hidden = translation.value !== "google_cloud_nmt";
    byId("goTranslationOptions").hidden = translation.value !== "opencode_go";
    byId("goReviewOptions").hidden = review.value !== "opencode_go";
    byId("cloudTranslationModel").value = config.google_cloud_translation_model;
    byId("toggleAdaptiveGlossary").checked = config.google_cloud_translation_adaptive_glossary;
    for (const [id, key] of Object.entries(modelFields)) {
      const select = byId(id);
      const model = config[key] || config.opencode_go_review_model;
      if (model && !Array.from(select.options).some(option => option.value === model)) {
        select.add(new Option(model, model));
      }
      select.value = model;
    }
    const unavailable = [translation, review].filter(select => select.selectedOptions[0]?.disabled);
    status.textContent = unavailable.length
      ? "선택한 엔진의 연결 설정을 확인해 주세요."
      : (stt && sttProviderView(config).speechOff ? "서버에서 음성 인식이 꺼져 있습니다. 녹음은 보관됩니다." : "");
  }

  let config;
  const apiBase = (await getApiBase()).replace(/\/$/, "");
  const endpoint = apiBase + "/api/config";
  const usageBox = byId("opencodeGoUsage");
  const usageText = byId("opencodeGoUsageText");
  const refreshUsageBtn = byId("btnRefreshGoUsage");

  async function refreshOpenCodeUsage(force = false) {
    if (!usageBox || !usageText) return;
    if (!config?.opencode_go_available) {
      usageBox.hidden = true;
      return;
    }
    usageBox.hidden = false;
    if (refreshUsageBtn) refreshUsageBtn.disabled = true;
    try {
      const resp = await fetchWithTimeout(apiBase + "/api/opencode-go/usage" + (force ? "?force_refresh=true" : ""), { cache: "no-store" }, force ? 15000 : undefined);
      const usageData = await resp.json().catch(() => ({}));
      usageText.textContent = formatOpenCodeGoUsage(usageData);
      usageText.title = formatOpenCodeGoUsageTooltip(usageData);
    } catch {
      usageText.textContent = "OpenCode Go 할당량을 확인하지 못했습니다.";
    } finally {
      if (refreshUsageBtn) refreshUsageBtn.disabled = false;
    }
  }

  refreshUsageBtn?.addEventListener("click", () => {
    refreshOpenCodeUsage(true).catch(() => {});
  });

  async function readConfig() {
    const response = await fetchWithTimeout(endpoint, { cache: "no-store" });
    if (!response.ok) throw new Error("서버 설정을 읽지 못했습니다.");
    return response.json();
  }
  try {
    config = await readConfig();
    render(config);
    fields.disabled = false;
    refreshOpenCodeUsage(false).catch(() => {});
  } catch (error) {
    status.textContent = "번역·교정 설정을 읽지 못했습니다. 서버 연결을 확인해 주세요.";
    return;
  }
  fields.addEventListener("change", async event => {
    if (fields.disabled) return;
    const field = event.target;
    const payload = engineSettingUpdate(field.id, field.type === "checkbox" ? field.checked : field.value);
    if (!payload) return;
    fields.disabled = true;
    status.textContent = "설정 저장 중…";
    try {
      const response = await fetchWithTimeout(endpoint, {
        method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload),
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : "설정을 저장하지 못했습니다.");
      config = data;
      render(config);
      refreshEngineInfo(await getApiBase()).catch(() => {});
    } catch (error) {
      try { config = await readConfig(); } catch { /* 마지막으로 확인한 설정을 표시합니다. */ }
      render(config);
      status.textContent = error.message;
    } finally {
      fields.disabled = false;
    }
  });
}

