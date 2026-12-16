"""실제 대시보드 스크립트를 가짜 응답·시계로 실행한다. 접속이나 영상 파일은 필요 없다."""
import shutil
import subprocess
from pathlib import Path

import pytest

NODE = shutil.which("node")
TEMPLATE = Path(__file__).resolve().parents[1] / "app" / "templates" / "video_dashboard.html"
pytestmark = pytest.mark.skipif(NODE is None, reason="node 가 필요합니다")


HARNESS = r"""
const assert = require('node:assert/strict');
const vm = require('node:vm');
const html = require('node:fs').readFileSync(process.argv[1], 'utf8');
const elements = new Map(), records = new Map(), timers = new Map(), notices = [];
function element() {
  return {
    style: {}, value: '', textContent: '', innerHTML: '', children: [], disabled: false,
    files: [], handlers: {}, classList: { add() {}, remove() {}, toggle() {} },
    setAttribute() {}, removeAttribute() {}, focus() {}, scrollIntoView() {},
    addEventListener(key, fn) { this.handlers[key] = fn; },
    appendChild(child) { this.children.push(child); }
  };
}
function el(id) {
  if (!elements.has(id)) elements.set(id, element());
  return elements.get(id);
}
let serial = 0;
function schedule(fn) { timers.set(++serial, fn); return serial; }
const sandbox = {
  document: { getElementById: el, createElement: element },
  window: { addEventListener() {}, matchMedia: () => ({ matches: true }) },
  localStorage: {
    getItem: key => records.get(key) ?? null, setItem: (key, data) => records.set(key, data),
    removeItem: key => records.delete(key),
  },
  console, AbortSignal, URLSearchParams, setTimeout: schedule, setInterval: schedule,
  clearTimeout: id => timers.delete(id), clearInterval: id => timers.delete(id),
  prompt: () => '작품', confirm: () => true, alert: msg => notices.push(msg)
};
const run = code => vm.runInContext(code, sandbox);
vm.createContext(sandbox);
run(/<script>([\s\S]*?)<\/script>/.exec(html)[1]);
function response(body, status=200) {
  return {ok: status >= 200 && status < 300, status, json: async () => body};
}
function pending() {
  let resolve;
  const promise = new Promise(fn => { resolve = fn; });
  return { promise, resolve };
}
const settle = () => new Promise(resolve => setImmediate(resolve));
el('tgt-lang-select').value = 'ja';
el('src-lang-select').value = 'ko';
"""


