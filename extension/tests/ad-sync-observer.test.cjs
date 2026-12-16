// 광고 뒤 싱크: 광고 표시가 바뀌는 순간을 바로 잡는 감시자와 싱크 기록 테스트.
// content.js 에서 광고 관련 함수만 잘라 가짜 DOM 이 있는 vm 에서 실제로 실행합니다.
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const ROOT = path.join(__dirname, "..");
const videoStateSource = fs.readFileSync(path.join(ROOT, "video-state.js"), "utf8");
const contentSource = fs.readFileSync(path.join(ROOT, "content.js"), "utf8");

function slice(startMarker, endMarker) {
  const start = contentSource.indexOf(startMarker);
  assert.ok(start >= 0, `시작 표식을 찾지 못했습니다: ${startMarker}`);
  const end = contentSource.indexOf(endMarker, start);
  assert.ok(end > start, `끝 표식을 찾지 못했습니다: ${endMarker}`);
  return contentSource.slice(start, end);
}

const OBSERVE_BLOCK = slice("function _isElementVisiblyRendered(el) {", "// ─── 메시지 핸들러 ───");
const OBSERVER_BLOCK = slice("// 광고 표시가 DOM 에 들어오거나", "\n_startAdUiObserver();\n");
const POLL_BLOCK = slice("function _pollAdState() {", "const _adStatePollTimer = setInterval(_pollAdState, 1000);");

const PRELUDE = `
let adSkipSyncEnabled = true;
const adTimelineTracker = globalThis.JimakuVideoState.createAdTimelineTracker();
let lastAdPlaybackState = { isAdPlaying: false, transition: "NONE", reason: "content_playing",
  effectiveContentTimeSeconds: 0, skippedAdCount: 0, skippedAdDurationSeconds: 0, stitchedAdOffsetSeconds: 0 };
let _lastAdDomScanMs = 0;
let _cachedAdUiScan = { hasAdUiElement: false, adBadgeText: "", mainVideoPausedWithSecondaryPlaying: false };
const AD_DOM_SCAN_TTL_MS = 450;
let _adUiTransitionHint = null;
let _adUiPresent = false;
let _adUiObserver = null;
let _adUiRescanTimers = [];
const AD_UI_RESCAN_DELAYS_MS = [60, 150, 300, 500];
const AD_SYNC_TRACE_STORAGE_KEY = "adSyncTrace";
const AD_SYNC_TRACE_LIMIT = 40;
let _adSyncTrace = [];
let videoEl = null;
let subtitles = [];
let overlayEl = null;
let prevFadeTimer = null, prevClearTimer = null, currClearTimer = null;
let currTextEl = null, prevTextEl = null;
let currentSubIndex = -1, currentDualSubIndex = -1;
function _stopIfOrphaned() { return false; }
function pickPlaybackVideo() { return __env.video; }
function _findMainVideo() { return __env.video; }
function _rearmVideoEndAfterAd() {}
function syncTrackedVideo() {}
function showToast() {}
function _clearPrevLine() {}
`;

const EXPORTS = `
({
  onMutation: _onAdUiMutation,
  poll: _pollAdState,
  observe: _observeAdPlaybackState,
  start: _startAdUiObserver,
  stop: _stopAdUiObserver,
  state: () => lastAdPlaybackState,
  hint: () => _adUiTransitionHint,
  trace: () => _adSyncTrace,
  observer: () => _adUiObserver,
  setEnabled: (value) => { adSkipSyncEnabled = value; },
})
`;

function makeEnv({ url = "https://www.netflix.com/watch/81234567" } = {}) {
  const clock = { now: 100000 };
  const video = { currentTime: 600, duration: 3600, paused: false, ended: false };
  const adEl = {
    nodeType: 1,
    isConnected: true,
    textContent: "광고 1/1 · 0:30",
    matches: () => true,
    querySelector: () => null,
    getBoundingClientRect: () => ({ width: 120, height: 24 }),
  };
  const plainEl = { nodeType: 1, matches: () => false, querySelector: () => null };
  const env = { video, adEl, plainEl, adInDom: false, documentQueries: 0 };
  const sent = [];
  const stored = [];
  const timers = [];
  const observers = [];

  class FakeDate extends Date {
    constructor(...args) { super(...(args.length ? args : [clock.now])); }
    static now() { return clock.now; }
  }
  class FakeMutationObserver {
    constructor(callback) { this.callback = callback; this.observed = null; this.disconnected = false; observers.push(this); }
    observe(target, options) { this.observed = { target, options }; }
    disconnect() { this.disconnected = true; }
  }

  const documentElement = {};
  const context = {
    __env: env,
    Date: FakeDate,
    URL,
    MutationObserver: FakeMutationObserver,
    console: { info() {}, log() {}, warn() {}, error() {} },
    location: { href: url, hostname: new URL(url).hostname },
    window: { getComputedStyle: () => ({ display: "block", visibility: "visible", opacity: "1" }) },
    document: {
      documentElement,
      visibilityState: "visible",
      querySelector(selector) {
        env.documentQueries += 1;
        if (selector === '[data-uia="timeline-knob"][role="slider"]') return env.movieSlider || null;
        return env.adInDom && selector.includes("ads-info-container") ? adEl : null;
      },
      querySelectorAll(selector) {
        if (selector === "video") return [video];
        return env.adInDom && selector === '[data-uia="ads-info-container"]' ? [adEl] : [];
      },
    },
    chrome: {
      runtime: { sendMessage: (message) => { sent.push(message); return Promise.resolve(); } },
      storage: { local: { set: (items) => { stored.push(items); } } },
    },
    setTimeout: (fn, ms) => { timers.push({ fn, ms, cleared: false }); return timers.length; },
    clearTimeout: (id) => { if (timers[id - 1]) timers[id - 1].cleared = true; },
  };
  context.globalThis = context;
  vm.createContext(context);
  vm.runInContext(videoStateSource, context);
  const api = vm.runInContext(`${PRELUDE}\n${OBSERVE_BLOCK}\n${OBSERVER_BLOCK}\n${POLL_BLOCK}\n${EXPORTS}`, context);
  const setVisibility = (value) => { context.document.visibilityState = value; };
  return { api, env, clock, video, adEl, plainEl, sent, stored, timers, observers, documentElement, setVisibility };
}

