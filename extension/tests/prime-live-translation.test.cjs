const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

function readExtensionFile(name) {
  return fs.readFileSync(path.join(__dirname, '..', name), 'utf8');
}

function extractFunction(source, name) {
  const match = new RegExp(`(?:async )?function ${name}\\(`).exec(source);
  assert.ok(match, name);
  // 시그니처의 괄호를 먼저 닫고(기본값 객체가 있어도 안전) 본문 중괄호를 찾습니다.
  let index = match.index + match[0].length;
  let parens = 1;
  while (parens > 0) {
    if (source[index] === '(') parens += 1;
    if (source[index] === ')') parens -= 1;
    index += 1;
  }
  const start = source.indexOf('{', index);
  let depth = 0;
  for (let cursor = start; cursor < source.length; cursor += 1) {
    if (source[cursor] === '{') depth += 1;
    if (source[cursor] === '}') {
      depth -= 1;
      if (depth === 0) return source.slice(match.index, cursor + 1);
    }
  }
  throw new Error(name);
}

function loadPrimeBridge({ response, subtitleResponse, fetchImpl } = {}) {
  const posted = [];
  const listeners = {};
  const calls = [];
  const metadataResponse = {
    marker: 'prime-metadata-response',
    clone: () => ({ json: async () => response }),
  };
  const sandbox = {
    URL,
    AbortController,
    setTimeout,
    clearTimeout,
    console: { info: () => {}, warn: () => {}, error: () => {} },
    location: {
      href: 'https://www.primevideo.com/detail/0N0UIDC97RNB00NAZRMYK66CO1',
      origin: 'https://www.primevideo.com',
      pathname: '/detail/0N0UIDC97RNB00NAZRMYK66CO1',
    },
  };
  sandbox.window = sandbox;
  sandbox.fetch = fetchImpl || (async (url, init) => {
    calls.push(String(url));
    if (String(url).includes('/GetVodPlaybackResources')) return metadataResponse;
    if (subtitleResponse) return subtitleResponse(url, init);
    throw new Error(`unexpected fetch: ${url}`);
  });
  sandbox.postMessage = (message, origin) => {
    posted.push({ message, origin });
  };
  sandbox.addEventListener = (type, listener) => {
    listeners[type] = listener;
  };
  function FakeXHR() {}
  FakeXHR.prototype.open = function () {};
  FakeXHR.prototype.send = function () {};
  FakeXHR.prototype.addEventListener = function () {};
  sandbox.XMLHttpRequest = FakeXHR;
  vm.createContext(sandbox);
  vm.runInContext(readExtensionFile('prime-subtitles.js'), sandbox);
  return {
    sandbox, posted, listeners, calls,
    fetch: (url) => vm.runInContext(`fetch(${JSON.stringify(url)})`, sandbox),
    sendMessage: (data) => listeners.message({
      source: vm.runInContext('window', sandbox),
      origin: sandbox.location.origin,
      data,
    }),
  };
}

const PRIME_RESPONSE = {
  timedTextUrls: {
    result: {
      subtitleUrls: [
        {
          languageCode: 'ja-JP',
          languageDisplayName: '日本語',
          type: 'Subtitle',
          subtype: 'Dialog',
          format: 'TTMLv2',
          url: 'https://example.test/subtitles/ja.ttml?signature=test',
        },
        {
          languageCode: 'en',
          type: 'ForcedNarrative',
          subtype: 'Forced',
          format: 'DFXP',
          url: 'https://example.test/subtitles/en-forced.dfxp',
        },
      ],
      forcedNarrativeUrls: [
        {
          languageCode: 'fr',
          type: 'ForcedNarrative',
          format: 'TTMLv2',
          url: 'https://example.test/subtitles/fr-forced.ttml',
        },
      ],
    },
  },
};

