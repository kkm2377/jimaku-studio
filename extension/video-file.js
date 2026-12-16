/* 자막 보관함의 영상 파일 작업 */
(() => {
  const panel = document.getElementById("fileTool");
  const form = document.getElementById("videoFileForm");
  const fileInput = document.getElementById("videoFile");
  const pathInput = document.getElementById("videoPath");
  const status = document.getElementById("fileJobStatus");
  const results = document.getElementById("fileJobResults");
  const submit = document.getElementById("startFileJob");
  const another = document.getElementById("anotherFileJob");
  const jobKey = "jimakuVideoFileJob";
  // 서버 오류가 이 횟수만큼 이어지면 저장된 작업을 버리고 폴링을 멈춥니다.
  const MAX_STATUS_FAILURES = 5;
  let timer;
  let revision = 0;
  let unsavedJob = null;

  function storageNotice() {
    return unsavedJob ? "작업 번호를 이 브라우저에 저장하지 못했습니다. 현재 창에서 확인하세요." : "";
  }

  // 조회(GET)에만 제한 시간을 붙입니다. 작업 등록과 업로드는 오래 걸릴 수 있습니다.
  async function request(base, path, options = {}) {
    const timed = options.method ? options : { ...options, signal: AbortSignal.timeout(FETCH_TIMEOUT_MS) };
    const response = await fetch(base + path, timed);
    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
      const error = new Error(typeof data.detail === "string" ? data.detail : `영상 작업 요청에 실패했습니다 (${response.status}).`);
      error.httpStatus = response.status;
      throw error;
    }
    return data;
  }

  async function showJob(base, session, version, failures = 0) {
    if (!panel.open || version !== revision) return;
    const route = "/api/video/status/" + encodeURIComponent(session);
    try {
      const job = await request(base, route, {cache: "no-store"});
      if (version !== revision) return;
      if (!job?.status || (job.session_id && job.session_id !== session)) {
        throw new Error("작업 상태 응답을 확인할 수 없습니다.");
      }
      failures = 0;
      form.hidden = true;
      another.hidden = false;
      status.textContent = [job.title, job.detail || STATUS_TEXT_MAP[job.status] || job.status,
        job.placed_directory && "저장 위치 " + job.placed_directory, job.placement_error,
        storageNotice()].filter(Boolean).join(" · ");
      results.replaceChildren();
      // 실패한 번역이라도 이미 완성된 원본 자막은 다시 처리하지 않고 받을 수 있다.
      if (["done", "done_ko_only", "error"].includes(job.status)) {
        const subtitles = job.subtitles || {};
        const tracks = [subtitles.src, ...(subtitles.translations || []), subtitles.dual && {...subtitles.dual, lang: "dual"}];
        for (const track of tracks.filter(track => track?.exists)) {
          const link = document.createElement("a");
          link.href = base + "/api/subtitles/download/" + encodeURIComponent(session) + "?language=" + encodeURIComponent(track.lang);
          link.textContent = (SELECTIVE_LANGUAGE_LABELS[track.lang] || "이중 자막") + " SRT";
          link.download = "";
          results.append(link);
        }
        return;
      }
      if (["canceled", "incomplete"].includes(job.status)) return;
    } catch (error) {
      if (version !== revision) return;
      // 서버가 다시 시작되면 작업이 사라져 404 가 옵니다. 더 조회해도 풀리지 않습니다.
      if (error.httpStatus) failures += 1;
      if (error.httpStatus === 404 || failures >= MAX_STATUS_FAILURES) {
        if (!unsavedJob) await chrome.storage.local.remove(jobKey).catch(() => {});
        if (version !== revision) return;
        unsavedJob = null;
        form.hidden = false;
        another.hidden = true;
        results.replaceChildren();
        status.textContent = error.httpStatus === 404
          ? "이전 영상 작업을 서버에서 찾을 수 없습니다. 새 작업을 시작해 주세요."
          : "작업 상태 확인 실패 · 중복 접수 전에 보관함을 확인해 주세요. " + error.message;
        return;
      }
      status.textContent = "작업 상태 확인 실패 · 잠시 후 다시 확인합니다. " + error.message;
    }
    if (panel.open && version === revision) timer = setTimeout(() => showJob(base, session, version, failures), 3000);
  }

  panel.addEventListener("toggle", async () => {
    clearTimeout(timer);
    const version = ++revision;
    if (!panel.open || submit.disabled) return;
    try {
      const saved = unsavedJob || (await chrome.storage.local.get(jobKey))[jobKey];
      const base = (await getApiBase()).replace(/\/$/, "");
      if (version !== revision) return;
      if (saved?.base === base && saved.session) {
        await showJob(base, saved.session, version);
      } else if (form.hidden) {
        form.hidden = false;
        another.hidden = true;
        results.replaceChildren();
        status.textContent = "";
      }
    } catch (error) {
      if (version === revision) status.textContent = error.message;
    }
  });

  another.addEventListener("click", () => {
    clearTimeout(timer);
    revision++;
    unsavedJob = null;
    // 저장된 작업을 지워 두지 않으면 패널을 다시 열 때 끝난 작업이 되살아납니다.
    chrome.storage.local.remove(jobKey).catch(() => {});
    form.reset();
    form.hidden = false;
    another.hidden = true;
    results.replaceChildren();
    status.textContent = "";
    fileInput.focus();
  });

  fileInput.addEventListener("change", () => { if (fileInput.files.length) pathInput.value = ""; });
  pathInput.addEventListener("input", () => { if (pathInput.value.trim()) fileInput.value = ""; });

  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (submit.disabled || form.hidden) return;
    const file = fileInput.files[0];
    let path = pathInput.value.trim();
    if (!file && !path) {
      status.textContent = "영상 파일을 선택하거나 서버의 파일 경로를 입력해 주세요.";
      fileInput.focus();
      return;
    }
    clearTimeout(timer);
    revision++;
    submit.disabled = true;
    form.inert = true;
    results.replaceChildren();
    status.textContent = "영상 위치 확인 중…";
    let accepted;
    try {
      const base = (await getApiBase()).replace(/\/$/, "");
      const config = await request(base, "/api/config");
      if (config.ai_enabled === false && config.cloud_only === false) {
        throw new Error("AI 비활성 모드에서는 새 영상 자막을 만들 수 없습니다.");
      }
      if (config.cloud_only && !config.allow_gcp_free_trial_speech) {
        throw new Error("서버에서 클라우드 음성 인식 사용이 꺼져 있습니다. 설정 후 다시 시도해 주세요.");
      }
      if (!path && file) {
        const query = new URLSearchParams({filename: file.name, size: String(file.size)});
        const location = await request(base, "/api/video/locate?" + query);
        if (location.found) path = location.path;
      }
      const targets = [document.getElementById("fileTarget").value, document.getElementById("fileExtraTarget").value];
      const options = {
        src_lang: document.getElementById("fileSource").value,
        tgt_langs: [...new Set(targets.filter(Boolean))].join(","),
        dual_subtitle: document.getElementById("fileDual").checked,
        title: document.getElementById("fileTitle").value.trim(),
        context_hint: document.getElementById("fileHint").value.trim(),
        labels: document.getElementById("fileLabels").value.trim(),
      };
      if (options.tgt_langs === options.src_lang) options.dual_subtitle = false;
      let job;
      if (path) {
        status.textContent = "서버의 원본 영상으로 작업을 시작하는 중…";
        job = await request(base, "/api/video/from-path", {
          method: "POST", headers: {"Content-Type": "application/json"},
          body: JSON.stringify({...options, file_path: path}),
        });
      } else {
        const body = new FormData();
        body.append("file", file);
        body.append("original_size", String(file.size));
        for (const [name, value] of Object.entries(options)) body.append(name, String(value));
        status.textContent = "영상 전송 중 · 접수가 끝날 때까지 팝업을 열어 두세요.";
        job = await request(base, "/api/video/upload", {method: "POST", body});
      }
      if (typeof job?.session_id !== "string" || !job.session_id.trim()) {
        throw new Error("작업 번호를 받지 못했습니다. 중복 접수 전에 보관함을 확인해 주세요.");
      }
      // 접수 이후의 저장 실패는 작업 실패가 아니다. 현재 팝업에서는 계속 조회한다.
      accepted = {base, session: job.session_id};
      try {
        await chrome.storage.local.set({[jobKey]: accepted});
        unsavedJob = null;
      } catch (_) {
        unsavedJob = accepted;
      }
      status.textContent = storageNotice() || "작업 접수 완료 · 팝업을 닫아도 계속됩니다.";
      form.hidden = true;
      another.hidden = false;
    } catch (error) {
      status.textContent = error.message;
    } finally {
      submit.disabled = false;
      form.inert = false;
    }
    // 첫 조회 도중 접고 다시 열어도 저장된 작업을 복원할 수 있게 한다.
    if (accepted) await showJob(accepted.base, accepted.session, ++revision);
  });
})();
