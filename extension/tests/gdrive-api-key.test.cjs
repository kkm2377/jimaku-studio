const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const SOURCE = fs.readFileSync(path.join(__dirname, '..', 'gdrive.js'), 'utf8');

/**
 * gdrive.js 를 로드하면서 chrome.storage.local 을 원하는 값으로 주입합니다.
 * 실제로 저장하는 코드가 있는지, 주입한 값이 쓰이는지 함께 봅니다.
 */
function loadWithStorage(stored, options = {}) {
  const reads = [];
  const writes = [];
  const warnings = [];
  const sandbox = {
    URL,
    console: {
      log: () => {},
      warn: (message) => { warnings.push(String(message)); },
      error: () => {},
    },
    fetch: async () => ({ ok: true, json: async () => ({ files: [] }) }),
    chrome: {
      storage: {
        local: {
          get(key, callback) {
            reads.push(key);
            callback(stored);
          },
          set(value, callback) {
            writes.push(value);
            if (callback) callback();
          },
        },
      },
    },
  };
  if (options.noChrome) delete sandbox.chrome;
  vm.createContext(sandbox);
  vm.runInContext(SOURCE, sandbox);
  return {
    resolveKey: () => vm.runInContext('_gdriveApiKey()', sandbox),
    embedded: vm.runInContext('_EMBEDDED_GDRIVE_API_KEY', sandbox),
    reads,
    writes,
    warnings,
  };
}

test('저장된 값이 없으면 내장 키를 비워 두고 설정 안내를 알립니다', async () => {
  const env = loadWithStorage({});
  assert.equal(env.embedded, '', '오픈소스 배포본에는 개인 API 키를 내장하지 않아야 합니다');
  assert.equal(await env.resolveKey(), '');
  assert.equal(env.warnings.length, 1, '키가 비어 있으면 콘솔에 한 번 알려야 합니다');
});

test('주입한 키가 있으면 그 값을 씁니다', async () => {
  const env = loadWithStorage({ gdriveApiKey: 'injected-key' });
  assert.equal(await env.resolveKey(), 'injected-key');
  assert.equal(env.warnings.length, 0, '직접 정한 키에는 경고를 붙이지 않습니다');
});

test('확장은 키를 저장하지 않습니다', async () => {
  const env = loadWithStorage({});
  await env.resolveKey();
  assert.deepEqual(env.writes, [], '키를 새로 저장하는 코드가 있으면 안 됩니다');
});

test('키 조회는 한 번만 하고 이후에는 재사용합니다', async () => {
  const env = loadWithStorage({ gdriveApiKey: 'injected-key' });
  await env.resolveKey();
  await env.resolveKey();
  assert.equal(env.reads.length, 1, 'Drive 목록을 볼 때마다 저장을 다시 읽지 않아야 합니다');
});

test('chrome 이 없는 환경에서도 내장 키로 동작합니다', async () => {
  const env = loadWithStorage({}, { noChrome: true });
  assert.equal(await env.resolveKey(), env.embedded);
});

test('Drive 목록 요청에는 조회한 키가 들어갑니다', async () => {
  const seen = [];
  const sandbox = {
    URL,
    console: { log: () => {}, warn: () => {}, error: () => {} },
    fetch: async (url) => { seen.push(url); return { ok: true, json: async () => ({ files: [] }) }; },
    chrome: { storage: { local: { get: (_k, cb) => cb({ gdriveApiKey: 'injected-key' }) } } },
  };
  vm.createContext(sandbox);
  vm.runInContext(SOURCE, sandbox);
  const gdrive = vm.runInContext('jimakuGDrive', sandbox);
  await gdrive.findFileInFolder('folder-id', 'metadata.json');
  assert.equal(seen.length, 1);
  assert.match(seen[0], /key=injected-key/);
  assert.doesNotMatch(seen[0], /AIza/);
});

test('Drive 폴더 파일 목록 조회는 nextPageToken이 없을 때까지 모든 페이지를 순회합니다', async () => {
  const seenUrls = [];
  const pages = [
    {
      files: [{ id: 'f1', name: 'ep1.srt' }],
      nextPageToken: 'token-page-2',
    },
    {
      files: [{ id: 'f2', name: 'ep2.srt' }],
      nextPageToken: '',
    },
  ];
  const sandbox = {
    URL,
    Set,
    Array,
    encodeURIComponent,
    console: { log: () => {}, warn: () => {}, error: () => {} },
    fetch: async (url) => {
      seenUrls.push(url);
      const body = pages.shift() || { files: [] };
      return { ok: true, json: async () => body };
    },
    chrome: { storage: { local: { get: (_k, cb) => cb({ gdriveApiKey: 'injected-key' }) } } },
  };
  vm.createContext(sandbox);
  vm.runInContext(SOURCE, sandbox);
  const gdrive = vm.runInContext('jimakuGDrive', sandbox);
  const files = await gdrive._listFilesInFolder('sub-folder-id');
  assert.equal(files.length, 2);
  assert.deepEqual(Array.from(files, (f) => f.id), ['f1', 'f2']);
  assert.equal(seenUrls.length, 2);
  assert.match(seenUrls[0], /fields=nextPageToken,files/);
  assert.doesNotMatch(seenUrls[0], /pageToken=/);
  assert.match(seenUrls[1], /pageToken=token-page-2/);
});