test('프라임 재생 응답에서 timed-text 자막만 수집합니다', async () => {
  const env = loadPrimeBridge({ response: PRIME_RESPONSE });
  const original = await env.fetch('https://atv-ps-fe.primevideo.com/playback/prs/GetVodPlaybackResources?titleId=TITLE1');
  assert.equal(original.marker, 'prime-metadata-response');
  assert.equal(typeof original.clone, 'function');
  await new Promise((resolve) => setTimeout(resolve, 10));

  const tracks = env.posted.filter((item) => item.message.type === 'TRACKS');
  assert.equal(tracks.length, 1);
  assert.equal(tracks[0].origin, 'https://www.primevideo.com');
  assert.equal(tracks[0].message.payload.videoId, '0N0UIDC97RNB00NAZRMYK66CO1');
  assert.equal(tracks[0].message.payload.resourceTitleId, 'TITLE1');
  const normalized = tracks[0].message.payload.tracks.map(({ url, ...track }) => ({ ...track, hasUrl: Boolean(url) }));
  assert.equal(
    JSON.stringify(normalized),
    JSON.stringify([
      {
        language: 'ja', label: '日本語', kind: 'Subtitle', subtype: 'Dialog',
        forced: false, format: 'ttml', hasUrl: true,
      },
      {
        language: 'en', label: 'en', kind: 'ForcedNarrative', subtype: 'Forced',
        forced: true, format: 'ttml', hasUrl: true,
      },
    ]),
  );
});

test('프라임 디버그 출력에는 서명된 자막 주소를 남기지 않습니다', async () => {
  const env = loadPrimeBridge({ response: PRIME_RESPONSE });
  await env.fetch('https://atv-ps-fe.primevideo.com/playback/prs/GetVodPlaybackResources?titleId=TITLE1');
  await new Promise((resolve) => setTimeout(resolve, 10));
  const debug = vm.runInContext('__jimakuPrimeSubtitleDebug()', env.sandbox);
  assert.equal(debug.length, 1);
  assert.ok(!JSON.stringify(debug).includes('https://example.test/'));
  assert.ok(!JSON.stringify(debug).includes('signature=test'));
});

test('선택한 프라임 자막 문서는 페이지 컨텍스트에서 받습니다', async () => {
  let seenInit;
  const env = loadPrimeBridge({
    response: PRIME_RESPONSE,
    subtitleResponse: async (url, init) => {
      seenInit = init;
      assert.equal(url, 'https://example.test/subtitles/ja.ttml?signature=test');
      return {
        ok: true,
        text: async () => 'WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nこんにちは。\n',
      };
    },
  });
  env.sendMessage({
    source: 'jimaku-content',
    type: 'FETCH_PRIME_SUBTITLE',
    requestId: 7,
    url: 'https://example.test/subtitles/ja.ttml?signature=test',
    language: 'ja',
    videoId: '0N0UIDC97RNB00NAZRMYK66CO1',
  });
  await new Promise((resolve) => setTimeout(resolve, 10));
  const documents = env.posted.filter((item) => item.message.type === 'SUBTITLE_DOCUMENT');
  assert.equal(documents.length, 1);
  assert.equal(documents[0].message.requestId, 7);
  assert.match(documents[0].message.content, /こんにちは。/);
  // 서명 주소에는 쿠키를 붙이지 않습니다. 붙이면 자막 CDN의 CORS 검사를
  // 통과하지 못해 "Failed to fetch" 로 실패합니다.
  assert.ok(!seenInit || seenInit.credentials !== 'include');
});

