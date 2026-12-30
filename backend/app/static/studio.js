'use strict';

const API = '/api/studio';
const JOBS = API + '/jobs';
const MEDIA = ['mp4', 'm4v', 'mkv', 'mov', 'avi', 'webm', 'wav', 'mp3', 'flac', 'ogg', 'm4a', 'aac', 'opus'];
const EXAMPLES = {ko: '새로운 시작입니다.', ja: '新しい始まりです。', en: 'It’s a new beginning.'};
const ENGINES = {
  mlx: 'MLX Whisper', local: 'faster-whisper', google_cloud_speech: 'Google STT',
  ollama: 'Ollama', openai: 'OpenAI 호환', google_cloud_nmt: 'Google NMT', none: '미설정',
};
const STATUS = {queued: '접수됨', running: '처리 중', done: '완료', error: '중단됨'};

function supported(file, kind) {
  const ext = file.name.split('.').pop().toLowerCase();
  if (!file.name.includes('.') || !file.size) return false;
  return kind === 'srt' ? ext === 'srt' && file.size <= 10 * 1024 ** 2
    : MEDIA.includes(ext) && file.size <= 20 * 1024 ** 3;
}

function blocked(config, kind, from, to) {
  if (!config) return '서버 연결과 엔진 설정을 확인해 주세요.';
  if (kind === 'media' && !config.stt.ready) {
    const hint = '채팅 API만으로는 타임스탬프 자막 추출 불가 — 로컬 Whisper를 켜거나 기존 .srt 번역 모드를 사용하세요';
    const reason = config.stt.reason || '';
    return reason.includes(hint) ? reason : (hint + '. ' + reason).trim();
  }
  if (!config.translation.ready) return config.translation.reason || '번역 엔진을 설정해 주세요.';
  if (from === to) return '원본과 다른 번역 언어를 선택하세요.';
  return '';
}

function canReview(config, from, to) {
  return !!config?.review.ready && from === 'ko' && to === 'ja';
}

function options(config, kind, from, to, preset, flags) {
  return {
    kind, source_lang: from, target_lang: to, expected_mode: config.mode, preset,
    demucs: kind === 'media' && config.demucs_ready && flags.demucs,
    vad: kind === 'media' && config.vad_ready && flags.vad,
    review: canReview(config, from, to) && flags.review,
  };
}

function jobURL(id) {
  if (!/^[a-f0-9]{32}$/.test(id)) throw new Error('작업 번호가 올바르지 않습니다.');
  return JOBS + '/' + id;
}

// Never turn an arbitrary server string or a filename into a link.
function downloadURL(job, key) {
  if (!job || !['ko', 'ja', 'en', 'dual'].includes(key)) return null;
  const path = jobURL(job.id) + '/download/' + key;
  return job.downloads?.[key] === path ? path : null;
}

function firstCue(text) {
  const first = text.trim().replace(/\r/g, '').split(/\n\s*\n/)[0];
  const parts = first.split('\n');
  const line = parts.findIndex(s => /^\d+:\d\d:\d\d[,\.]\d{3}\s+-->/.test(s));
  if (line < 0 || !parts[line + 1]) return null;
  return {
    time: parts[line].split(/\s+/)[0],
    // The bilingual writer wraps the translation above a single source line.
    source: parts.at(-1).slice(0, 160),
    target: parts.slice(line + 1, -1).join('\n').slice(0, 160),
  };
}

function messageFor(data, status) {
  const detail = data?.detail || data?.error;
  return typeof detail === 'string' ? detail : '요청을 처리하지 못했습니다 (HTTP ' + status + ').';
}

async function request(url, init = {}) {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), 15000);
  try {
    const response = await fetch(url, {cache: 'no-store', redirect: 'error', signal: ctrl.signal, ...init});
    const data = await response.json().catch(() => null);
    if (!response.ok || !data) {
      throw Object.assign(new Error(messageFor(data, response.status)), {status: response.status});
    }
    return data;
  } catch (error) {
    if (error.status) throw error;
    throw new Error('서버에 연결할 수 없습니다. 연결 상태를 확인하세요.');
  } finally {
    clearTimeout(timer);
  }
}

