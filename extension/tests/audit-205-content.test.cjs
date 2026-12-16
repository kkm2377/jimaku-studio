// 콘텐츠 스크립트 감사(2.0.5) 회귀 테스트.
// content.js 전체를 가짜 DOM·가짜 chrome 이 있는 vm 에서 실제로 실행합니다.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const ROOT = path.join(__dirname, '..');
const videoStateSource = fs.readFileSync(path.join(ROOT, 'video-state.js'), 'utf8');
const contentSource = fs.readFileSync(path.join(ROOT, 'content.js'), 'utf8');
const GUARD_END = '} // end of __jimakuLoaded guard';
assert.ok(contentSource.includes(GUARD_END));

class FakeEl {
  constructor(tag, doc) {
    this.tagName = String(tag).toUpperCase();
    this.doc = doc;
    this.children = [];
    this.parentElement = null;
    this.style = {};
    this.attrs = {};
    this.id = '';
    this.className = '';
    this.innerHTML = '';
    this.textContent = '';
    this.listeners = {};
  }
  get isConnected() {
    let node = this;
    while (node.parentElement) node = node.parentElement;
    return node === this.doc.documentElement;
  }
  appendChild(child) {
    if (child.parentElement) child.remove();
    child.parentElement = this;
    this.children.push(child);
    return child;
  }
  remove() {
    if (!this.parentElement) return;
    this.parentElement.children = this.parentElement.children.filter((c) => c !== this);
    this.parentElement = null;
  }
  setAttribute(name, value) { this.attrs[name] = value; }
  getAttribute(name) { return this.attrs[name] ?? null; }
  attachShadow() { return new FakeEl('shadow', this.doc); }
  addEventListener(type, fn) { (this.listeners[type] ||= new Set()).add(fn); }
  removeEventListener(type, fn) { this.listeners[type]?.delete(fn); }
  getBoundingClientRect() { return { width: 640, height: 360, top: 0, left: 0 }; }
}

function makeVideo(doc, { currentTime = 0, duration = 3600, paused = false } = {}) {
  const video = new FakeEl('video', doc);
  Object.assign(video, { currentTime, duration, paused, ended: false, playbackRate: 1, textTracks: [] });
  return video;
}