test('만료된 자막 주소는 목록을 새로고침하고 같은 언어의 새 주소로 다시 받습니다', async () => {
  const OLD_URL = 'https://example.test/subs/ja-old.ttml?signature=stale';
  const NEW_URL = 'https://example.test/subs/ja-new.ttml?signature=fresh';
  const endpoint = 'https://atv-ps-fe.primevideo.com/playback/prs/GetVodPlaybackResources?titleId=TITLE1';
  const oldResponse = {
    timedTextUrls: {
      result: {
        subtitleUrls: [
          {
            languageCode: 'ja', languageDisplayName: '日本語', type: 'Subtitle',
            format: 'TTMLv2', url: OLD_URL,
          },
        ],
      },
    },
  };
  const newResponse = {
    timedTextUrls: {
      result: {
        subtitleUrls: [
          {
            languageCode: 'ja', languageDisplayName: '日本語', type: 'Subtitle',
            format: 'TTMLv2', url: NEW_URL,
          },
        ],
      },
    },
  };
  const postedBodies = [];
  const jsonResponse = (value) => ({
    ok: true,
    clone: () => ({ json: async () => value }),
    json: async () => value,
  });
  const env = loadPrimeBridge({
    fetchImpl: async (url, init) => {
      const target = String(url);
      if (target.includes('/GetVodPlaybackResources')) {
        postedBodies.push(init?.body);
        // 첫 관찰은 만료된 목록, 새로고침 요청은 새 목록을 돌려줍니다.
        const fresh = typeof init?.body === 'string' && init.method === 'POST' && postedBodies.length > 1;
        return jsonResponse(fresh ? newResponse : oldResponse);
      }
      if (target === OLD_URL) return { ok: false, status: 403, text: async () => 'expired' };
      if (target === NEW_URL) {
        return { ok: true, text: async () => 'WEBVTT\n\n00:00:01.000 --> 00:00:02.000\n新しい字幕。\n' };
      }
      throw new Error(`unexpected fetch: ${url}`);
    },
  });
  // 재생 시작 때 페이지가 보낸 요청을 관찰합니다. 자막 주소 만료 시 같은
  // 요청을 반복해 목록을 새로고침합니다.
  const envelopeBody = JSON.stringify({
    globalParameters: { deviceCapabilityFamily: 'WebPlayer', playbackEnvelope: 'ENVELOPE1' },
  });
  await vm.runInContext(
    `fetch(${JSON.stringify(endpoint)}, { method: 'POST', body: ${JSON.stringify(envelopeBody)} })`,
    env.sandbox,
  );
  await new Promise((resolve) => setTimeout(resolve, 10));
  env.sendMessage({
    source: 'jimaku-content',
    type: 'FETCH_PRIME_SUBTITLE',
    requestId: 8,
    url: OLD_URL,
    language: 'ja',
    videoId: '0N0UIDC97RNB00NAZRMYK66CO1',
  });
  await new Promise((resolve) => setTimeout(resolve, 50));
  const documents = env.posted.filter((item) => item.message.type === 'SUBTITLE_DOCUMENT');
  assert.equal(documents.length, 1);
  assert.equal(documents[0].message.requestId, 8);
  assert.match(documents[0].message.content, /新しい字幕。/);
  assert.equal(postedBodies.length, 2, '만료 시 재생 API를 다시 호출해야 합니다');
  const refreshBody = JSON.parse(postedBodies[1]);
  assert.equal(refreshBody.globalParameters.playbackEnvelope, 'ENVELOPE1');
  assert.deepEqual(refreshBody.timedTextUrlsRequest.supportedTimedTextFormats, ['TTMLv2', 'DFXP']);
});

test('자막 다운로드가 끝내 실패하면 원문 영어 오류를 그대로 노출하지 않습니다', async () => {
  const env = loadPrimeBridge({
    response: PRIME_RESPONSE,
    subtitleResponse: async () => { throw new TypeError('Failed to fetch'); },
  });
  env.sendMessage({
    source: 'jimaku-content',
    type: 'FETCH_PRIME_SUBTITLE',
    requestId: 9,
    url: 'https://example.test/subtitles/ja.ttml?signature=test',
    language: 'ja',
    videoId: '0N0UIDC97RNB00NAZRMYK66CO1',
  });
  await new Promise((resolve) => setTimeout(resolve, 10));
  const documents = env.posted.filter((item) => item.message.type === 'SUBTITLE_DOCUMENT');
  assert.equal(documents.length, 1);
  assert.equal(documents[0].message.ok, false);
  assert.doesNotMatch(documents[0].message.error, /Failed to fetch/);
});

