const JimakuVideoState = require("../video-state.js");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const contentSource = fs.readFileSync(
  path.join(__dirname, "..", "content.js"),
  "utf8",
);
const helperStart = contentSource.indexOf("function _normalizePageVideoTitle(");
const helperEnd = contentSource.indexOf("function _extractPageVideoTitle(", helperStart);
const helperSource = contentSource.slice(helperStart, helperEnd);

function extractNetflixTitle(url) {
  const context = {
    URL,
    Uint8Array,
    TextDecoder,
    atob,
    location: new URL(url),
  };
  vm.createContext(Object.assign(context, { JimakuVideoState }));
  vm.runInContext(`${helperSource}\nresult = _extractNetflixTrackingTitle();`, context);
  return context.result;
}

test("Netflix tracking context exposes the work title", () => {
  const metadata = Buffer.from(JSON.stringify({
    pageId: "8fcde506-7ded-4cd3-a88d-94fe15b51872/1//파일럿/0/0",
    localSectionId: "2",
  }), "utf8").toString("base64");
  const tctx = `0,0,session,session|=${metadata},,,,,,Video:81940852,detailsPagePlayButton`;
  const url = `https://www.netflix.com/watch/81940852?tctx=${encodeURIComponent(tctx)}`;

  assert.equal(extractNetflixTitle(url), "파일럿");
});

test("Malformed or unrelated tracking context safely falls back", () => {
  assert.equal(
    extractNetflixTitle("https://www.netflix.com/watch/81940852?tctx=invalid"),
    "",
  );
  assert.equal(
    extractNetflixTitle("https://example.com/watch/81940852?tctx=invalid"),
    "",
  );
});

test("Netflix pause screen anchor text extracts the work title Pilot", () => {
  const labelEl = {
    childNodes: [{ nodeType: 3, textContent: "ご覧になっている作品:" }],
    children: [],
    textContent: "ご覧になっている作品:",
    nextElementSibling: {
      textContent: "Pilot",
      getAttribute: () => null,
      nextElementSibling: {
        textContent: "2024 12+ 1時間51分",
        getAttribute: () => null,
      },
    },
    parentElement: null,
  };

  const mockDocument = {
    querySelectorAll: (sel) => {
      return [labelEl];
    },
  };

  const context = {
    URL,
    Uint8Array,
    TextDecoder,
    atob,
    location: new URL("https://www.netflix.com/watch/81940852?tctx=-97,-97,,,,,,,,,Video:81940852,detailsPagePlayButton"),
    document: mockDocument,
  };
  vm.createContext(Object.assign(context, { JimakuVideoState }));
  vm.runInContext(`${helperSource}\nresult = _extractNetflixPauseAnchorTitle();`, context);
  assert.equal(context.result, "Pilot");
});