// 테스트마다 독립된 콘텐츠 스크립트 환경을 만듭니다.
function loadContent({ url = 'https://example.test/watch', runtimeId = 'ext-1', storage = {}, fastTimeouts = false } = {}) {
  const timers = [];
  let nextTimerId = 1;
  const addTimer = (fn, ms, repeat) => {
    const timer = { id: nextTimerId++, fn, ms, repeat, cleared: false };
    timers.push(timer);
    return timer.id;
  };
  const clearTimer = (id) => { const t = timers.find((x) => x.id === id); if (t) t.cleared = true; };

  const doc = { listeners: {}, videos: [] };
  doc.documentElement = new FakeEl('html', doc);
  doc.body = new FakeEl('body', doc);
  doc.documentElement.appendChild(doc.body);
  doc.createElement = (tag) => new FakeEl(tag, doc);
  doc.addEventListener = (type, fn) => { (doc.listeners[type] ||= new Set()).add(fn); };
  doc.removeEventListener = (type, fn) => { doc.listeners[type]?.delete(fn); };
  doc.readyState = 'loading';
  doc.visibilityState = 'visible';
  doc.fullscreenElement = null;
  const walk = (node, pred, out = []) => {
    if (pred(node)) out.push(node);
    node.children.forEach((c) => walk(c, pred, out));
    return out;
  };
  doc.querySelectorAll = (selector) => {
    if (selector === 'video') return [...doc.videos];
    if (selector.startsWith('#')) return walk(doc.documentElement, (n) => n.id === selector.slice(1));
    return [];
  };
  doc.querySelector = (selector) => doc.querySelectorAll(selector)[0] || null;

  const storageData = { ...storage };
  const sets = [];
  const chrome = {
    runtime: {
      id: runtimeId,
      getManifest: () => ({ version: '9.9.9' }),
      onMessage: { listeners: new Set(), addListener(fn) { this.listeners.add(fn); }, removeListener(fn) { this.listeners.delete(fn); } },
      sendMessage: () => Promise.resolve(),
      lastError: undefined,
    },
    storage: {
      local: {
        get(keys, cb) {
          const key = typeof keys === 'string' ? keys : null;
          const out = key ? { [key]: storageData[key] } : { ...(keys || {}), ...storageData };
          if (typeof cb === 'function') cb(out);
          return Promise.resolve(out);
        },
        set(values) { sets.push(values); Object.assign(storageData, values); return Promise.resolve(); },
      },
      onChanged: { addListener() {}, removeListener() {} },
    },
  };

  const location = new URL(url);
  const windowListeners = {};
  const sandbox = {
    console: { log() {}, info() {}, warn() {}, error() {} },
    URL, URLSearchParams, Uint8Array, TextDecoder, atob, Promise, Math, Date, Number, String, Array, Map, Set, WeakSet,
    chrome,
    document: doc,
    location,
    history: { pushState() {}, replaceState() {} },
    HTMLVideoElement: FakeEl,
    performance,
    requestAnimationFrame: (fn) => { fn(); return 0; },
    getComputedStyle: () => ({ display: 'block', visibility: 'visible', opacity: '1' }),
    setTimeout: (fn, ms) => {
      if (!fastTimeouts || ms > 100) return addTimer(fn, ms, false);
      const id = addTimer(fn, ms, false);
      setImmediate(() => {
        const timer = timers.find((x) => x.id === id);
        if (timer && !timer.cleared) { timer.cleared = true; fn(); }
      });
      return id;
    },
    setInterval: (fn, ms) => addTimer(fn, ms, true),
    clearTimeout: clearTimer,
    clearInterval: clearTimer,
    addEventListener: (type, fn) => { (windowListeners[type] ||= new Set()).add(fn); },
    removeEventListener: (type, fn) => { windowListeners[type]?.delete(fn); },
    postMessage() {},
  };
  sandbox.window = sandbox;
  sandbox.globalThis = sandbox;
  sandbox.window.top = sandbox;
  sandbox.window.getComputedStyle = sandbox.getComputedStyle;
  vm.createContext(sandbox);
  vm.runInContext(videoStateSource, sandbox);
  const probe = `
    globalThis.__probe = {
      get subtitles() { return subtitles; },
      get dualSubtitles() { return dualSubtitles; },
      get currTextEl() { return currTextEl; },
      get prevTextEl() { return prevTextEl; },
      get overlayEl() { return overlayEl; },
      get currentSubIndex() { return currentSubIndex; },
      get subtitleOffset() { return subtitleOffset; },
      get activeSubtitleKey() { return activeSubtitleKey; },
      loadSubtitle, onTimeUpdate, syncTrackedVideo, parseSRT, setSubtitleOffset, showToast, showOffsetOSD,
      handleMessage: _handleJimakuRuntimeMessage,
    };
  `;
  vm.runInContext(contentSource.replace(GUARD_END, `${probe}\n${GUARD_END}`), sandbox, { filename: 'content.js' });
  return {
    sandbox, chrome, doc, timers, sets, storageData, windowListeners,
    probe: sandbox.__probe,
    addVideo(options) { const v = makeVideo(doc, options); doc.body.appendChild(v); doc.videos.push(v); return v; },
    liveTimers: () => timers.filter((t) => t.repeat && !t.cleared),
    fireIntervals(ms) { for (const t of timers.filter((x) => x.repeat && !x.cleared && x.ms === ms)) t.fn(); },
  };
}

const SRT3 = '1\n00:00:10,000 --> 00:00:12,000\nA\n\n2\n00:00:13,000 --> 00:00:15,000\nB\n\n3\n00:00:20,000 --> 00:00:22,000\nC\n';


// vm 안에서 만든 배열은 realm 이 달라 deepEqual 이 거절하므로 평범한 값으로 바꿉니다.
const plain = (value) => JSON.parse(JSON.stringify(value));
const text = (el) => String(el.innerHTML).replace(/<[^>]*>/g, '');