// Large media need real upload progress; never re-submit a failed POST on a timer.
function upload(file, fields, update) {
  return new Promise((resolve, reject) => {
    const body = new FormData();
    for (const [name, value] of Object.entries(fields)) body.append(name, String(value));
    body.append('file', file, file.name);
    const xhr = new XMLHttpRequest();
    xhr.open('POST', JOBS);
    xhr.responseType = 'json';
    xhr.upload.onprogress = e => {
      if (e.lengthComputable && e.total > 0) update(Math.round(e.loaded / e.total * 100));
    };
    xhr.onerror = xhr.onabort = () => reject(new Error('전송이 중단되었습니다. 최근 작업에서 접수 여부를 먼저 확인하세요.'));
    xhr.onload = () => {
      if (xhr.status >= 200 && xhr.status < 300 && xhr.response?.id) resolve(xhr.response.id);
      else reject(new Error(messageFor(xhr.response, xhr.status)));
    };
    xhr.send(body);
  });
}

const wait = ms => new Promise(resolve => setTimeout(resolve, ms));

// One outstanding read at a time. A broken connection must not duplicate a paid job.
async function poll(id, update, get = request, sleep = wait) {
  const url = jobURL(id);
  let failures = 0;
  while (true) {
    let job;
    try {
      job = await get(url);
      failures = 0;
    } catch (error) {
      if (error.status === 404 || ++failures >= 3) throw error;
      await sleep(failures * 1000);
      continue;
    }
    if (job.id !== id || !Object.hasOwn(STATUS, job.status)) throw new Error('작업 상태를 확인할 수 없습니다.');
    update(job);
    if (job.status === 'done' || job.status === 'error') return job;
    await sleep(1200);
  }
}