function showAd(ctx) {
  ctx.env.adInDom = true;
  ctx.api.onMutation([{ addedNodes: [ctx.adEl], removedNodes: [] }]);
}

function hideAd(ctx) {
  ctx.env.adInDom = false;
  ctx.api.onMutation([{ addedNodes: [], removedNodes: [ctx.adEl] }]);
}

test("광고 표시가 나타난 순간 바로 광고 진입을 알린다(1초 주기를 기다리지 않는다)", () => {
  const ctx = makeEnv();
  ctx.api.observe(null, true); // 본편 600초 재생 중

  ctx.clock.now = 100400;
  ctx.video.currentTime = 600.4;
  showAd(ctx);

  assert.equal(ctx.api.state().isAdPlaying, true);
  const entered = ctx.sent.filter((m) => m.type === "AD_STATE_CHANGED");
  assert.equal(entered.length, 1);
  assert.equal(entered[0].transition, "AD_ENTERED");
  assert.deepEqual(
    { ...ctx.api.hint() },
    { present: true, rawTimeSeconds: 600.4, durationSeconds: 3600, atMs: 100400 },
  );
});

test("넷플릭스에서 광고 30초가 같은 타임라인에 흐르면 광고 뒤 자막 시각에서 30초를 뺀다", () => {
  const ctx = makeEnv();
  ctx.api.observe(null, true);

  ctx.clock.now = 100400;
  ctx.video.currentTime = 600.4;
  showAd(ctx);

  // 광고 30초 동안 영상 길이는 그대로이고 영상 시각만 흐른다.
  ctx.clock.now = 115000;
  ctx.video.currentTime = 615;
  ctx.api.observe(null, true);

  ctx.clock.now = 130400;
  ctx.video.currentTime = 630.4;
  hideAd(ctx);

  const state = ctx.api.state();
  assert.equal(state.transition, "AD_EXITED");
  assert.equal(state.stitchedAdOffsetSeconds, 30);
  assert.equal(state.effectiveContentTimeSeconds, 600.4);
  const exited = ctx.sent.filter((m) => m.transition === "AD_EXITED");
  assert.equal(exited.length, 1);

  // 이후 본편도 30초를 뺀 시각으로 본다.
  ctx.clock.now = 140400;
  ctx.video.currentTime = 640.4;
  assert.equal(ctx.api.observe(null, false).effectiveContentTimeSeconds, 610.4);
});

test("광고 전환마다 싱크 기록을 남기고 주소나 제목은 넣지 않는다", () => {
  const ctx = makeEnv();
  ctx.api.observe(null, true);
  ctx.clock.now = 100400;
  ctx.video.currentTime = 600.4;
  showAd(ctx);
  ctx.clock.now = 130400;
  ctx.video.currentTime = 630.4;
  hideAd(ctx);

  const trace = ctx.api.trace();
  assert.equal(trace.length, 2);
  assert.equal(trace[0].transition, "AD_ENTERED");
  assert.equal(trace[1].transition, "AD_EXITED");
  assert.equal(trace[1].adBreak.source, "advance");
  assert.equal(trace[1].adBreak.appliedSeconds, 30);
  assert.equal(trace[1].adBreak.usedEntryHint, true);
  assert.equal(trace[1].adBreak.usedExitHint, true);

  const saved = ctx.stored.at(-1).adSyncTrace;
  assert.equal(saved.host, "www.netflix.com");
  assert.equal(saved.entries.length, 2);
  const text = JSON.stringify(saved);
  assert.equal(text.includes("watch"), false);
  assert.equal(text.includes("81234567"), false);
});