def _run(scenario: str) -> None:
    result = subprocess.run(
        [NODE, "-e", HARNESS + "\n(async () => {\n" + scenario + "\n})();", str(TEMPLATE)],
        capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr


def test_경로_탐색_중_연타해도_한번만_접수한다():
    _run(r"""
const locate = pending(), posts = [];
sandbox.fetch = async (url, options) => {
  if (url.startsWith('/api/video/locate')) return locate.promise;
  if (url === '/api/video/from-path') {
    posts.push(JSON.parse(options.body));
    return response({session_id: 'a'});
  }
  return response({status: 'processing'});
};
run("handleFileSelect({name:'영상.mp4', size:1000, type:'video/mp4'})");
const start = el('btn-start').handlers.click;
const first = start(), second = start();
locate.resolve(response({found:true, path:'/movies/영상.mp4'}));
await Promise.all([first, second]);
assert.equal(posts.length, 1);
assert.equal(posts[0].file_path, '/movies/영상.mp4');
assert.equal(el('btn-start').disabled, true);
""")


def test_늦은_이전_응답이_다른_세션_폴링을_멈추지_않는다():
    _run(r"""
const old = pending();
sandbox.fetch = url => url.endsWith('/a') ? old.promise :
  Promise.resolve(response({title:'새 작업', status:'processing'}));
run("startPolling('a'); startPolling('b')");
await settle();
old.resolve(response({}, 404));
await settle();
assert.equal(timers.size, 1);
assert.equal(el('session-title').textContent, '새 작업');
assert.doesNotMatch(el('detail-message').textContent, /찾을 수 없/);
""")


def test_이전_조회가_끝나기_전에는_다음_조회를_예약하지_않는다():
    _run(r"""
const delayed = pending();
sandbox.fetch = () => delayed.promise;
run("startPolling('v')");
assert.equal(timers.size, 0);
delayed.resolve(response({status:'translating'}));
await settle();
assert.equal(timers.size, 1);
""")


def test_미요청_합본은_대기_트랙이_아니다():
    _run(r"""
sandbox.fetch = async () => response({
  status:'done', dual_subtitle:false, subtitles:{
    src:{lang:'ko', exists:true, url:'/ko'}, dual:{exists:false},
    translations:[{lang:'ja', exists:true, url:'/ja'}]
  }
});
run("startPolling('a')");
await settle();
assert.equal(el('subtitle-status-chips').children.length, 2);
assert.equal(el('download-grid').children.length, 2);
assert.equal(timers.size, 0);
""")


def test_프리셋_저장_실패를_성공으로_표시하지_않고_기존_ID를_유지한다():
    _run(r"""
let posted;
sandbox.fetch = async (url, options = {}) => {
  if (options.method === 'POST') {
    posted = JSON.parse(options.body);
    return response({detail:'저장 오류'}, 503);
  }
  return response([{name:'작품', id:'original-id', updatedAt:1}]);
};
await run('loadPresets()');
el('context-input').value = '보존할 자막 힌트';
await el('btn-save-preset').handlers.click();
assert.match(el('preset-sync-status').textContent, /실패|못했/);
assert.equal(posted[0].id, 'original-id');
assert.equal(JSON.parse(records.get('jimaku_hint_presets'))[0].contextHint, '보존할 자막 힌트');
assert.equal(el('btn-save-preset').disabled, false);
assert.ok(notices.every(msg => !msg.includes('Google Drive와')));
""")


def test_완료_파일_정보가_없는_응답도_작업_잠금을_푼다():
    _run(r"""
sandbox.fetch = async () => response({status:'done'});
el('upload-panel').style.pointerEvents = 'none';
run("startPolling('v')");
await settle();
assert.equal(el('upload-panel').style.pointerEvents, 'auto');
assert.equal(timers.size, 0);
""")


def test_Lite에서는_생성만_막고_클라우드_전용과_구버전은_구분한다():
    _run(r"""
el('local-video-path-input').value = '/movie.mp4';
for (const [config, disabled] of [
    [{ai_enabled:false, cloud_only:false}, true],
    [{ai_enabled:false, cloud_only:true, allow_gcp_free_trial_speech:true}, false],
    [{ai_enabled:true, cloud_only:true, allow_gcp_free_trial_speech:false}, true],
    [{ai_enabled:true, cloud_only:false, allow_gcp_free_trial_speech:false}, false],
    [{}, false],
]) {
  sandbox.fetch = async () => response(config);
  await run('loadConfig()');
  assert.equal(el('btn-start').disabled, disabled);
  assert.equal(el('generation-notice').hidden, !disabled);
}
""")


def test_프리셋_삭제가_실패해도_새로고침_후_다시_저장할_수_있다():
    _run(r"""
const writes = [];
sandbox.fetch = async (url, options = {}) => {
  if (options.method !== 'POST') return response([{name:'작품', id:'original', updatedAt:1}]);
  writes.push(JSON.parse(options.body));
  return writes.length === 1 ? response({}, 500) : response({status:'saved'});
};
await run('loadPresets()');
el('preset-select').value = '작품';
await el('btn-delete-preset').handlers.click();
assert.equal(el('btn-retry-preset').hidden, false);
await run('loadPresets()');
assert.equal(el('btn-retry-preset').hidden, false);
await el('btn-retry-preset').handlers.click();
assert.ok(writes[0][0].deletedAt);
assert.deepEqual(writes[1], writes[0]);
assert.equal(el('btn-retry-preset').hidden, true);
assert.doesNotMatch(el('preset-sync-status').textContent, /Google Drive/);
""")


def test_Lite_실패_복원시_파일은_받되_재시도_접수는_하지_않는다():
    _run(r"""
const posts = [];
sandbox.fetch = async (url, options = {}) => {
  if (options.method === 'POST') posts.push(url);
  if (url === '/api/config') return response({ai_enabled:false, cloud_only:false});
  return response({status:'error', subtitles:{src:{lang:'ko', exists:true, url:'/ko'}}});
};
run("startPolling('a')");
await settle();
await run('loadConfig()');
assert.equal(el('download-grid').children.length, 1);
assert.equal(el('btn-resume-session').disabled, true);
await el('btn-resume-session').handlers.click();
assert.equal(posts.length, 0);
""")


def test_진행_중인_세션_복원시_폼을_잠그고_완료시_해제한다():
    _run(r"""
let status = 'translating';
sandbox.fetch = async () => response({status});
el('local-video-path-input').value = '/movie.mp4';
run("startPolling('active-1')");
await settle();
assert.equal(el('upload-panel').inert, true);
assert.equal(el('btn-start').disabled, true);
status = 'done';
await timers.values().next().value();
assert.equal(el('upload-panel').inert, false);
assert.equal(el('btn-start').disabled, false);
""")


def test_설정값_줄바꿈은_토큰_중간을_자르지_않는다():
    css = TEMPLATE.read_text(encoding="utf-8")
    assert ".config-value { text-align: right; overflow-wrap: break-word; min-width: 0; }" in css


def test_같은_영상_후보는_직접_고른_경로만_접수한다():
    _run(r"""
const posts = [];
const paths = ['/one/sample.mp4', '/two/sample.mp4'];
sandbox.fetch = async (url, options) => {
  if (url.startsWith('/api/video/locate')) {
    return response({found:false, reason:'ambiguous', candidates:paths});
  }
  if (url === '/api/video/from-path') {
    posts.push(JSON.parse(options.body));
    return response({session_id:'new'});
  }
  return response({status:'queued'});
};
run("handleFileSelect({name:'sample.mp4', size:512, type:'video/mp4'})");
await settle();
const chooser = el('path-options');
assert.equal(chooser.hidden, false);
assert.equal(el('local-video-path-input').value, '');
assert.equal(posts.length, 0);
chooser.value = paths[1];
chooser.handlers.change();
assert.equal(el('local-video-path-input').value, paths[1]);
chooser.value = '';
chooser.handlers.change();
assert.equal(el('local-video-path-input').value, '');
chooser.value = paths[1];
chooser.handlers.change();
assert.equal(posts.length, 0);
await el('btn-start').handlers.click();
assert.equal(posts.length, 1);
assert.equal(posts[0].file_path, paths[1]);
""")


def test_지운_로그는_다음_폴링이나_링버퍼_회전_뒤에도_되살리지_않는다():
    _run(r"""
let status = 'processing', entries = ['첫째', '둘째', '셋째'];
sandbox.fetch = async () => response({status, live_logs:entries.map(detail => ({detail, type:'info'}))});
run("startPolling('test')");
await settle();
assert.equal(el('log-count').textContent, '3');
el('btn-clear-log').handlers.click();
assert.equal(el('log-count').textContent, '0');
status = 'stt_processing';
await [...timers.values()].pop()();
assert.equal(el('log-count').textContent, '0');
entries = ['둘째', '셋째', '넷째'];
await [...timers.values()].pop()();
assert.equal(el('log-count').textContent, '1');
el('log-filter').value = 'issues';
el('log-filter').handlers.change();
assert.equal(el('log-count').textContent, '0');
""")


def test_접수_실패시_입력_유지_중복_재전송_없이_화면에서_복구한다():
    _run(r"""
let posts = 0;
sandbox.fetch = async () => { posts++; return response({detail:'경로를 확인하세요'}, 422); };
el('local-video-path-input').value = '/a.mp4';
await el('btn-start').handlers.click();
assert.equal(el('btn-start').disabled, false);
assert.equal(posts, 1);
assert.equal(notices.length, 0);
assert.equal(el('local-video-path-input').value, '/a.mp4');
assert.match(el('upload-feedback').textContent, /경로를 확인하세요/);
""")


def test_완료_작업을_다른_영상으로_잘못_재접수하지_않도록_표기한다():
    _run(r"""
sandbox.fetch = async () => response({status:'done'});
el('local-video-path-input').value = '/a.mp4';
run("startPolling('done')");
await settle();
assert.equal(el('btn-start').innerHTML, '자막 만들기 시작');
assert.equal(el('progress-percent').textContent, '100%');
""")


def test_전송_중단시_파일을_남기고_자동_재접수하지_않는다():
    _run(r"""
let sends = 0;
sandbox.fetch = async () => response({found:false});
sandbox.FormData = class { append() {} };
sandbox.XMLHttpRequest = class {
  constructor() { this.upload = {}; }
  open() {}
  send() { sends++; this.onabort(); }
};
run("handleFileSelect({name:'test.mp4', size:512, type:'video/mp4'})");
await el('btn-start').handlers.click();
assert.equal(sends, 1);
assert.equal(el('btn-start').disabled, false);
assert.equal(run('selectedFile.name'), 'test.mp4');
assert.match(el('upload-feedback').textContent, /전송이 중단/);
assert.equal(el('upload-panel').inert, false);
""")
