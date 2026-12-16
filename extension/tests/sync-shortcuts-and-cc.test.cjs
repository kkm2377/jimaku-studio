// 키보드 싱크 단축키, 한국어 CC 실시간 자동 싱크, OSD 피드백 통합 테스트.
// content.js 를 가짜 DOM·가짜 chrome 이 있는 vm 에서 실제로 실행합니다(audit-205-content 와 같은 방식).
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const ROOT = path.join(__dirname, '..');
const videoStateSource = fs.readFileSync(path.join(ROOT, 'video-state.js'), 'utf8');
const ccSyncSource = fs.readFileSync(path.join(ROOT, 'cc-sync.js'), 'utf8');
const contentSource = fs.readFileSync(path.join(ROOT, 'content.js'), 'utf8');
const GUARD_END = '} // end of __jimakuLoaded guard';
assert.ok(contentSource.includes(GUARD_END));

const NETFLIX_URL = 'https://www.netflix.com/watch/81234567';
const TVING_URL = 'https://www.tving.com/contents/E004615360';
const START_MS = 1_000_000;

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
    this.shadow = null;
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
  contains(other) {
    for (let node = other; node; node = node.parentElement) if (node === this) return true;
    return false;
  }
  closest(selector) {
    for (let node = this; node; node = node.parentElement) {
      if (selector.startsWith('#') && node.id === selector.slice(1)) return node;
    }
    return null;
  }
  setAttribute(name, value) { this.attrs[name] = value; }
  getAttribute(name) { return this.attrs[name] ?? null; }
  attachShadow() {
    this.shadow = new FakeEl('shadow', this.doc);
    return this.shadow;
  }
  addEventListener(type, fn) { (this.listeners[type] ||= new Set()).add(fn); }
  removeEventListener(type, fn) { this.listeners[type]?.delete(fn); }
  getBoundingClientRect() { return { width: 640, height: 360, top: 0, left: 0 }; }
}

function makeVideo(doc, { currentTime = 0, duration = 3600, paused = false } = {}) {
  const video = new FakeEl('video', doc);
  Object.assign(video, { currentTime, duration, paused, ended: false, playbackRate: 1, textTracks: [] });
  return video;
}

function collectText(node, out = []) {
  if (!node) return out;
  if (node.textContent) out.push(node.textContent);
  for (const child of node.children || []) collectText(child, out);
  return out;
}