test("광고와 무관한 DOM 변화에는 문서를 다시 훑지 않는다", () => {
  const ctx = makeEnv();
  ctx.api.observe(null, true);
  const before = ctx.env.documentQueries;
  ctx.api.onMutation([{ addedNodes: [ctx.plainEl, { nodeType: 3 }], removedNodes: [ctx.plainEl] }]);
  assert.equal(ctx.env.documentQueries, before);
  assert.equal(ctx.api.hint(), null);
  assert.equal(ctx.sent.length, 0);
});

test("광고 중 일시정지 설정을 끄면 감시자가 아무것도 하지 않는다", () => {
  const ctx = makeEnv();
  ctx.api.observe(null, true);
  ctx.api.setEnabled(false);
  showAd(ctx);
  assert.equal(ctx.api.hint(), null);
  assert.equal(ctx.sent.length, 0);
});

test("표시가 서서히 나타나 첫 확인에서 안 보이면 잠깐 동안 다시 확인한다", () => {
  const ctx = makeEnv();
  ctx.api.observe(null, true);

  // DOM 에는 들어왔지만 아직 크기가 0 이라 보이지 않는다.
  ctx.adEl.getBoundingClientRect = () => ({ width: 0, height: 0 });
  ctx.clock.now = 100400;
  ctx.video.currentTime = 600.4;
  showAd(ctx);
  assert.equal(ctx.api.state().isAdPlaying, false);
  const pending = ctx.timers.filter((t) => !t.cleared);
  assert.deepEqual(pending.map((t) => t.ms), [60, 150, 300, 500]);

  // 60ms 뒤에는 보인다. 광고 시작 시각은 표시가 DOM 에 들어온 순간(600.4)으로 잡는다.
  ctx.adEl.getBoundingClientRect = () => ({ width: 120, height: 24 });
  ctx.clock.now = 100460;
  ctx.video.currentTime = 600.46;
  pending[0].fn();
  assert.equal(ctx.api.state().isAdPlaying, true);

  ctx.clock.now = 130400;
  ctx.video.currentTime = 630.4;
  hideAd(ctx);
  assert.equal(ctx.api.state().stitchedAdOffsetSeconds, 30);
});

test("감시자는 광고형 서비스에서만 붙고 정리하면 끊는다", () => {
  const netflix = makeEnv();
  netflix.api.start();
  assert.equal(netflix.observers.length, 1);
  assert.equal(netflix.observers[0].observed.target, netflix.documentElement);
  assert.deepEqual({ ...netflix.observers[0].observed.options }, { childList: true, subtree: true });
  netflix.api.stop();
  assert.equal(netflix.observers[0].disconnected, true);
  assert.equal(netflix.api.observer(), null);

  const other = makeEnv({ url: "https://www.youtube.com/watch?v=abc" });
  other.api.start();
  assert.equal(other.observers.length, 0);
});

test("탭이 가려져 있어도 1초 주기 확인으로 광고를 잡는다(다른 탭을 보며 녹음하는 경우)", () => {
  const ctx = makeEnv();
  ctx.api.observe(null, true);
  ctx.setVisibility("hidden");

  // 감시자가 놓친 경우를 가정해 DOM 변화 알림 없이 광고 표시만 켠다.
  ctx.env.adInDom = true;
  ctx.clock.now = 101000;
  ctx.video.currentTime = 601;
  ctx.api.poll();

  assert.equal(ctx.api.state().isAdPlaying, true);
  assert.equal(ctx.sent.filter((m) => m.transition === "AD_ENTERED").length, 1);
});

test("넷플릭스 탐색 막대의 밀리초를 읽고 컨트롤이 숨겨져도 본편 시각을 이어 간다", () => {
  const ctx = makeEnv();
  const attrs = { "aria-valuemax": "6667243", "aria-valuenow": "1044346" };
  ctx.env.movieSlider = { getAttribute: (key) => attrs[key] ?? null };
  Object.assign(ctx.video, { currentTime: 1044.346, duration: 6667.243 });
  ctx.api.observe(null, true);
  ctx.clock.now += 500;
  Object.assign(ctx.video, { currentTime: 0.011, duration: 898.689 });
  showAd(ctx);
  ctx.env.movieSlider = null;
  ctx.clock.now += 16000;
  ctx.video.currentTime = 15.970;
  hideAd(ctx);
  const exited = ctx.api.state();
  assert.equal(exited.transition, "AD_EXITED");
  assert.equal(exited.adBreak.source, "player");
  assert.equal(exited.adBreak.entryMovieSeconds, 1044.346);
  assert.equal(exited.effectiveContentTimeSeconds, 1044.346);
  ctx.clock.now += 350;
  Object.assign(ctx.video, { currentTime: 1044.6, duration: 6667.243 });
  assert.equal(ctx.api.observe(null, true).effectiveContentTimeSeconds, 1044.6);
});