test('하네스 확인: content.js 를 실행하고 자막을 불러온다', async () => {
  const env = loadContent();
  env.addVideo({ currentTime: 11 });
  await env.probe.loadSubtitle(SRT3, null, null, null, 'k1');
  assert.equal(env.probe.subtitles.length, 3);
  assert.equal(env.probe.currentSubIndex, 0);
  assert.match(env.probe.currTextEl.innerHTML, /A/);
});

// ─── 1. 첫 자막 미리보기 ───

test('영상이 없을 때 띄운 미리보기는 영상이 연결되면 지워진다', async () => {
  const env = loadContent();
  await env.probe.loadSubtitle(SRT3, null, null, null, 'k1');
  assert.match(env.probe.currTextEl.innerHTML, /A/, '영상이 없으면 미리보기가 보여야 한다');
  env.addVideo({ currentTime: 0 });
  env.fireIntervals(1000); // late_discovery
  assert.equal(env.probe.currTextEl.innerHTML, '');
  assert.equal(env.probe.currTextEl.style.opacity, '0');
});

// ─── 2. 윗줄 ───

async function playingEnv() {
  const env = loadContent();
  const video = env.addVideo({ currentTime: 11 });
  await env.probe.loadSubtitle(SRT3, null, null, null, 'k1');
  return { env, video };
}

test('윗줄: 바로 다음 대사로 이어지면 직전 대사가 윗줄에 올라간다', async () => {
  const { env, video } = await playingEnv();
  video.currentTime = 14;
  env.probe.onTimeUpdate();
  assert.equal(text(env.probe.currTextEl), 'B');
  assert.equal(text(env.probe.prevTextEl), 'A');
});

test('윗줄: 되감기 뒤에는 현재 위치와 무관한 대사를 올리지 않는다', async () => {
  const { env, video } = await playingEnv();
  video.currentTime = 21;
  env.probe.onTimeUpdate(); // C (인덱스 2) 로 점프
  assert.equal(text(env.probe.currTextEl), 'C');
  video.currentTime = 11;
  env.probe.onTimeUpdate(); // A 로 되감기
  assert.equal(text(env.probe.currTextEl), 'A');
  assert.equal(env.probe.prevTextEl.innerHTML, '');
});

test('윗줄: 앞으로 크게 건너뛰어도 옛 대사를 올리지 않는다', async () => {
  const { env, video } = await playingEnv();
  video.currentTime = 21;
  env.probe.onTimeUpdate();
  assert.equal(text(env.probe.currTextEl), 'C');
  assert.equal(env.probe.prevTextEl.innerHTML, '', 'A 에서 C 로 건너뛰면 윗줄은 비어야 한다');
});

test('윗줄: 오프셋을 바꾸면 이전 위치의 윗줄 잔상이 사라진다', async () => {
  const { env, video } = await playingEnv();
  video.currentTime = 14;
  env.probe.onTimeUpdate();
  assert.equal(text(env.probe.prevTextEl), 'A');
  env.probe.setSubtitleOffset(6); // 14 + 6 = 20 -> C
  assert.equal(text(env.probe.currTextEl), 'C');
  assert.equal(env.probe.prevTextEl.innerHTML, '');
});

test('윗줄: seeked 이벤트가 오면 윗줄을 비운다', async () => {
  const { env, video } = await playingEnv();
  video.currentTime = 14;
  env.probe.onTimeUpdate();
  assert.equal(text(env.probe.prevTextEl), 'A');
  video.currentTime = 13.5;
  for (const fn of video.listeners.seeked) fn();
  assert.equal(env.probe.prevTextEl.innerHTML, '');
});

// ─── 3. parseSRT ───

test('parseSRT: 공백이 든 구분 줄도 대사를 나눈다', () => {
  const env = loadContent();
  const parsed = env.probe.parseSRT('1\n00:00:01,000 --> 00:00:02,000\nA\n \n2\n00:00:03,000 --> 00:00:04,000\nB');
  assert.deepEqual(plain(parsed.map((c) => c.text)), ['A', 'B']);
});

test('parseSRT: 번호 없는 블록과 한 자리 시를 받아들인다', () => {
  const env = loadContent();
  const parsed = env.probe.parseSRT('00:00:01,000 --> 00:00:02,000\nA\n\n0:00:03,000 --> 0:00:04,500\nB');
  assert.deepEqual(plain(parsed.map((c) => [c.start, c.end, c.text])), [[1, 2, 'A'], [3, 4.5, 'B']]);
});