test('프라임 브리지는 저장소나 외부 요청을 추가하지 않습니다', () => {
  const source = readExtensionFile('prime-subtitles.js');
  assert.ok(!source.includes('chrome.'));
  assert.ok(!source.includes('localStorage'));
  assert.ok(!source.includes('sessionStorage'));
  assert.ok(!source.includes('indexedDB'));
  assert.match(source, /response\.clone\(\)\.json\(\)/);
});

test('프라임 상세 주소는 자막 번역 대상으로 인식합니다', () => {
  const background = readExtensionFile('background.js');
  const source = extractFunction(background, '_liveVideoFromUrl');
  const sandbox = { URL };
  vm.createContext(sandbox);
  const route = vm.runInContext(`${source}; _liveVideoFromUrl;`, sandbox);
  assert.deepEqual(
    [route('https://www.primevideo.com/detail/0N0UIDC97RNB00NAZRMYK66CO1?pageTypeId=B0').service,
      route('https://www.primevideo.com/detail/0N0UIDC97RNB00NAZRMYK66CO1?pageTypeId=B0').videoId],
    ['prime', '0N0UIDC97RNB00NAZRMYK66CO1'],
  );
  assert.deepEqual(
    [route('https://www.primevideo.com/region/na/detail/0N0UIDC97RNB00NAZRMYK66CO1').service,
      route('https://www.primevideo.com/region/na/detail/0N0UIDC97RNB00NAZRMYK66CO1').videoId],
    ['prime', '0N0UIDC97RNB00NAZRMYK66CO1'],
  );
  assert.equal(route('https://www.primevideo.com/storefront'), null);
});

test('팝업은 프라임 상세 주소를 자막 번역 대상으로 봅니다', () => {
  const popup = readExtensionFile('popup.js');
  const source = extractFunction(popup, '_subtitleServiceForUrl');
  const sandbox = { URL };
  vm.createContext(sandbox);
  const route = vm.runInContext(`${source}; _subtitleServiceForUrl;`, sandbox);
  assert.equal(route('https://www.primevideo.com/detail/0N0UIDC97RNB00NAZRMYK66CO1'), 'prime');
  assert.equal(route('https://www.primevideo.com/storefront'), '');
});

test('콘텐츠 스크립트는 프라임 상세 ID를 현재 영상으로 봅니다', () => {
  const content = readExtensionFile('content.js');
  const helpers = [
    extractFunction(content, '_isPrimePage'),
    extractFunction(content, '_currentPrimeVideoId'),
  ].join('\n');
  for (const url of [
    'https://www.primevideo.com/detail/0N0UIDC97RNB00NAZRMYK66CO1',
    'https://www.primevideo.com/region/na/detail/0N0UIDC97RNB00NAZRMYK66CO1?autoplay=1',
  ]) {
    const parsed = new URL(url);
    const sandbox = { location: { hostname: parsed.hostname, pathname: parsed.pathname } };
    vm.createContext(sandbox);
    const videoId = vm.runInContext(`${helpers}; _currentPrimeVideoId();`, sandbox);
    assert.equal(videoId, '0N0UIDC97RNB00NAZRMYK66CO1');
  }
});

test('번역 시작 요청의 연결 실패는 주소와 함께 한글로 알립니다', () => {
  const background = readExtensionFile('background.js');
  const start = extractFunction(background, 'startLiveTranslation');
  assert.match(start, /지마쿠 서버\(\$\{API_BASE\}\)에 연결할 수 없습니다/);
  const codeOnly = start.replace(/\/\/.*$/gm, '');
  assert.ok(!codeOnly.includes('Failed to fetch'), '원문 영어 오류를 그대로 노출하면 안 됩니다');
});

test('프라임 브리지는 MAIN world에서 가장 먼저 실행됩니다', () => {
  const manifest = JSON.parse(readExtensionFile('manifest.json'));
  const bridge = manifest.content_scripts.find((entry) => (entry.js || []).includes('prime-subtitles.js'));
  assert.ok(bridge);
  assert.equal(bridge.world, 'MAIN');
  assert.equal(bridge.run_at, 'document_start');
  assert.ok(bridge.matches.includes('https://*.primevideo.com/*'));
});