// 테스트마다 독립된 콘텐츠 스크립트 환경을 만듭니다.
function loadContent({ url = 'https://example.test/watch', storage = {} } = {}) {
  const timers = [];
  let nextTimerId = 1;
  const addTimer = (fn, ms, repeat) => {
    const timer = { id: nextTimerId++, fn, ms, repeat, cleared: false };
    timers.push(timer);
    return timer.id;
  };
  const clearTimer = (id) => { const t = timers.find((x) => x.id === id); if (t) t.cleared = true; };

  const clock = { now: START_MS };
  class FakeDate extends Date {
    static now() { return clock.now; }
  }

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
  const env = {
    captionNodes: [],       // .player-timedtext-text-container 로 돌려줄 가짜 넷플릭스 CC 노드
    adSelectorQueries: 0,   // 광고 UI 선택자로 DOM 을 훑은 횟수
    sent: [],               // chrome.runtime.sendMessage 로 나간 메시지
    backend: null,          // 배경 서비스 응답 함수
    adTransition: 'NONE',   // 다음 tracker.update 가 돌려줄 전환(한 번만 쓰임)
  };
  doc.querySelectorAll = (selector) => {
    if (selector === 'video') return [...doc.videos];
    if (selector.startsWith('#')) return walk(doc.documentElement, (n) => n.id === selector.slice(1));
    if (selector === '.player-timedtext-text-container') return [...env.captionNodes];
    if (selector.includes('ads-info') || selector.includes('ad-badge') || selector.includes('ad-info')) {
      env.adSelectorQueries += 1;
    }
    return [];
  };
  doc.querySelector = (selector) => doc.querySelectorAll(selector)[0] || null;

  const storageData = { ...storage };
  const sets = [];
  const chrome = {
    runtime: {
      id: 'ext-1',
      getManifest: () => ({ version: '9.9.9' }),
      onMessage: { listeners: new Set(), addListener(fn) { this.listeners.add(fn); }, removeListener(fn) { this.listeners.delete(fn); } },
      sendMessage: (message) => {
        env.sent.push(message);
        return Promise.resolve(env.backend ? env.backend(message) : undefined);
      },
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
  const captureOf = (opts) => opts === true || (opts && opts.capture === true) || false;
  const sandbox = {
    console: { log() {}, info() {}, warn() {}, error() {} },
    URL, URLSearchParams, Uint8Array, TextDecoder, atob, Promise, Math, Date: FakeDate, Number, String, Array, Map, Set, WeakSet,
    chrome,
    document: doc,
    location,
    history: { pushState() {}, replaceState() {} },
    HTMLVideoElement: FakeEl,
    performance,
    requestAnimationFrame: (fn) => { fn(); return 0; },
    getComputedStyle: () => ({ display: 'block', visibility: 'visible', opacity: '1' }),
    setTimeout: (fn, ms) => addTimer(fn, ms, false),
    setInterval: (fn, ms) => addTimer(fn, ms, true),
    clearTimeout: clearTimer,
    clearInterval: clearTimer,
    // DOM 과 같이 (type, fn, capture) 가 모두 같아야 리스너가 제거되도록 흉내 냅니다.
    addEventListener: (type, fn, opts) => {
      (windowListeners[type] ||= []).push({ fn, capture: captureOf(opts) });
    },
    removeEventListener: (type, fn, opts) => {
      const list = windowListeners[type];
      if (!list) return;
      const idx = list.findIndex((entry) => entry.fn === fn && entry.capture === captureOf(opts));
      if (idx >= 0) list.splice(idx, 1);
    },
    postMessage() {},
  };
  sandbox.window = sandbox;
  sandbox.globalThis = sandbox;
  sandbox.window.top = sandbox;
  sandbox.window.getComputedStyle = sandbox.getComputedStyle;
  vm.createContext(sandbox);
  vm.runInContext(videoStateSource, sandbox);
  vm.runInContext(ccSyncSource, sandbox);

  // 광고 시계는 테스트가 직접 조종합니다. 전환은 adTransition 으로 한 번만 내보냅니다.
  const realVideoState = sandbox.JimakuVideoState;
  sandbox.JimakuVideoState = {
    ...realVideoState,
    createAdTimelineTracker: () => ({
      update(input) {
        const transition = env.adTransition;
        env.adTransition = 'NONE';
        return {
          isAdPlaying: false,
          transition,
          reason: 'content_playing',
          effectiveContentTimeSeconds: input.currentTime + (env.effectiveDelta || 0),
          skippedAdCount: 0,
          skippedAdDurationSeconds: 0,
          stitchedAdOffsetSeconds: 0,
        };
      },
    }),
  };

  const probe = `
    globalThis.__probe = {
      get subtitles() { return subtitles; },
      get dualSubtitles() { return dualSubtitles; },
      get subtitleOffset() { return subtitleOffset; },
      get liveCcObservations() { return _liveCcObservations; },
      get postAdSyncTimers() { return _postAdSyncTimers; },
      loadSubtitle, onTimeUpdate, setSubtitleOffset, handleMessage: _handleJimakuRuntimeMessage,
    };
  `;
  vm.runInContext(contentSource.replace(GUARD_END, `${probe}\n${GUARD_END}`), sandbox, { filename: 'content.js' });
  return Object.assign(env, {
    sandbox, chrome, doc, timers, sets, storageData, windowListeners, clock,
    probe: sandbox.__probe,
    addVideo(options) { const v = makeVideo(doc, options); doc.body.appendChild(v); doc.videos.push(v); return v; },
    // window 캡처 단계 keydown 리스너를 호출합니다. 반환값으로 preventDefault/stopPropagation 여부를 봅니다.
    key(init = {}, target = null) {
      const event = {
        key: '', code: '', altKey: false, shiftKey: false, ctrlKey: false, metaKey: false,
        target: target || doc.body,
        defaultPrevented: false, propagationStopped: false,
        preventDefault() { this.defaultPrevented = true; },
        stopPropagation() { this.propagationStopped = true; },
        ...init,
      };
      for (const entry of [...(windowListeners.keydown || [])]) {
        if (entry.capture) entry.fn(event);
      }
      return event;
    },
    osdText() {
      const host = doc.querySelectorAll('#jimaku-osd')[0];
      if (!host) return '';
      return collectText(host.shadow || host).filter((t) => !t.includes('.jimaku-osd-pill')).join(' | ');
    },
    osdHost() { return doc.querySelectorAll('#jimaku-osd')[0] || null; },
    fetchMessages() { return env.sent.filter((m) => m.type === 'FETCH_REALTIME_CC_SYNC_DATA'); },
    liveTimers() { return timers.filter((timer) => !timer.cleared); },
    advance(ms) { clock.now += ms; },
    async fireTimer(ms) {
      const timer = timers.find((t) => t.ms === ms && !t.repeat && !t.cleared);
      if (!timer) return false;
      timer.cleared = true;
      await timer.fn();
      return true;
    },
  });
}

async function flush(times = 6) {
  for (let i = 0; i < times; i += 1) await new Promise((resolve) => setImmediate(resolve));
}

function sendMessage(env, message) {
  return new Promise((resolve) => {
    const keepOpen = env.probe.handleMessage(message, {}, resolve);
    assert.equal(keepOpen, true, 'AUTO_SYNC_SUBTITLE_NOW 는 비동기 응답이어야 합니다');
  });
}

// ─── 시나리오 자료 ───

const KO_LINES = [
  '그래서 오늘은 정말 중요한 이야기를 하려고 합니다',
  '먼저 어제 있었던 일부터 천천히 설명해 드릴게요',
  '사실 저도 처음에는 믿을 수가 없었습니다',
  '창밖에는 하루 종일 차가운 비가 내리고 있었어요',
  '우리가 함께 만들었던 약속을 기억하고 있나요',
  '내일 아침 일찍 공항으로 출발해야 할 것 같아요',
  '이 편지를 읽게 되면 모든 사실을 알게 될 거예요',
  '아무도 모르게 준비해 온 선물이 서랍 안에 있어요',
  '지금 당장 병원으로 가야 한다고 의사가 말했습니다',
  '오래된 사진 속에서 낯익은 얼굴을 발견했습니다',
  '마지막 열차가 떠나기 전에 서둘러 역으로 가세요',
  '그날 밤 우리가 나눈 이야기는 아직도 생생합니다',
];

function pad(n, width = 2) { return String(n).padStart(width, '0'); }
function clock(seconds, sep) {
  const total = Math.round(seconds * 1000);
  const h = Math.floor(total / 3600000);
  const m = Math.floor((total % 3600000) / 60000);
  const s = Math.floor((total % 60000) / 1000);
  const ms = total % 1000;
  return `${pad(h)}:${pad(m)}:${pad(s)}${sep}${pad(ms, 3)}`;
}
function buildSrt(cues) {
  return cues.map((cue, i) => `${i + 1}\n${clock(cue.start, ',')} --> ${clock(cue.end, ',')}\n${cue.text}\n`).join('\n');
}
function buildVtt(cues) {
  return `WEBVTT\n\n${cues.map((cue) => `${clock(cue.start, '.')} --> ${clock(cue.end, '.')}\n${cue.text}\n`).join('\n')}`;
}
// 녹음 한국어 자막: 60초부터 4초 간격
const REC_KO_CUES = KO_LINES.map((text, i) => ({ start: 60 + i * 4, end: 63 + i * 4, text }));
const REC_KO_SRT = buildSrt(REC_KO_CUES);
const JA_SRT = buildSrt(REC_KO_CUES.map((cue, i) => ({ ...cue, text: `日本語の字幕です ${i}` })));

function captionNode(env, text) {
  const node = new FakeEl('div', env.doc);
  node.textContent = text;
  node.innerText = text;
  return node;
}

// 영상이 재생 중이고 한국어 자막이 로드된 환경
async function koEnv({ url = 'https://example.test/watch', currentTime = 100 } = {}) {
  const env = loadContent({ url });
  const video = env.addVideo({ currentTime });
  await env.probe.loadSubtitle(REC_KO_SRT, null, null, null, 'key-ko', '', {
    language: 'ko', filename: 'ep1.srt', sessionId: 'ep1', source: 'local', title: '테스트',
  });
  return { env, video };
}

// 두 개의 서로 다른 CC 를 시간 간격을 두고 관찰시킵니다(녹음 cue 인덱스 -> 화면 CC 시각).
function observeCaptions(env, video, pairs) {
  for (const [index, effectiveTime] of pairs) {
    env.captionNodes = [captionNode(env, KO_LINES[index])];
    video.currentTime = effectiveTime;
    env.advance(400);
    env.probe.onTimeUpdate();
  }
}

// ─── 1~5. 키보드 단축키 ───

test('< > , . [ ] 단축키는 0.5초씩 조절하고 이벤트를 막으며 OSD 에 값을 보여 준다', async () => {
  const { env } = await koEnv();
  const cases = [
    [{ key: '<', code: 'Comma', shiftKey: true }, -0.5, '◀ -0.5s', '(늦춤)'],
    [{ key: '>', code: 'Period', shiftKey: true }, 0, '▶ +0.5s', '(초기화)'],
    [{ key: ',', code: 'Comma' }, -0.5, '◀ -0.5s', '(늦춤)'],
    [{ key: '.', code: 'Period' }, 0, '▶ +0.5s', '(초기화)'],
    [{ key: '[', code: 'BracketLeft' }, -0.5, '◀ -0.5s', '(늦춤)'],
    [{ key: ']', code: 'BracketRight' }, 0, '▶ +0.5s', '(초기화)'],
  ];
  for (const [init, expectedOffset, badge, dir] of cases) {
    const event = env.key(init);
    assert.equal(env.probe.subtitleOffset, expectedOffset, JSON.stringify(init));
    assert.equal(event.defaultPrevented, true, `${init.key} preventDefault`);
    assert.equal(event.propagationStopped, true, `${init.key} stopPropagation`);
    const text = env.osdText();
    assert.ok(text.includes(badge), text);
    assert.ok(text.includes(`자막 싱크: ${expectedOffset > 0 ? '+' : ''}${expectedOffset.toFixed(1)}초 ${dir}`), text);
    assert.equal(env.osdHost().style.opacity, '1');
  }
});

test('연속으로 누르면 펄스 표시가 번갈아 바뀌고 OSD 는 2.2초 뒤 사라진다', async () => {
  const { env } = await koEnv();
  env.key({ key: ']', code: 'BracketRight' });
  const pill = env.osdHost().shadow.children.find((c) => c.className === 'jimaku-osd-pill');
  const first = pill.getAttribute('data-pulse');
  env.key({ key: ']', code: 'BracketRight' });
  const second = pill.getAttribute('data-pulse');
  assert.notEqual(first, second);
  assert.equal(env.probe.subtitleOffset, 1);
  const fadeTimers = env.timers.filter((t) => t.ms === 2200 && !t.repeat);
  assert.equal(fadeTimers.filter((t) => !t.cleared).length, 1, '이전 타이머는 정리돼야 합니다');
  await env.fireTimer(2200);
  assert.equal(env.osdHost().style.opacity, '0');
});

test('Alt 를 함께 누르면 5초씩 조절한다 (macOS 의 Alt 문자 변환 포함)', async () => {
  const { env } = await koEnv();
  let event = env.key({ key: '<', code: 'Comma', altKey: true, shiftKey: true });
  assert.equal(env.probe.subtitleOffset, -5);
  assert.ok(env.osdText().includes('◀◀ -5.0s'), env.osdText());
  assert.equal(event.defaultPrevented, true);
  assert.equal(event.propagationStopped, true);

  env.key({ key: '≤', code: 'Comma', altKey: true });
  assert.equal(env.probe.subtitleOffset, -10);

  env.key({ key: '>', code: 'Period', altKey: true, shiftKey: true });
  assert.equal(env.probe.subtitleOffset, -5);
  assert.ok(env.osdText().includes('▶▶ +5.0s'), env.osdText());

  env.key({ key: '‘', code: 'BracketRight', altKey: true });
  assert.equal(env.probe.subtitleOffset, 0);
  env.key({ key: '“', code: 'BracketLeft', altKey: true });
  assert.equal(env.probe.subtitleOffset, -5);
  env.key({ key: ']', code: 'BracketRight', altKey: true });
  assert.equal(env.probe.subtitleOffset, 0);
  env.key({ key: '[', code: 'BracketLeft', altKey: true });
  assert.equal(env.probe.subtitleOffset, -5);
  event = env.key({ key: '.', code: 'Period', altKey: true });
  assert.equal(env.probe.subtitleOffset, 0);
  assert.equal(event.defaultPrevented, true);
});

test('한국어·일본어 IME 로 e.key 가 Process 여도 e.code 로 동작한다', async () => {
  const { env } = await koEnv();
  env.key({ key: 'Process', code: 'Period' });
  assert.equal(env.probe.subtitleOffset, 0.5);
  env.key({ key: 'Process', code: 'BracketRight' });
  assert.equal(env.probe.subtitleOffset, 1);
  env.key({ key: 'Process', code: 'Comma' });
  assert.equal(env.probe.subtitleOffset, 0.5);
  env.key({ key: 'Process', code: 'BracketLeft' });
  assert.equal(env.probe.subtitleOffset, 0);
  env.key({ key: 'Process', code: 'Period', altKey: true });
  assert.equal(env.probe.subtitleOffset, 5);
  const event = env.key({ key: 'Process', code: 'Backslash' });
  assert.equal(env.probe.subtitleOffset, 0);
  assert.equal(event.defaultPrevented, true);
});

test('입력창·contentEditable·Ctrl/Meta 조합·자막 없음에서는 단축키를 무시한다', async () => {
  const { env } = await koEnv();
  const input = new FakeEl('input', env.doc);
  const textarea = new FakeEl('textarea', env.doc);
  const select = new FakeEl('select', env.doc);
  const editable = new FakeEl('div', env.doc);
  editable.isContentEditable = true;
  for (const target of [input, textarea, select, editable]) {
    const event = env.key({ key: ']', code: 'BracketRight' }, target);
    assert.equal(event.defaultPrevented, false, target.tagName);
    assert.equal(env.probe.subtitleOffset, 0, target.tagName);
  }
  // Shadow DOM 안의 입력창은 composedPath 의 첫 요소로 판단합니다.
  const shadowInput = { tagName: 'INPUT' };
  const composed = env.key({ key: ']', code: 'BracketRight', composedPath: () => [shadowInput, env.doc.body] });
  assert.equal(composed.defaultPrevented, false);
  assert.equal(env.probe.subtitleOffset, 0);

  for (const mod of [{ ctrlKey: true }, { metaKey: true }]) {
    const event = env.key({ key: ']', code: 'BracketRight', ...mod });
    assert.equal(event.defaultPrevented, false);
    assert.equal(env.probe.subtitleOffset, 0);
  }
  const autoInInput = env.key({ key: 'A', code: 'KeyA', altKey: true, shiftKey: true }, input);
  assert.equal(autoInInput.defaultPrevented, false);
  assert.equal(env.fetchMessages().length, 0);

  // 자막이 없으면 어떤 단축키도 가로채지 않습니다.
  const empty = loadContent();
  empty.addVideo({ currentTime: 1 });
  const event = empty.key({ key: ']', code: 'BracketRight' });
  assert.equal(event.defaultPrevented, false);
  assert.equal(empty.probe.subtitleOffset, 0);
});

test('\\ 는 오프셋을 0.0초로 초기화하고 OSD 에 초기화를 보여 준다 (Alt+\\ 는 무시)', async () => {
  const { env } = await koEnv();
  env.probe.setSubtitleOffset(3.5);
  const ignored = env.key({ key: '\\', code: 'Backslash', altKey: true });
  assert.equal(ignored.defaultPrevented, false);
  assert.equal(env.probe.subtitleOffset, 3.5);

  const event = env.key({ key: '\\', code: 'Backslash' });
  assert.equal(env.probe.subtitleOffset, 0);
  assert.equal(event.defaultPrevented, true);
  assert.equal(event.propagationStopped, true);
  const text = env.osdText();
  assert.ok(text.includes('↺ 초기화'), text);
  assert.ok(text.includes('자막 싱크: 0.0초 (초기화)'), text);
});

test('단축키 리스너는 window 캡처 단계에만 붙고 OSD 는 getOverlayParent 에 붙는다', async () => {
  const { env } = await koEnv();
  const entries = env.windowListeners.keydown || [];
  assert.equal(entries.length, 1);
  assert.equal(entries[0].capture, true);
  assert.equal(env.doc.listeners.keydown?.size || 0, 0);
  env.key({ key: ']', code: 'BracketRight' });
  assert.equal(env.osdHost().parentElement, env.doc.body);
  const fsEl = new FakeEl('div', env.doc);
  env.doc.body.appendChild(fsEl);
  env.doc.fullscreenElement = fsEl;
  env.key({ key: ']', code: 'BracketRight' });
  assert.equal(env.osdHost().parentElement, fsEl);
});

// ─── 6. 화면 CC 로 광고 시계 어긋남 복구 ───

test('AUTO_SYNC_SUBTITLE_NOW 는 넷플릭스 화면 한국어 CC 로 재생 광고 시계 -32.0초를 복구한다', async () => {
  const { env, video } = await koEnv({ url: NETFLIX_URL });
  // 녹음 자막 68초(2번)·76초(4번) 대사가 재생 시계 100초·108초에 나온 상황 → 오프셋 -32
  observeCaptions(env, video, [[2, 100], [4, 108]]);
  assert.equal(env.probe.liveCcObservations.length, 2);
  video.currentTime = 112;

  const response = await sendMessage(env, { type: 'AUTO_SYNC_SUBTITLE_NOW' });
  assert.equal(response.ok, true);
  assert.equal(response.offset, -32);
  assert.equal(response.delta, -32);
  assert.equal(response.method, 'live_dom_cc');
  assert.equal(env.probe.subtitleOffset, -32);
  assert.equal(env.fetchMessages().length, 0, '화면 CC 로 충분하면 매니페스트를 받지 않습니다');
  const text = env.osdText();
  assert.ok(text.includes('✨ 자동 싱크'), text);
  assert.ok(text.includes('자막 싱크: -32.0초 (늦춤)'), text);
  assert.ok(text.includes('한국어 CC 자동 싱크'), text);
  assert.equal(env.storageData.subtitleOffset, -32);
});

test('Alt+Shift+A 는 확인 중 OSD 를 보이고 화면 CC 한 줄만 있어도 강한 일치면 맞춘다', async () => {
  const { env, video } = await koEnv({ url: NETFLIX_URL });
  env.captionNodes = [captionNode(env, KO_LINES[2])];
  video.currentTime = 100;
  const event = env.key({ key: 'Å', code: 'KeyA', altKey: true, shiftKey: true });
  assert.equal(event.defaultPrevented, true);
  assert.equal(event.propagationStopped, true);
  await flush();
  assert.equal(env.probe.subtitleOffset, -32);
  assert.ok(env.osdText().includes('-32.0초'), env.osdText());
});

test('확인 중 OSD 와 한국어 CC 를 못 찾았을 때 안내 문구를 보여 준다', async () => {
  const { env } = await koEnv({ url: NETFLIX_URL });
  let release;
  env.backend = () => new Promise((resolve) => { release = () => resolve({ ok: true, recordedKoContent: '', referenceCcContent: '' }); });
  const pending = sendMessage(env, { type: 'AUTO_SYNC_SUBTITLE_NOW' });
  assert.ok(env.osdText().includes('한국어 CC로 싱크 확인 중...'), env.osdText());
  await flush();
  release();
  const response = await pending;
  assert.equal(response.ok, false);
  assert.ok(response.error.includes('한국어 CC를 찾지 못했습니다'), response.error);
  assert.ok(env.osdText().includes('한국어 자막(CC)을 잠깐 켠 뒤 다시 눌러 주세요'), env.osdText());
  assert.equal(env.probe.subtitleOffset, 0);
});

test('화면 CC 가 어느 대사와도 안 맞으면 대사 직후 재시도 안내를 보여 준다', async () => {
  const { env } = await koEnv({ url: NETFLIX_URL });
  env.captionNodes = [captionNode(env, '전혀 관계없는 다른 드라마의 대사가 여기에 나옵니다')];
  env.backend = () => ({ ok: true, referenceCcContent: '' });
  const response = await sendMessage(env, { type: 'AUTO_SYNC_SUBTITLE_NOW' });
  assert.equal(response.ok, false);
  assert.ok(response.error.includes('일치하는 한국어 대사를 더 찾지 못했습니다'), response.error);
});

test('자막이 없거나 cc-sync 가 없으면 안전하게 실패 응답을 돌려준다', async () => {
  const bare = loadContent({ url: NETFLIX_URL });
  bare.addVideo({ currentTime: 5 });
  const response = await sendMessage(bare, { type: 'AUTO_SYNC_SUBTITLE_NOW' });
  assert.equal(response.ok, false);
  assert.equal(response.reason, 'no_subtitles');

  const { env } = await koEnv({ url: NETFLIX_URL });
  env.sandbox.JimakuCcSync = undefined;
  const noModule = await sendMessage(env, { type: 'AUTO_SYNC_SUBTITLE_NOW' });
  assert.equal(noModule.ok, false);
  assert.equal(noModule.reason, 'cc_sync_unavailable');
});

test('자막 오버레이 안의 글자는 화면 CC 관찰에서 제외한다', async () => {
  const { env, video } = await koEnv({ url: NETFLIX_URL });
  const overlay = env.doc.querySelectorAll('#jimaku-overlay')[0];
  assert.ok(overlay);
  const own = captionNode(env, KO_LINES[2]);
  overlay.appendChild(own);
  env.captionNodes = [own];
  video.currentTime = 100;
  env.advance(400);
  env.probe.onTimeUpdate();
  assert.equal(env.probe.liveCcObservations.length, 0);
});

test('TVING 은 textTracks 의 activeCues 를 화면 CC 로 쓴다', async () => {
  const { env, video } = await koEnv({ url: TVING_URL });
  video.textTracks = [
    { kind: 'metadata', mode: 'hidden', activeCues: [{ text: '무시할 메타데이터 트랙의 텍스트' }] },
    { kind: 'captions', mode: 'disabled', activeCues: [{ text: '꺼진 트랙의 대사는 읽지 않습니다 정말로' }] },
    { kind: 'subtitles', mode: 'hidden', activeCues: [{ text: KO_LINES[2] }] },
  ];
  video.currentTime = 100;
  const response = await sendMessage(env, { type: 'AUTO_SYNC_SUBTITLE_NOW' });
  assert.equal(response.ok, true);
  assert.equal(env.probe.subtitleOffset, -32);
  assert.equal(env.probe.liveCcObservations.length, 1);
});

// ─── 7. 매니페스트 CC 로 녹음 어긋남 복구 ───

test('화면 CC 가 없으면 FETCH_REALTIME_CC_SYNC_DATA 의 매니페스트 한국어 CC 로 +32.0초를 복구한다', async () => {
  const { env } = await koEnv({ url: NETFLIX_URL, currentTime: 100 });
  // 실제 방송 CC 는 녹음 자막보다 32초 일찍 나온다 → 오프셋 +32
  const ccCues = REC_KO_CUES.map((cue) => ({ ...cue, start: cue.start - 32 + 0, end: cue.end - 32 }));
  env.backend = (message) => {
    assert.equal(message.type, 'FETCH_REALTIME_CC_SYNC_DATA');
    return { ok: true, referenceCcContent: buildVtt(ccCues), referenceCcFormat: 'webvtt', recordedKoContent: '' };
  };
  const response = await sendMessage(env, { type: 'AUTO_SYNC_SUBTITLE_NOW' });
  assert.equal(response.ok, true);
  assert.equal(response.offset, 32);
  assert.equal(response.method, 'manifest_cc');
  assert.equal(env.probe.subtitleOffset, 32);

  const fetches = env.fetchMessages();
  assert.equal(fetches.length, 1);
  assert.equal(fetches[0].target, 'background');
  assert.equal(fetches[0].needRecordedKo, false);
  assert.equal(fetches[0].needReferenceCc, true);
  assert.equal(fetches[0].url, NETFLIX_URL);
  assert.equal(fetches[0].subtitleMeta.language, 'ko');
  assert.ok(env.osdText().includes('자막 싱크: +32.0초 (앞당김)'), env.osdText());
});

test('일본어 자막은 이중 자막 트랙을 한국어 원문으로 쓰고, 없으면 배경 서비스에서 받아 캐시한다', async () => {
  // 1) 이중 자막 트랙이 한국어 원문
  const dual = loadContent({ url: NETFLIX_URL });
  const dualVideo = dual.addVideo({ currentTime: 100 });
  await dual.probe.loadSubtitle(JA_SRT, null, REC_KO_SRT, null, 'key-ja', '', {
    language: 'ja', filename: 'ep1.srt', source: 'local',
  });
  observeCaptions(dual, dualVideo, [[2, 100], [4, 108]]);
  const first = await sendMessage(dual, { type: 'AUTO_SYNC_SUBTITLE_NOW' });
  assert.equal(first.ok, true);
  assert.equal(dual.probe.subtitleOffset, -32);
  assert.equal(dual.fetchMessages().length, 0);

  // 2) 이중 자막이 없으면 배경 서비스가 한국어 원문을 준다. 두 번째부터는 캐시를 쓴다.
  const env = loadContent({ url: NETFLIX_URL });
  const video = env.addVideo({ currentTime: 100 });
  await env.probe.loadSubtitle(JA_SRT, null, null, null, 'key-ja2', '', {
    language: 'ja', filename: 'ep2.srt', source: 'local',
  });
  env.backend = () => ({ ok: true, recordedKoContent: REC_KO_SRT, referenceCcContent: '' });
  observeCaptions(env, video, [[2, 100], [4, 108]]);
  const second = await sendMessage(env, { type: 'AUTO_SYNC_SUBTITLE_NOW' });
  assert.equal(second.ok, true);
  assert.equal(env.probe.subtitleOffset, -32);
  assert.equal(env.fetchMessages().length, 1);
  assert.equal(env.fetchMessages()[0].needRecordedKo, true);

  env.probe.setSubtitleOffset(0);
  const third = await sendMessage(env, { type: 'AUTO_SYNC_SUBTITLE_NOW' });
  assert.equal(third.ok, true);
  assert.equal(env.probe.subtitleOffset, -32);
  assert.equal(env.fetchMessages().length, 1, '캐시된 한국어 원문을 다시 요청하지 않습니다');
});

test('한국어 원문을 어디서도 구하지 못하면 원문 파일이 없다는 안내를 보여 준다', async () => {
  const env = loadContent({ url: NETFLIX_URL });
  env.addVideo({ currentTime: 100 });
  await env.probe.loadSubtitle(JA_SRT, null, null, null, 'key-ja3', '', { language: 'ja', filename: 'ep3.srt' });
  env.backend = () => ({ ok: true, recordedKoContent: '', referenceCcContent: '' });
  const response = await sendMessage(env, { type: 'AUTO_SYNC_SUBTITLE_NOW' });
  assert.equal(response.ok, false);
  assert.ok(response.error.includes('한국어 원문 파일이 없어'), response.error);
  assert.ok(env.osdText().includes('한국어 원문 파일이 없어'), env.osdText());
});

// ─── 8. 광고 뒤 자동 재싱크 ───

async function adExitedEnv() {
  const { env, video } = await koEnv({ url: NETFLIX_URL });
  env.adTransition = 'AD_EXITED';
  env.probe.onTimeUpdate();
  return { env, video };
}

test('AD_EXITED 뒤 3.5초·9초 자동 재싱크가 예약되고 높은 확신의 보정을 자동 적용한다', async () => {
  const { env, video } = await adExitedEnv();
  assert.equal(env.probe.postAdSyncTimers.length, 2);
  assert.deepEqual(env.timers.filter((t) => [3500, 9000].includes(t.ms)).map((t) => t.ms).sort(), [3500, 9000]);

  observeCaptions(env, video, [[2, 100], [4, 108]]);
  await env.fireTimer(3500);
  assert.equal(env.probe.subtitleOffset, -32);
  assert.ok(env.osdText().includes('광고 후 한국어 CC 자동 보정'), env.osdText());

  // 이미 맞췄으므로 두 번째 시도는 아무것도 하지 않습니다.
  env.probe.setSubtitleOffset(-31.9);
  env.advance(11000);
  await env.fireTimer(9000);
  assert.equal(env.probe.subtitleOffset, -31.9);
});

test('광고 뒤 자동 싱크는 사용자가 10초 안에 직접 조절했다면 건너뛰고 나중 시도에서 적용한다', async () => {
  const { env, video } = await adExitedEnv();
  observeCaptions(env, video, [[2, 100], [4, 108]]);
  env.key({ key: ']', code: 'BracketRight' });
  assert.equal(env.probe.subtitleOffset, 0.5);

  env.advance(3500);
  await env.fireTimer(3500);
  assert.equal(env.probe.subtitleOffset, 0.5, '수동 조절 직후에는 덮어쓰지 않습니다');
  assert.equal(env.fetchMessages().length, 0);

  env.advance(8000);
  await env.fireTimer(9000);
  assert.equal(env.probe.subtitleOffset, -32);
});

test('광고 뒤 자동 싱크는 0.8초 미만의 작은 차이는 조용히 넘어간다', async () => {
  const { env, video } = await adExitedEnv();
  observeCaptions(env, video, [[2, 100], [4, 108]]);
  env.probe.setSubtitleOffset(-31.6);
  env.advance(11000);
  const osdBefore = env.osdText();
  await env.fireTimer(3500);
  assert.equal(env.probe.subtitleOffset, -31.6);
  assert.equal(env.osdText(), osdBefore);
});

test('광고 뒤 자동 싱크는 화면 CC 한 줄만으로는 보정하지 않는다', async () => {
  const { env, video } = await adExitedEnv();
  observeCaptions(env, video, [[2, 100]]);
  env.backend = () => ({ ok: true, referenceCcContent: '' });
  await env.fireTimer(3500);
  assert.equal(env.probe.subtitleOffset, 0);
  assert.equal(env.osdText(), '', '자동 시도는 실패해도 조용합니다');
});

test('광고에 다시 들어가면 예약된 자동 싱크와 이전 CC 관찰을 버린다', async () => {
  const { env, video } = await adExitedEnv();
  observeCaptions(env, video, [[2, 100]]);
  assert.equal(env.probe.liveCcObservations.length, 1);
  env.adTransition = 'AD_ENTERED';
  env.probe.onTimeUpdate();
  assert.equal(env.probe.postAdSyncTimers.length, 0);
  assert.equal(env.timers.filter((t) => [3500, 9000].includes(t.ms) && !t.cleared).length, 0);
  assert.equal(env.probe.liveCcObservations.length, 0);
});

test('새 자막을 불러오면 관찰 기록과 예약된 자동 싱크가 초기화된다', async () => {
  const { env, video } = await adExitedEnv();
  observeCaptions(env, video, [[2, 100]]);
  const postAdTimers = env.liveTimers().filter((timer) => [3500, 9000].includes(timer.ms));
  assert.equal(postAdTimers.length, 2);
  await env.probe.loadSubtitle(REC_KO_SRT, null, null, null, 'key-other', '', { language: 'ko', filename: 'other.srt' });
  assert.equal(env.probe.liveCcObservations.length, 0);
  assert.equal(env.probe.postAdSyncTimers.length, 0);
  assert.ok(postAdTimers.every((timer) => timer.cleared));
  observeCaptions(env, video, [[4, 108]]);
  assert.equal(env.probe.liveCcObservations[0].text, KO_LINES[4]);
});

test('광고 뒤 CC 파일을 기다리는 동안 수동으로 조절한 오프셋을 유지한다', async () => {
  const { env } = await adExitedEnv();
  let resolveFetch;
  env.backend = () => new Promise((resolve) => { resolveFetch = resolve; });
  const pending = env.fireTimer(3500);
  assert.equal(env.fetchMessages().length, 1);

  env.key({ key: ']', code: 'BracketRight' });
  env.advance(11000);
  resolveFetch({ ok: true, referenceCcContent: buildVtt(REC_KO_CUES.map((cue) => ({
    ...cue, start: cue.start + 32, end: cue.end + 32,
  }))), referenceCcFormat: 'webvtt' });
  await pending;

  assert.equal(env.probe.subtitleOffset, 0.5);
});

// ─── 시크 직후 DOM 스캔 ───

test('seeked 이벤트는 광고 UI 캐시를 무시하고 DOM 을 바로 다시 훑는다', async () => {
  const { env, video } = await koEnv({ url: NETFLIX_URL });
  env.probe.onTimeUpdate();
  env.adSelectorQueries = 0;
  env.probe.onTimeUpdate();
  assert.equal(env.adSelectorQueries, 0, '캐시 시간 안에서는 다시 훑지 않습니다');
  const seeked = [...(video.listeners.seeked || [])];
  assert.equal(seeked.length, 1);
  seeked[0]();
  assert.ok(env.adSelectorQueries > 0, 'seeked 는 강제로 DOM 을 훑어야 합니다');
});

// ─── 9. 정리 ───

test('정리 함수는 캡처 keydown 리스너·광고 뒤 싱크 타이머·OSD 를 모두 없앤다', async () => {
  const { env } = await adExitedEnv();
  env.key({ key: ']', code: 'BracketRight' });
  assert.ok(env.osdHost());
  assert.equal(env.windowListeners.keydown.length, 1);
  assert.equal(env.probe.postAdSyncTimers.length, 2);
  const fade = env.timers.find((t) => t.ms === 2200 && !t.cleared);
  assert.ok(fade);

  env.sandbox.__jimakuContentCleanup();

  assert.equal((env.windowListeners.keydown || []).length, 0);
  assert.equal(env.timers.filter((t) => [3500, 9000].includes(t.ms) && !t.cleared).length, 0);
  assert.equal(fade.cleared, true);
  assert.equal(env.doc.querySelectorAll('#jimaku-osd').length, 0);
  assert.equal(env.liveTimers().length, 0);
  assert.equal(env.probe.liveCcObservations.length, 0);
  // 정리된 뒤에는 단축키가 더 이상 자막을 건드리지 않습니다.
  const event = env.key({ key: ']', code: 'BracketRight' });
  assert.equal(event.defaultPrevented, false);
});

test('cc-sync.js 가 로드되지 않은 환경에서도 content.js 는 오류 없이 동작한다', async () => {
  const sandboxEnv = loadContent({ url: NETFLIX_URL });
  sandboxEnv.sandbox.JimakuCcSync = undefined;
  sandboxEnv.addVideo({ currentTime: 100 });
  await sandboxEnv.probe.loadSubtitle(REC_KO_SRT, null, null, null, 'key-x', '', { language: 'ko' });
  sandboxEnv.captionNodes = [captionNode(sandboxEnv, KO_LINES[2])];
  sandboxEnv.advance(400);
  sandboxEnv.probe.onTimeUpdate();
  assert.equal(sandboxEnv.probe.liveCcObservations.length, 0);
  const event = sandboxEnv.key({ key: 'A', code: 'KeyA', altKey: true, shiftKey: true });
  assert.equal(event.defaultPrevented, true);
  await flush();
  assert.equal(sandboxEnv.probe.subtitleOffset, 0);
});

// ─── 정적 계약: manifest·background ───

test('manifest 와 재주입 경로는 video-state.js, cc-sync.js, content.js 순서로 주입한다', () => {
  const manifest = JSON.parse(fs.readFileSync(path.join(ROOT, 'manifest.json'), 'utf8'));
  const entry = manifest.content_scripts.find((item) => item.matches.includes('<all_urls>'));
  assert.deepEqual(entry.js, ['video-state.js', 'cc-sync.js', 'content.js']);
  for (const filename of ['background.js', 'popup.js']) {
    const source = fs.readFileSync(path.join(ROOT, filename), 'utf8');
    const injections = [...source.matchAll(/files: (\[[^\n]+"content\.js"\])/g)];
    assert.ok(injections.length > 0, filename);
    for (const [, files] of injections) assert.deepEqual(JSON.parse(files), entry.js);
  }
});

function loadBackground(stubs) {
  const source = fs.readFileSync(path.join(ROOT, 'background.js'), 'utf8');
  const slice = (start, end) => source.slice(source.indexOf(start), source.indexOf(end, source.indexOf(start)));
  const sandbox = vm.createContext({
    URL, console: { info() {}, warn() {} },
    setTimeout: (fn) => fn(),
    AbortSignal, RECORDING_CONTROL_TIMEOUT_MS: 1000,
    handleAdStateChanged: async () => ({ ok: true }),
    chrome: { storage: { local: { set: async () => {} } } },
    ...stubs,
  });
  vm.runInContext([
    slice('async function _getActiveSubtitleForTab(', 'function _calculateSubtitleSyncOffset('),
    slice('function _handleRuntimeMessage(', 'const LIVE_TRANSLATION_POLL_MS'),
    slice('function _liveVideoFromUrl(', 'function _normalizeLanguage('),
    slice('const _activeReferenceCcUploads', 'async function _handleAutoLiveTranslation('),
  ].join('\n'), sandbox);
  return (type, message, sender) => new Promise((resolve) => {
    assert.equal(sandbox._handleRuntimeMessage({ target: 'background', type, ...message }, sender, resolve), true);
  });
}

test('배경 서비스는 로컬 조회가 실패하면 Drive 에서 같은 녹음의 한국어 원문을 가져온다', async () => {
  const calls = [];
  const request = loadBackground({
    serverFetch: async (path) => { calls.push(path); throw new Error('offline'); },
    _hydrateGDriveFromBackendIfUnset: async () => ({ gdriveConnected: true, gdriveMetadataUrl: 'metadata' }),
    jimakuGDrive: {
      fetchMetadata: async () => ({
        selected: { url: NETFLIX_URL, files: { ko: 'selected-ko' } },
        newest: { url: NETFLIX_URL, files: { ko: 'newest-ko' } },
      }),
      downloadSubtitle: async (url) => { calls.push(url); return REC_KO_SRT; },
    },
    _collectNetflixSource: async (_tabId, target, preferred) => {
      assert.equal(target, 'ko');
      assert.equal(preferred, 'ko');
      return { sourceLanguage: 'ko', content: 'netflix-ko', format: 'ttml' };
    },
  });
  const response = await request('FETCH_REALTIME_CC_SYNC_DATA', {
    needRecordedKo: true, needReferenceCc: true,
    subtitleMeta: { source: 'local', filename: 'selected.srt', sessionId: 'selected' },
  }, { tab: { id: 1, url: NETFLIX_URL } });
  assert.deepEqual(calls, ['/api/subtitles/ko/selected.srt', 'selected-ko']);
  assert.equal(response.recordedKoContent, REC_KO_SRT);
  assert.equal(response.referenceCcContent, 'netflix-ko');
  assert.equal(response.referenceCcFormat, 'ttml');
});

test('배경 서비스는 TVING CC 조회 실패에도 로컬 한국어 원문을 응답한다', async () => {
  const request = loadBackground({
    serverFetch: async () => ({ ok: true, text: async () => REC_KO_SRT }),
    _collectTvingSource: async (tabId, preferred) => {
      assert.equal(tabId, 2);
      assert.equal(preferred, 'ko');
      throw new Error('track unavailable');
    },
  });
  const response = await request('FETCH_REALTIME_CC_SYNC_DATA', {
    needRecordedKo: true, needReferenceCc: true, subtitleMeta: { filename: 'selected.srt' },
  }, { tab: { id: 2, url: 'https://www.tving.com/player/E004615360' } });
  assert.equal(response.ok, true);
  assert.equal(response.recordedKoContent, REC_KO_SRT);
  assert.equal(response.referenceCcContent, '');
  assert.equal(response.referenceCcError, 'track unavailable');
});

test('광고 종료 뒤 가이드 CC 수집에 실패해도 같은 녹음에서는 한 번만 재시도한다', async () => {
  let collections = 0;
  const state = { isRecording: true, currentTabId: 1, currentSessionId: 'selected', currentUrl: NETFLIX_URL };
  const request = loadBackground({
    state,
    serverFetch: async () => ({ ok: true }),
    _collectNetflixSource: async () => { collections += 1; return { error: 'track unavailable' }; },
  });
  const sender = { tab: { id: 1 } };
  await request('AD_STATE_CHANGED', { transition: 'AD_ENTERED' }, sender);
  await request('AD_STATE_CHANGED', { transition: 'AD_EXITED' }, { tab: { id: 2 } });
  assert.equal(collections, 0);
  await Promise.all([
    request('AD_STATE_CHANGED', { transition: 'AD_EXITED' }, sender),
    request('AD_STATE_CHANGED', { transition: 'AD_EXITED' }, sender),
  ]);
  await flush();
  assert.equal(collections, 6);
  await request('AD_STATE_CHANGED', { transition: 'AD_EXITED' }, sender);
  await flush();
  assert.equal(collections, 6);
});

test('무광고 넷플릭스도 자막 로드 후 CC로 6.5초를 보정하고 수동 조절은 우선한다', async () => {
  for (const manual of [false, true]) {
    const env = loadContent({ url: NETFLIX_URL, storage: { adSkipSyncEnabled: false } });
    const video = env.addVideo({ currentTime: 74.5 });
    await env.probe.loadSubtitle(REC_KO_SRT, null, null, 0, 'key-ko', '', { language: 'ko', sessionId: 'ep1' });
    observeCaptions(env, video, [[2, 74.5], [4, 82.5]]);
    if (manual) env.probe.setSubtitleOffset(1);
    env.advance(12000);
    await env.fireTimer(12000);
    assert.equal(env.probe.subtitleOffset, manual ? 1 : -6.5);
  }
});

test('녹음 시작과 자막 표시가 동일한 본편 시각을 쓴다', async () => {
  const env = loadContent({ url: NETFLIX_URL });
  env.effectiveDelta = -6.5;
  env.addVideo({ currentTime: 10 });
  const result = await sendMessage(env, {type: 'START_VIDEO_FOR_RECORDING', sessionId: 'ep', recorderStartedAtEpochMs: 123});
  assert.equal(result.videoStartTimeSeconds, 3.5);
  assert.equal(result.videoDurationSeconds, 3600);
});

test('소리 대조 중 회차·수동 조절·재생 위치가 바뀌면 늦게 온 보정값을 무시한다', async () => {
  for (const change of ['none', 'manual', 'session', 'seek', 'pause']) {
    const {env, video} = await koEnv({url: NETFLIX_URL});
    function request(message) {
      let result;
      env.probe.handleMessage(message, {}, value => { result = value; });
      return result;
    }
    const snapshot = request({type: 'GET_AUDIO_SYNC_STATE'});
    assert.equal(snapshot.sessionId, 'ep1');
    env.advance(7000);
    video.currentTime += 7;
    if (change === 'manual') env.probe.setSubtitleOffset(2);
    if (change === 'session') await env.probe.loadSubtitle(REC_KO_SRT, null, null, 0, 'other', '', {sessionId:'ep2'});
    if (change === 'seek') video.currentTime += 10;
    if (change === 'pause') video.paused = true;
    const reply = request({type: 'APPLY_AUDIO_SYNC', snapshot, offset: 6.5});
    assert.equal(reply.ok, change === 'none');
    assert.equal(env.probe.subtitleOffset, change === 'none' ? 6.5 : change === 'manual' ? 2 : 0);
  }
});