test('parseSRT: 시작 시각 순으로 정렬한다', () => {
  const env = loadContent();
  const parsed = env.probe.parseSRT('1\n00:00:05,000 --> 00:00:06,000\nlate\n\n2\n00:00:01,000 --> 00:00:02,000\nearly');
  assert.deepEqual(plain(parsed.map((c) => c.text)), ['early', 'late']);
});

test('parseSRT: 대사 안의 숫자만 있는 줄과 여러 줄 대사를 그대로 둔다', () => {
  const env = loadContent();
  const parsed = env.probe.parseSRT('1\r\n00:00:01,000 --> 00:00:02,000\r\n두 줄\r\n2024\r\n\r\n2\r\n00:00:03,000 --> 00:00:04,000\r\nB');
  assert.equal(parsed.length, 2);
  assert.equal(parsed[0].text, '두 줄\n2024');
});

test('parseSRT: 번호 없는 자막에서 숫자뿐인 대사를 버리지 않는다', () => {
  const env = loadContent();
  const spaced = env.probe.parseSRT(
    '00:00:01,000 --> 00:00:02,000\n3\n\n00:00:03,000 --> 00:00:04,000\n2\n\n00:00:05,000 --> 00:00:06,000\n1',
  );
  assert.deepEqual(plain(spaced.map((c) => c.text)), ['3', '2', '1']);
  const packed = env.probe.parseSRT(
    '00:00:01,000 --> 00:00:02,000\n3\n00:00:03,000 --> 00:00:04,000\n2\n00:00:05,000 --> 00:00:06,000\n1',
  );
  assert.deepEqual(plain(packed.map((c) => c.text)), ['3', '2', '1']);
});

test('parseSRT: 번호 없는 자막에서 빈 줄 뒤의 숫자 줄도 대사로 남긴다', () => {
  const env = loadContent();
  const parsed = env.probe.parseSRT(
    '00:00:01,000 --> 00:00:02,000\nA\n\n42\n\n00:00:03,000 --> 00:00:04,000\nB',
  );
  assert.deepEqual(plain(parsed.map((c) => c.text)), ['A\n\n42', 'B']);
});

test('parseSRT: 번호 있는 자막에서 숫자뿐인 대사와 번호 줄을 구분한다', () => {
  const env = loadContent();
  const parsed = env.probe.parseSRT(
    '1\n00:00:01,000 --> 00:00:02,000\n3\n\n2\n00:00:03,000 --> 00:00:04,000\n2\n\n3\n00:00:05,000 --> 00:00:06,000\n1',
  );
  assert.deepEqual(plain(parsed.map((c) => c.text)), ['3', '2', '1']);
});

test('parseSRT: 번호 있는 자막에서 대사가 빈 블록은 다음 번호를 대사로 삼지 않는다', () => {
  const env = loadContent();
  const packed = env.probe.parseSRT('1\n00:00:01,000 --> 00:00:02,000\n2\n00:00:03,000 --> 00:00:04,000\nB');
  assert.deepEqual(plain(packed.map((c) => c.text)), ['B']);
  const spaced = env.probe.parseSRT('1\n00:00:01,000 --> 00:00:02,000\n\n2\n00:00:03,000 --> 00:00:04,000\nB');
  assert.deepEqual(plain(spaced.map((c) => c.text)), ['B']);
});

// ─── 4~5. 정리 함수와 고아 스크립트 ───

test('정리 함수는 오버레이·OSD·토스트를 지우고 타이머를 모두 멈춘다', async () => {
  const { env } = await playingEnv();
  env.probe.showOffsetOSD();
  env.probe.showToast('t');
  assert.ok(env.doc.querySelectorAll('#jimaku-overlay').length > 0);
  assert.equal(typeof env.sandbox.__jimakuContentCleanup, 'function');
  env.sandbox.__jimakuContentCleanup();
  for (const id of ['#jimaku-overlay', '#jimaku-osd', '#jimaku-toast']) {
    assert.equal(env.doc.querySelectorAll(id).length, 0, id);
  }
  assert.equal(env.liveTimers().length, 0);
});

