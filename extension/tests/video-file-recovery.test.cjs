const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');

const script = fs.readFileSync(path.join(__dirname, '../video-file.js'), 'utf8');

function popup({ config = {}, accepted = { session_id: 'v1' }, job = {}, noStorage = false } = {}) {
  const nodes = new Map();
  const calls = [];
  const writes = [];
  function el(id) {
    if (!nodes.has(id)) nodes.set(id, {
      hidden: false, disabled: false, value: '', files: [], open: true, handlers: {}, children: [],
      addEventListener(event, cb) { this.handlers[event] = cb; },
      replaceChildren() { this.children = []; },
      append(item) { this.children.push(item); },
      reset() {}, focus() {},
    });
    return nodes.get(id);
  }
  const sandbox = {
    document: { getElementById: el, createElement: () => ({}) },
    getApiBase: async () => 'http://test',
    chrome: { storage: { local: {
      get: async () => ({}),
      remove: async () => {},
      set: async record => {
        if (noStorage) throw new Error('저장 공간 부족');
        writes.push(record);
      },
    } } },
    STATUS_TEXT_MAP: {}, SELECTIVE_LANGUAGE_LABELS: {ko:'한국어',ja:'일본어'},
    FETCH_TIMEOUT_MS: 8000, AbortSignal, URLSearchParams,
    setTimeout() {}, clearTimeout() {},
    fetch: async (url, options) => {
      calls.push({url, options});
      const response = url.endsWith('/config') ? config : url.endsWith('/from-path') ? accepted : job;
      return {ok:true, status:200, json:async () => response};
    },
  };
  vm.runInNewContext(script, sandbox);
  el('videoPath').value = '/영화.mp4';
  el('fileSource').value = 'ko';
  el('fileTarget').value = 'ja';
  const submit = () => el('videoFileForm').handlers.submit({preventDefault() {}});
  return { submit, calls, writes, el };
}

test('Lite에서 파일 작업을 접수하지 않는다', async () => {
  const { submit, calls, writes, el } = popup({config:{ai_enabled:false, cloud_only:false}});
  await submit();
  assert.equal(calls.length, 1);
  assert.equal(writes.length, 0);
  assert.match(el('fileJobStatus').textContent, /비활성/);
});

test('작업 번호 누락 시 undefined를 저장하거나 조회하지 않는다', async () => {
  const { submit, calls, writes, el } = popup({accepted:{}});
  await submit();
  assert.equal(calls.length, 2);
  assert.equal(writes.length, 0);
  assert.match(el('fileJobStatus').textContent, /작업 번호/);
  assert.equal(el('startFileJob').disabled, false);
});

test('등록 후 브라우저 저장 실패 시 재접수 없이 현재 창에서 결과를 받는다', async () => {
  const { submit, calls, el } = popup({
    noStorage:true,
    job:{status:'done', subtitles:{src:{exists:true,lang:'ko'}}},
  });
  await submit();
  assert.equal(calls.filter(c => c.options.method === 'POST').length, 1);
  assert.ok(calls.some(c => c.url.endsWith('/status/v1')));
  assert.equal(el('fileJobResults').children.length, 1);
  assert.match(el('fileJobStatus').textContent, /저장하지 못|저장 실패/);
});

test('오류 중단 시 이미 생성한 SRT만 내려받을 수 있다', async () => {
  const { submit, el } = popup({
    job:{status:'error', detail:'중단', subtitles:{src:{lang:'ko',exists:true}, translations:[{lang:'ja',exists:false}]}},
  });
  await submit();
  assert.equal(el('fileJobResults').children.length, 1);
  assert.equal(el('fileJobResults').children[0].href, 'http://test/api/subtitles/download/v1?language=ko');
});