test("Netflix pause title scan stays inside the player", () => {
  const fnStart = contentSource.indexOf("function _extractNetflixPauseAnchorTitle()");
  const fnEnd = contentSource.indexOf("function _extractPageVideoMetadata(", fnStart);
  const fn = contentSource.slice(fnStart, fnEnd);
  assert.equal(fn.includes(", div, section"), false);
  assert.match(fn, /\.watch-video \[class\*='evidence'/);
});

test("Netflix Korean pause screen anchor text extracts the work title", () => {
  const titleEl = {
    textContent: "파일럿",
    getAttribute: () => null,
    nextElementSibling: null,
  };
  const labelEl = {
    childNodes: [{ nodeType: 3, textContent: "시청 중인 콘텐츠:" }],
    children: [],
    textContent: "시청 중인 콘텐츠:",
    nextElementSibling: titleEl,
    parentElement: null,
  };

  const mockDocument = {
    querySelectorAll: () => [labelEl],
  };

  const context = {
    URL,
    Uint8Array,
    TextDecoder,
    atob,
    location: new URL("https://www.netflix.com/watch/81940852"),
    document: mockDocument,
  };
  vm.createContext(Object.assign(context, { JimakuVideoState }));
  vm.runInContext(`${helperSource}\nresult = _extractNetflixPauseAnchorTitle();`, context);
  assert.equal(context.result, "파일럿");
});

const backgroundSource = fs.readFileSync(
  path.join(__dirname, "..", "background.js"),
  "utf8",
);
const bgHelperStart = backgroundSource.indexOf("function _normalizeRecordingTitle(");
const bgHelperEnd = backgroundSource.indexOf("function _isNetflixRecordingUrl(", bgHelperStart);
const bgHelperSource = backgroundSource.slice(bgHelperStart, bgHelperEnd);

function inferNextEpisode(title) {
  const context = { result: "" };
  vm.createContext(Object.assign(context, { JimakuVideoState }));
  vm.runInContext(`${bgHelperSource}\nresult = _inferNextEpisodeTitle(${JSON.stringify(title)});`, context);
  return context.result;
}

test("Continuity fallback increments Japanese Netflix episode pattern", () => {
  assert.equal(
    inferNextEpisode("Punchエ ピ ソ ー ド 3 : エピソード3"),
    "Punch 에피소드 4",
  );
  assert.equal(
    inferNextEpisode("Punch エピソード 3"),
    "Punch 에피소드 4",
  );
});

test("Continuity fallback increments Korean episode patterns", () => {
  assert.equal(
    inferNextEpisode("눈물의 여왕 3화"),
    "눈물의 여왕 4화",
  );
  assert.equal(
    inferNextEpisode("눈물의 여왕 제3회"),
    "눈물의 여왕 4화",
  );
});

test("Continuity fallback increments EP and Episode patterns", () => {
  assert.equal(
    inferNextEpisode("Stranger Things EP3"),
    "Stranger Things EP4",
  );
  assert.equal(
    inferNextEpisode("Stranger Things Episode 03"),
    "Stranger Things EP4",
  );
});

test("Continuity fallback preserves title without episode number", () => {
  assert.equal(
    inferNextEpisode("파일럿 (Pilot)"),
    "파일럿 (Pilot)",
  );
});

test("Continuity fallback returns empty string for generic service names", () => {
  assert.equal(inferNextEpisode("Netflix"), "");
  assert.equal(inferNextEpisode("TVING"), "");
  assert.equal(inferNextEpisode(""), "");
});

test("Continuity fallback does not treat a trailing letter as an episode marker", () => {
  assert.equal(inferNextEpisode("Squid Game 2"), "Squid Game 3");
  assert.equal(inferNextEpisode("Office 3"), "Office 4");
  assert.equal(inferNextEpisode("Keep 2"), "Keep 3");
  assert.equal(inferNextEpisode("THE 100"), "THE 101");
  assert.equal(inferNextEpisode("Punch E03"), "Punch EP4");
});

test("Continuity fallback does not increment a trailing year", () => {
  assert.equal(inferNextEpisode("작품 2024"), "작품 2024");
});

function extractPageMetadata(querySelectorAll, url = "https://www.netflix.com/watch/81940852") {
  const context = {
    URL,
    Uint8Array,
    TextDecoder,
    atob,
    location: new URL(url),
    document: {
      title: "Netflix",
      querySelector: () => null,
      querySelectorAll,
    },
  };
  vm.createContext(Object.assign(context, { JimakuVideoState }));
  vm.runInContext(`${helperSource}\nresult = _extractPageVideoMetadata();`, context);
  return context.result;
}

test("Player control labels are not used as the work title", () => {
  const button = {
    getAttribute: (name) => (name === "aria-label" ? "Next Episode" : null),
    textContent: "Next Episode",
  };
  const metadata = extractPageMetadata((selector) => (
    String(selector).includes("control-next") || String(selector).includes("seamless")
      ? [button]
      : []
  ));
  assert.equal(metadata.title, "");

  const skippedChrome = extractPageMetadata((selector) => {
    if (selector === '[data-uia="video-title"]') {
      return [{ getAttribute: () => null, textContent: "다음 화" }];
    }
    if (selector === '[data-uia="player-title"]') {
      return [{ getAttribute: () => null, textContent: "파일럿" }];
    }
    return [];
  });
  assert.equal(skippedChrome.title, "파일럿");
});

test("Ad countdown copy is never used as the work title", () => {
  const metadata = extractPageMetadata((selector) => {
    if (selector === '[data-uia="video-title"]') {
      return [{ getAttribute: () => null, textContent: "「 私はSOLO 」 は広 告 の後 に始 ま り ま す" }];
    }
    return [];
  });
  assert.equal(metadata.title, "");
});

test("Netflix prefers a later matching title that includes the episode", () => {
  const metadata = extractPageMetadata((selector) => {
    if (selector === '[data-uia="video-title"]') return [{ getAttribute: () => null, textContent: '私はSOLO' }];
    if (selector === '[data-uia="player-title"]') return [{ getAttribute: () => null, textContent: '私はSOLOエ ピ ソ ー ド 35 : 2022-03-09' }];
    return [];
  });
  assert.equal(metadata.title, '私はSOLOエ ピ ソ ー ド 35 : 2022-03-09');
});

test("Netflix does not replace a title with a different program's episode", () => {
  const metadata = extractPageMetadata((selector) => {
    if (selector === '[data-uia="video-title"]') return [{ getAttribute: () => null, textContent: '私はSOLO' }];
    if (selector === '[data-uia="player-title"]') return [{ getAttribute: () => null, textContent: '別番組 エピソード 35' }];
    return [];
  });
  assert.equal(metadata.title, '私はSOLO');
});

test("다른 서비스에서도 같은 작품의 상세 회차 제목을 찾는다", () => {
  for (const url of ["https://www.tving.com/player/episode", "https://www.primevideo.com/detail/episode"]) {
    const metadata = extractPageMetadata((selector) => {
      if (selector === '[data-uia="video-title"]') return [{ getAttribute: () => null, textContent: '다른 작품' }];
      if (selector === '[data-uia="player-title"]') return [{ getAttribute: () => null, textContent: '다른 작품 제3회' }];
      return [];
    }, url);
    assert.equal(metadata.title, '다른 작품 제3회');
  }
});


test('재생 남은 시간은 붙어 있어도 제목에서 제외한다', () => {
  for (const [input, expected] of [
    ['파트 3: 62화 "2022-09-14"79분 남음', '파트 3: 62화 - 2022-09-14'],
    ['나는 솔로 62화 1시간 19분 남음', '나는 솔로 62화'],
    ['나는 솔로 62화 79分残り', '나는 솔로 62화'],
    ['나는 솔로 62화 79m remaining', '나는 솔로 62화'],
    ['79분', '79분'],
    ['Title - 1시간 2분 남음', 'Title'],
    ['Title 12분 남았습니다', 'Title'],
    ['Title 残り 42分', 'Title'],
  ]) {
    const ctx = { input }; vm.createContext(Object.assign(ctx, { JimakuVideoState }));
    vm.runInContext(`${helperSource}\nresult = _normalizePageVideoTitle(input);`, ctx);
    assert.equal(ctx.result, expected);
    vm.runInContext(`${bgHelperSource}\nresult = _normalizeRecordingTitle(input);`, ctx);
    assert.equal(ctx.result, expected);
  }
});

test('회차와 방송일이 붙은 한국어 제목을 읽기 좋게 정리한다', () => {
  const ctx = {}; vm.createContext(Object.assign(ctx, { JimakuVideoState }));
  vm.runInContext(`${helperSource}\nresult = _normalizePageVideoTitle('나는 솔로65화2022-10-05');`, ctx);
  assert.equal(ctx.result, '나는 솔로 65화 - 2022-10-05');
  vm.runInContext(`${bgHelperSource}\nresult = _normalizeRecordingTitle('나는 솔로65화2022-10-05');`, ctx);
  assert.equal(ctx.result, '나는 솔로 65화 - 2022-10-05');
});

test('작품명이 없는 파트와 회차 설명을 제목으로 채택하지 않는다', () => {
  const ctx = {}; vm.createContext(Object.assign(ctx, { JimakuVideoState }));
  vm.runInContext(`${helperSource}\nresult = _isGenericPageVideoTitle('파트 3: 62화 "2022-09-14"79분 남음');`, ctx);
  assert.equal(ctx.result, true);
  vm.runInContext(`${bgHelperSource}\nresult = _isGenericRecordingTitle('파트 3: 62화 "2022-09-14"79분 남음');`, ctx);
  assert.equal(ctx.result, true);
});

test('넷플릭스 영문 UI의 자식 요소 제목을 공백으로 구분해 읽고 회차를 증가시킨다', () => {
  const metadata = extractPageMetadata((selector) => {
    if (selector === '[data-uia="video-title"]') {
      return [{
        getAttribute: () => null,
        textContent: 'I am SoloE1892025-02-19',
        children: [
          { textContent: 'I am Solo' },
          { textContent: 'E189' },
          { textContent: '2025-02-19' },
        ],
      }];
    }
    return [];
  });
  assert.equal(metadata.title, 'I am Solo E189 - 2025-02-19');

  // 공백 없이 붙어 온 문자열도 정규화되고 다음 회차 번호가 증가해야 한다.
  const ctx = {}; vm.createContext(Object.assign(ctx, { JimakuVideoState }));
  vm.runInContext(`${helperSource}\nresult = _normalizePageVideoTitle('I am SoloE1892025-02-19');`, ctx);
  assert.equal(ctx.result, 'I am Solo E189 - 2025-02-19');
  vm.runInContext(`${bgHelperSource}\nresult = _normalizeRecordingTitle('I am SoloE1892025-02-19');`, ctx);
  assert.equal(ctx.result, 'I am Solo E189 - 2025-02-19');

  assert.equal(inferNextEpisode('I am SoloE1892025-02-19'), 'I am Solo EP190');
  assert.equal(inferNextEpisode('I am Solo E189 2025-02-19'), 'I am Solo EP190');
  assert.equal(inferNextEpisode('I am Solo E189 - 2025-02-19'), 'I am Solo EP190');
  // 기존 보호 규칙: 소문자 e가 단어 끝에 붙은 제목은 회차 기호로 자르지 않는다.
  assert.equal(inferNextEpisode('Game 2 2025-02-19'), 'Game 2 2025-02-19');
});