test('확장 컨텍스트가 무효화되면 주기 콜백이 예외 없이 정리하고 멈춘다', async () => {
  const { env } = await playingEnv();
  assert.ok(env.liveTimers().length > 0);
  env.chrome.runtime.id = undefined;
  env.chrome.runtime.sendMessage = () => { throw new Error('Extension context invalidated.'); };
  env.chrome.storage.local.get = () => { throw new Error('Extension context invalidated.'); };
  for (const timer of env.liveTimers()) timer.fn();
  assert.equal(env.liveTimers().length, 0);
  assert.equal(env.doc.querySelectorAll('#jimaku-overlay').length, 0);
});

// ─── 6. 중단된 로드 ───

test('중단된 로드 뒤 같은 키로 다시 불러와도 저장된 오프셋을 복원한다', async () => {
  const env = loadContent({ storage: { subtitleOffsets: { b: 3 } } });
  env.addVideo({ currentTime: 11 });
  await env.probe.loadSubtitle(SRT3, null, null, null, 'a');
  env.probe.setSubtitleOffset(1.5);
  const first = env.probe.loadSubtitle(SRT3, null, null, null, 'b');
  const second = env.probe.loadSubtitle(SRT3, null, null, null, 'b');
  assert.equal(await first, false);
  assert.equal(await second, true);
  assert.equal(env.probe.subtitleOffset, 3);
});

// ─── 이중 자막 ───

test('다른 키의 자막을 불러올 때 dualContent 가 null 이면 이전 이중 자막을 비운다', async () => {
  const env = loadContent();
  env.addVideo({ currentTime: 11 });
  await env.probe.loadSubtitle(SRT3, null, SRT3, null, 'a');
  assert.equal(env.probe.dualSubtitles.length, 3);
  await env.probe.loadSubtitle(SRT3, null, null, null, 'b');
  assert.equal(env.probe.dualSubtitles.length, 0);
  // 같은 키 갱신이면 유지한다.
  await env.probe.loadSubtitle(SRT3, null, SRT3, null, 'b');
  await env.probe.loadSubtitle(SRT3, null, null, null, 'b');
  assert.equal(env.probe.dualSubtitles.length, 3);
});

// ─── 8. TVING allFrames ───

test('TVING allFrames 요청에 자막 트랙이 없는 프레임은 응답하지 않는다', () => {
  const env = loadContent({ url: 'https://www.tving.com/player/E1' });
  const video = env.addVideo({ currentTime: 1 });
  const respond = () => { throw new Error('응답하면 안 된다'); };
  const noTrack = env.probe.handleMessage({ type: 'GET_TVING_SUBTITLES', allFrames: true }, {}, respond);
  assert.equal(noTrack, false);
  video.textTracks = [{ kind: 'subtitles', language: 'ko', label: '한국어', mode: 'hidden', cues: [] }];
  const withTrack = env.probe.handleMessage({ type: 'GET_TVING_SUBTITLES', allFrames: true }, {}, () => {});
  assert.equal(withTrack, true);
});

// ─── 9. 트랙 수집 실패 원인 ───

function askTracks(env, type) {
  return new Promise((resolve) => env.probe.handleMessage({ type }, {}, resolve));
}
function dispatchPageMessage(env, data) {
  // 컨텍스트 안의 window 는 sandbox 원본이 아니라 전역 프록시이므로 그것을 source 로 씁니다.
  const pageWindow = vm.runInContext('window', env.sandbox);
  for (const fn of env.windowListeners.message || []) fn({ source: pageWindow, origin: env.sandbox.location.origin, data });
}

test('넷플릭스: 훅이 응답하지 않으면 원인을 hook_not_responding 으로 알린다', async () => {
  const env = loadContent({ url: 'https://www.netflix.com/watch/111', fastTimeouts: true });
  const info = await askTracks(env, 'GET_NETFLIX_SUBTITLE_TRACKS');
  assert.equal(info.entry, null);
  assert.equal(info.failureReason, 'hook_not_responding');
  assert.equal(info.hookInstalled, false);
});