function mount() {
  const $ = id => document.getElementById(id);
  const kind = () => $('srt').checked ? 'srt' : 'media';
  const show = (id, text) => {
    $(id).textContent = text;
    $(id).hidden = !text;
  };
  const listen = (id, event, handler) => $(id).addEventListener(event, handler);
  const element = (tag, text, className = '') => {
    const node = document.createElement(tag);
    node.textContent = text;
    node.className = className;
    return node;
  };
  const preview = document.querySelector('.preview');
  const recent = new Map();
  let config;
  let busy = false;
  let loading = false;
  let files = [];
  let previewVersion = 0;
  let retryAction;

  try {
    const theme = localStorage.getItem('jimaku.theme');
    if (theme === 'dark' || theme === 'light') $('theme').value = theme;
  } catch { /* Private browsing can disable local storage. */ }
  document.documentElement.dataset.theme = $('theme').value;
  listen('theme', 'change', () => {
    document.documentElement.dataset.theme = $('theme').value;
    try { localStorage.setItem('jimaku.theme', $('theme').value); } catch { /* Session only. */ }
  });

  try {
    if (localStorage.getItem('jimaku_onboarding_collapsed') === 'true') $('onboarding').open = false;
  } catch { /* Private browsing can disable local storage. */ }
  listen('onboarding', 'toggle', () => {
    try { localStorage.setItem('jimaku_onboarding_collapsed', String(!$('onboarding').open)); } catch { /* Session only. */ }
  });

  function updateOnboarding() {
    let message = '';
    let command = '';
    if (!config) {
      message = '서버에 연결할 수 없습니다. start_jimaku.sh 또는 start_jimaku.ps1로 실행한 뒤 새로 고침하세요.';
    } else if (config.mode === 'local') {
      if (!config.translation.ready) {
        const reason = config.translation.reason || 'Ollama 번역 모델을 준비하세요.';
        if (reason.startsWith('ollama pull ')) {
          message = 'Ollama 번역 모델을 한 번 내려받으면 바로 시작할 수 있습니다.';
          command = reason;
        } else {
          message = reason;
        }
      } else if (!config.stt.ready) {
        message = '번역 준비 완료! 기존 SRT 번역은 바로 가능하며, 영상 자막은 로컬 Whisper 설치가 필요합니다.';
      } else {
        message = '음성 인식과 번역 엔진이 모두 준비되었습니다.';
      }
    } else {
      if (!config.translation.ready) message = config.translation.reason || 'API 번역 설정을 확인하세요.';
      else message = 'API 모드 번역 준비 완료.' + (config.stt.ready ? ' 음성 인식도 준비되었습니다.' : ' (SRT 번역 전용)');
    }
    $('onboard-engine').textContent = message;
    $('onboard-cmd').textContent = command;
    $('onboard-cmd-row').hidden = !command;
    $('try-example').disabled = busy || loading;
  }

  function engineName(engine) {
    return ENGINES[engine.engine] || engine.engine;
  }

  function getPreset() {
    if (!config || config.translation.engine === 'google_cloud_nmt') return '';
    if ($('preset').value === 'custom') return $('glossary').value.trim();
    return config.presets.find(p => 'preset:' + p.name === $('preset').value)?.description || '';
  }

  function syncForm() {
    $('inputs').disabled = busy || loading;
    $('refresh').disabled = busy || loading;
    const srt = kind() === 'srt';
    const from = $('from').value;
    const to = $('to').value;
    $('audio-options').hidden = srt;
    for (const id of ['demucs', 'vad']) {
      $(id).disabled = srt || !config?.[id + '_ready'];
      $(id + '-state').textContent = $(id).disabled ? '사용 불가' : '';
    }
    $('review').disabled = !canReview(config, from, to);
    $('review-state').textContent = from !== 'ko' || to !== 'ja' ? '한국어 → 일본어 전용'
      : !config?.review.ready ? '교정 엔진 미설정' : engineName(config.review);
    const nmt = config?.translation.engine === 'google_cloud_nmt';
    $('preset').disabled = nmt;
    const custom = !nmt && $('preset').value === 'custom';
    $('custom').hidden = !custom;
    show('description', nmt ? 'Google NMT는 이 용어집을 지원하지 않습니다.' : custom ? '' : getPreset());
    const reason = blocked(config, kind(), from, to) ||
      (custom && !$('glossary').value.trim() ? '용어집을 입력하거나 기본값을 선택하세요.' : '');
    show('guidance', config ? reason : '');
    $('start').disabled = busy || loading || !files.length || !!reason;
    const prefix = files.length > 1 ? files.length + '개 파일 · ' : '';
    $('start').textContent = busy ? '작업 진행 중' : prefix + (srt ? 'SRT 번역 시작' : '자막 만들기 시작');
    if (!config) $('privacy').textContent = '';
    else if (config.mode === 'local') $('privacy').textContent = '로컬에서 처리합니다. 유료 API로 자동 전환하지 않습니다.';
    else {
      const data = !srt && config.stt.engine === 'google_cloud_speech' ? '음성과 자막을' : '자막 텍스트를';
      $('privacy').textContent = 'API 모드 · ' + data + ' 설정된 API로 전송하며 요금이 발생할 수 있습니다.';
    }
    $('retry').hidden = !retryAction || busy;
    if (retryAction) {
      const job = retryAction.job;
      $('retry').disabled = retryAction.retry && (!config || job.mode !== config.mode ||
        !!blocked(config, job.kind, job.source_lang, job.target_lang));
      $('retry').textContent = !retryAction.retry ? '진행 상태 다시 확인'
        : $('retry').disabled ? '기존 작업의 모드와 엔진을 확인하세요' : '이어서 다시 시도';
    }
    updateOnboarding();
  }

  async function refresh() {
    if (busy || loading) return;
    loading = true;
    syncForm();
    show('connection', '');
    try {
      const result = await request(API);
      config = result;
      $('mode').textContent = result.mode === 'local' ? '무료 로컬 AI' : 'API 모드';
      $('mode').className = result.mode === 'local' ? 'badge' : 'badge warn';
      for (const id of ['stt', 'translation']) {
        const engine = result[id];
        $(id).className = engine.ready ? 'ok' : 'warn';
        $(id).textContent = engineName(engine) + (engine.ready ? ' 준비됨' : ' 준비 필요');
        $(id).title = engine.reason || engine.model || '';
      }
      $('engine-models').textContent = [result.stt, result.translation, result.review]
        .filter(engine => engine.model).map(engine => engineName(engine) + ' · ' + engine.model).join(' / ');
      const before = $('preset').value;
      $('preset').replaceChildren(new Option('기본값', ''), ...result.presets.map(p => new Option(p.name, 'preset:' + p.name)), new Option('직접 입력', 'custom'));
      if ([...$('preset').options].some(opt => opt.value === before)) $('preset').value = before;
    } catch (error) {
      config = null;
      $('mode').textContent = '서버 연결 끊김';
      $('mode').className = 'badge error';
      for (const id of ['stt', 'translation']) {
        $(id).textContent = '확인 불가';
        $(id).className = '';
      }
      show('connection', error.message + ' 서버를 시작한 뒤 새로 고침을 누르세요.');
    }
    loading = false;
    syncForm();
  }

  function selectFiles(list, clear = false) {
    if (busy) return;
    const valid = list.filter(file => supported(file, kind()));
    const ignored = list.length - valid.length;
    show('file-error', ignored ? ignored + '개 제외 · 종류, 크기 또는 빈 파일을 확인하세요.' : '');
    files = valid;
    $('selection').hidden = !files.length;
    $('source').hidden = !!files.length;
    $('queue').hidden = files.length < 2;
    $('queue-files').replaceChildren();
    if (files.length) {
      $('names').textContent = files.length > 1 ? files.length + '개 파일 · 순서대로 처리' : files[0].name;
      const bytes = files.reduce((sum, file) => sum + file.size, 0);
      $('size').textContent = bytes < 1048576 ? Math.ceil(bytes / 1024) + ' KB' : (bytes / 1048576).toFixed(1) + ' MB';
      if (files.length > 1) {
        for (const file of files) $('queue-files').append(element('li', file.webkitRelativePath || file.name));
      }
    }
    if (clear) resetMonitor();
    syncForm();
  }

  function resetMonitor() {
    retryAction = null;
    show('failure', '');
    display({filename: files[0]?.name || '파일을 선택해 주세요', kind: kind(), message: '원본과 번역, 이중언어 자막을 함께 만듭니다.'});
    renderOutput();
  }

  function chooseKind() {
    const srt = kind() === 'srt';
    $('file-instruction').textContent = srt ? '기존 SRT를 끌어놓으세요' : '영상이나 음성을 끌어놓으세요';
    $('file-types').textContent = srt ? 'SRT · 시간 정보 유지 / 파일당 10 MB' : 'MP4 · MKV · MOV · MP3 · WAV 등 / 파일당 20 GB';
    $('files').accept = srt ? '.srt' : MEDIA.map(ext => '.' + ext).join(',');
    selectFiles([], true);
  }
  listen('srt', 'change', chooseKind);
  listen('media', 'change', chooseKind);
  for (const [trigger, input] of [['choose', 'files'], ['folder', 'directory']]) {
    listen(trigger, 'click', () => $(input).click());
    listen(input, 'change', () => {
      const list = Array.from($(input).files);
      $(input).value = '';
      if (input === 'directory') list.sort((a, b) =>
        a.webkitRelativePath.localeCompare(b.webkitRelativePath, 'ko', {numeric: true}));
      if (list.length) selectFiles(list, true);
    });
  }
  $('folder').hidden = !('webkitdirectory' in $('directory'));
  listen('clear', 'click', () => { selectFiles([], true); $('choose').focus(); });
  document.addEventListener('dragover', event => event.preventDefault());
  document.addEventListener('drop', event => event.preventDefault());
  listen('dropzone', 'dragover', () => { if (!busy) $('dropzone').classList.add('drag'); });
  listen('dropzone', 'dragleave', () => $('dropzone').classList.remove('drag'));
  listen('dropzone', 'drop', event => {
    $('dropzone').classList.remove('drag');
    if (event.dataTransfer.files.length) selectFiles([...event.dataTransfer.files], true);
  });
  for (const id of ['from', 'to']) listen(id, 'change', () => { resetMonitor(); syncForm(); });
  listen('swap', 'click', () => {
    const from = $('from').value;
    $('from').value = $('to').value;
    $('to').value = from;
    resetMonitor();
    syncForm();
  });
  listen('preset', 'change', syncForm);
  listen('glossary', 'input', syncForm);
  listen('refresh', 'click', () => { refresh(); loadHistory(); });
  listen('copy-setup-cmd', 'click', async () => {
    const cmd = $('onboard-cmd').textContent.trim();
    if (!cmd) return;
    try {
      await navigator.clipboard.writeText(cmd);
      $('copy-setup-cmd').textContent = '복사됨';
      setTimeout(() => { $('copy-setup-cmd').textContent = '명령어 복사'; }, 1500);
    } catch {
      $('onboard-engine').textContent = '자동 복사를 사용할 수 없습니다. 위 명령어를 직접 복사해 주세요.';
    }
  });
  listen('try-example', 'click', async () => {
    if (busy || loading) return;
    try {
      const response = await fetch(API + '/example-srt', {cache: 'no-store', redirect: 'error'});
      if (!response.ok) throw new Error('샘플 자막을 불러오지 못했습니다.');
      const text = await response.text();
      $('srt').checked = true;
      chooseKind();
      $('from').value = 'ko';
      $('to').value = 'ja';
      const sample = new File([text], 'hello.ko.srt', {type: 'text/plain'});
      selectFiles([sample], true);
      $('start').scrollIntoView({behavior: matchMedia('(prefers-reduced-motion: reduce)').matches ? 'instant' : 'smooth', block: 'nearest'});
      if (!$('start').disabled) $('start').focus({preventScroll: true});
    } catch (error) {
      show('file-error', error.message || '샘플 자막을 불러오지 못했습니다.');
    }
  });
  async function previewFirstCue(url, version) {
    // Read only a small prefix, even if the server ignores Range.
    try {
      const response = await fetch(url, {redirect: 'error', headers: {Range: 'bytes=0-8191'}});
      if (!response.ok || !response.body) return;
      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      let text = '';
      try {
        while (text.length < 8192 && !/\r?\n\s*\r?\n/.test(text)) {
          const {done, value} = await reader.read();
          if (done) break;
          text += decoder.decode(value.slice(0, 8192), {stream: true});
        }
      } finally {
        await reader.cancel();
      }
      const cue = firstCue(text);
      if (!cue || version !== previewVersion) return;
      $('timecode').textContent = cue.time;
      $('original').textContent = cue.source;
      $('translated').textContent = cue.target;
      show('sample', '첫 자막 미리보기');
      preview.hidden = false;
    } catch { /* An unavailable preview never blocks a valid download. */ }
  }

  function renderOutput(job) {
    const version = ++previewVersion;
    const from = job?.source_lang || $('from').value;
    const to = job?.target_lang || $('to').value;
    const pair = (from + ' + ' + to).toUpperCase();
    $('caption-langs').textContent = pair;
    $('original').lang = from;
    $('translated').lang = to;
    $('downloads').replaceChildren();
    let ready = 0;
    for (const key of [from, to, 'dual']) {
      const url = downloadURL(job, key);
      const text = key === 'dual' ? pair : key.toUpperCase();
      const node = element(url ? 'a' : 'span', text);
      if (url) {
        ready++;
        node.href = url;
        node.download = '';
        node.setAttribute('aria-label', text + ' SRT 다운로드');
      }
      $('downloads').append(node);
    }
    preview.hidden = ready > 0;
    show('sample', ready ? '' : '이중언어 예시');
    if (!ready) {
      $('timecode').textContent = '00:00:01,000';
      $('original').textContent = EXAMPLES[from];
      $('translated').textContent = EXAMPLES[to];
    } else if (downloadURL(job, 'dual')) {
      previewFirstCue(job.downloads.dual, version);
    }
    $('output-note').textContent = ready ? 'SRT 다운로드 · ' + job.filename :
      (job?.status === 'done' ? '자막 파일을 찾을 수 없습니다.' : '완료되면 원하는 SRT를 내려받을 수 있습니다.');
  }

  function display(job, prefix = '') {
    const percent = Math.max(0, Math.min(100, Math.round(Number(job.progress) || 0)));
    const state = job.status;
    $('status').textContent = STATUS[state] || '대기 중';
    $('status').className = 'badge' + (state === 'done' ? ' ok' : state === 'error' ? ' error' : '');
    $('current').textContent = prefix + job.filename;
    $('message').textContent = job.status === 'error' ? '작업이 중단되었습니다.' : job.message || '';
    $('percent').textContent = state === 'error' ? '—' : percent + '%';
    $('track').setAttribute('aria-valuenow', String(percent));
    $('bar').style.width = percent + '%';
    const stages = $('steps').children;
    stages[1].textContent = job.kind === 'srt' ? 'SRT 읽기' : '음성 인식';
    for (let i = 0; i < stages.length; i++) {
      if (i + 1 === job.stage && state !== 'done') stages[i].setAttribute('aria-current', 'step');
      else stages[i].removeAttribute('aria-current');
    }
    const logs = job.logs || [];
    $('log-count').textContent = logs.length ? '(' + logs.length + ')' : '';
    $('lines').textContent = logs.join('\n') || '표시할 로그가 없습니다.';
  }

  function renderHistory() {
    $('history').hidden = !recent.size;
    $('recent').replaceChildren();
    for (const job of [...recent.values()].reverse()) {
      const button = element('button', job.filename, 'row spread');
      button.append(element('span', STATUS[job.status], 'badge'));
      button.disabled = busy;
      button.addEventListener('click', () => run({job}));
      $('recent').append(button);
    }
  }

  async function loadHistory() {
    try {
      const {jobs} = await request(JOBS);
      for (const job of jobs.reverse()) {
        if (!busy || !recent.has(job.id)) recent.set(job.id, job);
      }
      renderHistory();
    } catch {
      $('history').hidden = false;
      $('recent').textContent = '목록을 읽을 수 없습니다. 상단에서 다시 확인하세요.';
    }
  }

  // Entries after the active one stay in browser memory until that job finishes.
  // A failed upload, a disconnected poll, and a failed pipeline need different recovery actions.
  async function run({job = null, retry = false, queue = [], fields = null, total = queue.length}) {
    if (busy) return;
    busy = true;
    let unsubmitted = [];
    retryAction = null;
    show('failure', '');
    syncForm();
    renderHistory();
    $('monitor').focus({preventScroll: true});
    if (matchMedia('(max-width: 900px)').matches) {
      $('monitor').scrollIntoView({behavior: matchMedia('(prefers-reduced-motion: reduce)').matches ? 'instant' : 'smooth'});
    }
    try {
      do {
        const prefix = total > 1 ? (total - queue.length + (job ? 0 : 1)) + ' / ' + total + ' · ' : '';
        if (!job) renderOutput();
        if (!job) {
          const file = queue.shift();
          unsubmitted = [file, ...queue];
          const start = {filename: file.name, kind: fields.kind, mode: fields.expected_mode,
            source_lang: fields.source_lang, target_lang: fields.target_lang, stage: 1, status: 'queued'};
          display({...start, message: '파일 전송 중'}, prefix);
          const id = await upload(file, fields, pct => {
            $('message').textContent = pct === 100 ? '서버 접수 확인 중' : '파일 전송 중 · ' + pct + '%';
          });
          job = {...start, id};
          unsubmitted = [];
        } else if (retry) {
          await request(jobURL(job.id) + '/retry', {
            method: 'POST', body: new URLSearchParams({expected_mode: job.mode}),
          });
          retry = false;
        }
        const result = await poll(job.id, current => {
          job = current;
          display(current, prefix);
        });
        recent.delete(job.id);
        recent.set(job.id, result);
        renderOutput(result);
        if (result.status === 'error') {
          retryAction = {job, retry: true, queue, fields, total};
          show('failure', (result.error || result.message || '작업을 완료하지 못했습니다.') +
            (queue.length ? ' 대기 중인 ' + queue.length + '개 파일은 재시도 성공 후 이어집니다.' : ''));
          return;
        }
        job = null;
      } while (queue.length);
    } catch (error) {
      $('status').textContent = job ? '상태 확인 필요' : '전송 실패';
      $('status').className = 'badge error';
      $('message').textContent = '자동으로 다시 접수하지 않습니다.';
      show('failure', error.message);
      if (job && error.status !== 404) retryAction = {job, queue, fields, total};
      if (!job || error.status === 404) loadHistory();
    } finally {
      busy = false;
      if (fields) selectFiles(unsubmitted);
      syncForm();
      renderHistory();
    }
  }

  listen('retry', 'click', () => { if (retryAction && !$('retry').disabled) run(retryAction); });
  listen('studio', 'submit', event => {
    event.preventDefault();
    if (busy || $('start').disabled || !files.length) return;
    const fields = options(config, kind(), $('from').value, $('to').value, getPreset(), {
      demucs: $('demucs').checked, vad: $('vad').checked, review: $('review').checked,
    });
    run({queue: [...files], fields});
  });
  chooseKind();
  refresh();
  loadHistory();
}

if (typeof module !== 'undefined' && module.exports) {
  module.exports = {supported, blocked, options, downloadURL, firstCue, upload, poll};
} else {
  mount();
}
