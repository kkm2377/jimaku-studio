const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

function loadApiBase() {
  const source = fs.readFileSync(path.join(__dirname, '..', 'api-base.js'), 'utf8');
  // 공유 헬퍼가 의존하는 표준 전역 객체를 테스트 샌드박스에 주입합니다.
  const sandbox = { URL, AbortController, setTimeout, clearTimeout };
  vm.createContext(sandbox);
  vm.runInContext(`${source}; this.JimakuApiBase;`, sandbox);
  const api = vm.runInContext('JimakuApiBase;', sandbox);
  assert.ok(api);
  return api;
}

function readExtensionFile(name) {
  return fs.readFileSync(path.join(__dirname, '..', name), 'utf8');
}

test('저장된 서버 주소는 항상 그대로 사용합니다', async () => {
  const { createServerBaseResolver } = loadApiBase();
  const resolver = createServerBaseResolver({
    readStoredServerBase: async () => 'jimaku.local:8000/',
    fetchImpl: async () => { throw new Error('호출되면 안 됩니다'); },
  });
  assert.equal(await resolver.resolve(), 'http://jimaku.local:8000');
});

test('jimaku.local 실패 시 localhost 로 순차 폴백합니다', async () => {
  const { createServerBaseResolver } = loadApiBase();
  const seen = [];
  const resolver = createServerBaseResolver({
    readStoredServerBase: async () => '',
    fetchImpl: async (url) => {
      seen.push(url);
      if (url.startsWith('http://jimaku.local:8000')) {
        throw new TypeError('fetch failed');
      }
      return { ok: true, json: async () => ({ service: 'jimaku', status: 'healthy' }) };
    },
  });
  assert.equal(await resolver.resolve(), 'http://localhost:8000');
  assert.deepEqual(seen, [
    'http://jimaku.local:8000/health',
    'http://localhost:8000/health',
  ]);
});

test('다른 서비스의 응답은 Jimaku 서버로 인정하지 않습니다', async () => {
  const { createServerBaseResolver } = loadApiBase();
  const resolver = createServerBaseResolver({
    readStoredServerBase: async () => '',
    fetchImpl: async () => ({ ok: true, json: async () => ({ status: 'healthy' }) }),
  });
  await assert.rejects(resolver.resolve(), /지마쿠 서버에 연결할 수 없습니다/);
});

test('서버 주소 입력값을 안전하게 정규화합니다', () => {
  const { normalizeServerBase } = loadApiBase();
  assert.equal(normalizeServerBase('  jimaku.local:8000/ '), 'http://jimaku.local:8000');
  assert.equal(normalizeServerBase('javascript:alert(1)'), '');
  assert.equal(normalizeServerBase(''), '');
});

test('동시에 여러 요청이 와도 헬스체크는 한 번만 합니다', async () => {
  const { createServerBaseResolver } = loadApiBase();
  let probeCount = 0;
  const resolver = createServerBaseResolver({
    readStoredServerBase: async () => '',
    fetchImpl: async () => {
      probeCount += 1;
      await new Promise((resolve) => setTimeout(resolve, 5));
      return { ok: true, json: async () => ({ service: 'jimaku', status: 'healthy' }) };
    },
  });
  const bases = await Promise.all([resolver.resolve(), resolver.resolve(), resolver.resolve()]);
  assert.deepEqual(bases, [
    'http://jimaku.local:8000',
    'http://jimaku.local:8000',
    'http://jimaku.local:8000',
  ]);
  assert.equal(probeCount, 1);
});

test('진행 중인 탐색 중 무효화해도 탐색이 두 번 돌지 않습니다', async () => {
  const { createServerBaseResolver } = loadApiBase();
  let probeCount = 0;
  const resolver = createServerBaseResolver({
    readStoredServerBase: async () => '',
    fetchImpl: async () => {
      probeCount += 1;
      await new Promise((resolve) => setTimeout(resolve, 5));
      return { ok: true, json: async () => ({ service: 'jimaku', status: 'healthy' }) };
    },
  });
  const pending = resolver.resolve();
  resolver.invalidate();
  assert.equal(await pending, 'http://jimaku.local:8000');
  assert.equal(await resolver.resolve(), 'http://jimaku.local:8000');
  assert.equal(probeCount, 1);
});

test('주소가 바뀐 뒤에는 캐시를 버리고 다시 확인합니다', async () => {
  const { createServerBaseResolver } = loadApiBase();
  const seen = [];
  const resolver = createServerBaseResolver({
    readStoredServerBase: async () => '',
    fetchImpl: async (url) => {
      seen.push(url);
      if (url.startsWith('http://jimaku.local:8000')) {
        throw new TypeError('fetch failed');
      }
      return { ok: true, json: async () => ({ service: 'jimaku', status: 'healthy' }) };
    },
  });
  assert.equal(await resolver.resolve(), 'http://localhost:8000');
  resolver.invalidate();
  assert.equal(await resolver.resolve(), 'http://localhost:8000');
  assert.equal(seen.length, 4);
});

test('팝업은 공유 해석기를 선언한 변수만 씁니다', () => {
  const popupSource = readExtensionFile('popup.js');
  assert.match(popupSource, /let popupServerBaseListenerInstalled = false;/);
  assert.doesNotMatch(
    popupSource,
    /popupServerUrlListenerInstalled/,
    '선언하지 않은 변수를 쓰면 전역 오염이 됩니다',
  );
  const declared = popupSource.match(/let (popupServer\w*Listener\w*) =/g) || [];
  const used = popupSource.match(/popupServer\w*Listener\w*/g) || [];
  for (const name of new Set(used)) {
    assert.ok(
      declared.some((entry) => entry.includes(name)),
      `${name} 는 선언이 필요합니다`,
    );
  }
});

test('공유 해석기가 팝업과 서비스 워커보다 먼저 로드됩니다', () => {
  const html = readExtensionFile('popup.html');
  const apiBaseAt = html.indexOf('src="api-base.js"');
  const popupAt = html.indexOf('src="popup.js');
  assert.ok(apiBaseAt > 0 && popupAt > 0);
  assert.ok(apiBaseAt < popupAt, 'popup.js 가 먼저 실행되면 공유 해석기가 없습니다');
  const background = readExtensionFile('background.js');
  assert.ok(
    background.includes('importScripts("api-base.js"'),
    '서비스 워커도 같은 해석기를 써야 주소가 어긋나지 않습니다',
  );
});