test('넷플릭스: 다른 영상의 트랙만 있으면 movie_not_in_manifests 와 영상 ID 목록을 알린다', async () => {
  const env = loadContent({ url: 'https://www.netflix.com/watch/111', fastTimeouts: true });
  env.sandbox.postMessage = (message) => {
    if (message.type !== 'REQUEST_NETFLIX_TRACKS') return;
    setImmediate(() => dispatchPageMessage(env, { source: 'jimaku-netflix-subtitles', type: 'HOOK_STATUS', knownMovieIds: ['999'] }));
  };
  const info = await askTracks(env, 'GET_NETFLIX_SUBTITLE_TRACKS');
  assert.equal(info.entry, null);
  assert.equal(info.failureReason, 'movie_not_in_manifests');
  assert.equal(info.hookInstalled, true);
  assert.deepEqual(plain(info.knownMovieIds), ['999']);
});

test('프라임: 훅이 응답하지 않으면 원인을 hook_not_responding 으로 알린다', async () => {
  const env = loadContent({ url: 'https://www.primevideo.com/detail/B0ABC', fastTimeouts: true });
  const info = await askTracks(env, 'GET_PRIME_SUBTITLE_TRACKS');
  assert.equal(info.entry, null);
  assert.equal(info.failureReason, 'hook_not_responding');
});

test('넷플릭스·프라임 훅은 요청을 받으면 상태 메시지를 보낸다', () => {
  for (const [file, requestType, id] of [
    ['netflix-subtitles.js', 'REQUEST_NETFLIX_TRACKS', 'knownMovieIds'],
    ['prime-subtitles.js', 'REQUEST_PRIME_TRACKS', 'knownVideoIds'],
  ]) {
    const posted = [];
    let handler = null;
    const sandbox = {
      console, URL, setTimeout, clearTimeout, Map, Set, Promise, Response: function Response() {}, AbortController,
      XMLHttpRequest: function XMLHttpRequest() {},
      location: { origin: 'https://x.test', pathname: '/', href: 'https://x.test/' },
    };
    sandbox.Response.prototype.json = async () => ({});
    sandbox.XMLHttpRequest.prototype.open = () => {};
    sandbox.XMLHttpRequest.prototype.send = () => {};
    sandbox.XMLHttpRequest.prototype.addEventListener = () => {};
    sandbox.window = sandbox;
    sandbox.fetch = async () => ({});
    sandbox.postMessage = (message) => posted.push(message);
    sandbox.addEventListener = (type, fn) => { if (type === 'message') handler = fn; };
    vm.createContext(sandbox);
    vm.runInContext(fs.readFileSync(path.join(ROOT, file), 'utf8'), sandbox);
    handler({ source: vm.runInContext('window', sandbox), origin: 'https://x.test', data: { source: 'jimaku-content', type: requestType } });
    const status = posted.find((m) => m.type === 'HOOK_STATUS');
    assert.ok(status, file);
    assert.deepEqual(plain(status[id]), []);
  }
});

// ─── 10. history 패치 ───

test('콘텐츠 스크립트는 history.pushState/replaceState 를 건드리지 않는다', () => {
  const env = loadContent();
  const fresh = loadContent();
  assert.equal(env.sandbox.history.pushState.name, fresh.sandbox.history.pushState.name);
  assert.equal(env.sandbox.history.pushState.toString(), 'pushState() {}');
  assert.equal(env.sandbox.history.replaceState.toString(), 'replaceState() {}');
});

// ─── 7. 제목 정리 ───

test('제목 정리: 남은 시간 표기와 앞의 구분자를 함께 지운다', () => {
  const env = loadContent({ url: 'https://www.netflix.com/watch/111' });
  const run = (value) => vm.runInContext(`_normalizePageVideoTitle(${JSON.stringify(value)})`, env.sandbox);
  assert.equal(run('Title - 1시간 2분 남음'), 'Title');
  assert.equal(run('Title 12분 남았습니다'), 'Title');
  assert.equal(run('Title 残り 42分'), 'Title');
  assert.equal(run('残り 42分'), '');
  assert.equal(run('Game 2'), 'Game 2');
  assert.equal(run('1917'), '1917');
  assert.equal(run('Title 1시간 2분 남음'), 'Title');
});
