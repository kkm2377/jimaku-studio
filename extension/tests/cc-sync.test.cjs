const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');

const ccSync = require(path.join(__dirname, '../cc-sync.js'));
const {
  computeLiveDomCcSyncOffset,
  computeLocalCcSyncOffset,
  isPureSoundEffectCue,
  normalizeKoreanForSync,
  parseReferenceCcDocument,
  roundOffset1,
  textSimilarity,
} = ccSync;

// 서로 겹치지 않는 대사 목록. 각 줄은 정규화 후 8자 이상이다.
const LINES = [
  '어제 그 서류는 다 정리해 뒀어요',
  '부장님이 오후에 회의 소집하신대',
  '우리 이번 주말에 바다 보러 갈까',
  '그 사람 말을 그대로 믿으면 안 돼',
  '엄마한테 전화 한 통만 드려 봐',
  '지금 출발하면 일곱 시쯤 도착할 거야',
  '그건 내 잘못이 아니라고 몇 번을 말해',
  '편의점에서 우유랑 계란 좀 사 와',
  '비밀번호를 바꿨는데 기억이 안 나',
  '다음 달부터 새 프로젝트를 맡게 됐어',
  '병원 예약은 목요일 오전으로 잡았어',
  '솔직히 처음부터 마음에 들지 않았어',
  '택시 기다리다가 버스 타고 왔어요',
  '이 사진 언제 찍은 건지 기억나',
  '회사 앞에 새로 생긴 국숫집 가봤어',
  '내일 아침 일찍 공항으로 가야 해',
  '강아지 산책은 네가 시켜 줄 수 있어',
  '그 영화 결말이 너무 허무하더라',
];

function makeCues(lines, firstStart, step = 8, duration = 3) {
  return lines.map((text, i) => ({
    start: firstStart + i * step,
    end: firstStart + i * step + duration,
    text,
  }));
}

function shiftCues(cues, delta) {
  return cues.map((cue) => ({ ...cue, start: cue.start + delta, end: cue.end + delta }));
}

// content.js 표시식: currentTime = effectiveTime + subtitleBaseOffset + subtitleOffset
function displayedTime(effectiveTime, base, offset) {
  return effectiveTime + base + offset;
}

// ---------------------------------------------------------------- 정규화

test('정규화: 태그·엔티티·괄호 효과음·화자 대시·문장부호·공백을 지운다', () => {
  assert.equal(normalizeKoreanForSync('<i>안녕하세요,</i> 여러분!'), '안녕하세요여러분');
  assert.equal(normalizeKoreanForSync('[음악] 오늘은 (웃음) 좋은 날'), '오늘은좋은날');
  assert.equal(normalizeKoreanForSync('- 뭐 해?\n- 그냥 있어.'), '뭐해그냥있어');
  assert.equal(normalizeKoreanForSync('Tom &amp; Jerry&nbsp;봤어'), 'tomjerry봤어');
  assert.equal(normalizeKoreanForSync('&lt;i&gt;괜찮아&lt;/i&gt;'), '괜찮아');
  assert.equal(normalizeKoreanForSync('그건 &quot;OK&quot; &#39;아마&apos;'), '그건ok아마');
  assert.equal(normalizeKoreanForSync(null), '');
});

test('효과음만 있는 큐는 순수 효과음으로 판별한다', () => {
  assert.equal(isPureSoundEffectCue('[음악]'), true);
  assert.equal(isPureSoundEffectCue('(웃음)'), true);
  assert.equal(isPureSoundEffectCue('- [문 닫히는 소리]\n- (한숨)'), true);
  assert.equal(isPureSoundEffectCue('<i>♪</i>'), true);
  assert.equal(isPureSoundEffectCue('[음악] 잘 가'), false);
  assert.equal(isPureSoundEffectCue(''), true);
});

test('유사도: 완전 일치 1, 빈 문자열 0, 포함 보너스, 무관한 문장은 낮다', () => {
  assert.equal(textSimilarity('안녕하세요!', '- 안녕하세요'), 1);
  assert.equal(textSimilarity('', '안녕'), 0);
  assert.equal(textSimilarity('[음악]', '안녕'), 0);

  const merged = '그럼 내일 아침에 다시 만나서 이야기하자';
  const part = '다시 만나서 이야기하자';
  const sim = textSimilarity(merged, part);
  assert.ok(sim >= 0.72 && sim <= 0.95, `포함 유사도 ${sim}`);

  assert.ok(textSimilarity(LINES[0], LINES[1]) < 0.4);
  assert.ok(textSimilarity('어제 그 서류는 다 정리해 뒀어', LINES[0]) > 0.8);
  // 짧은 문자열은 LCS 로 보완한다.
  assert.ok(textSimilarity('가나다', '가다') > 0.6);
});

test('roundOffset1 은 0.1초로 반올림하고 -0 을 만들지 않는다', () => {
  assert.equal(roundOffset1(-32.04), -32);
  assert.equal(roundOffset1(31.96), 32);
  assert.equal(roundOffset1(1.26), 1.3);
  assert.ok(Object.is(roundOffset1(-0.04), 0));
  assert.equal(roundOffset1(Number.NaN), 0);
});

// ---------------------------------------------------------------- 파싱

test('SRT 를 파싱하고 태그를 지우며 정렬한다', () => {
  const raw = '\uFEFF2\r\n00:00:05,500 --> 00:00:07,000\r\n<i>두 번째</i>\r\n\r\n'
    + '1\r\n00:00:01,000 --> 00:00:03,250\r\n첫 번째 줄\r\n둘째 줄\r\n\r\n'
    + '3\r\n01:02:03,004 --> 01:02:04,000\r\n\r\n';
  const cues = parseReferenceCcDocument(raw);
  assert.equal(cues.length, 2);
  assert.deepEqual(cues[0], { start: 1, end: 3.25, text: '첫 번째 줄\n둘째 줄' });
  assert.deepEqual(cues[1], { start: 5.5, end: 7, text: '두 번째' });
});

test('WebVTT: MM:SS.mmm 과 HH:MM:SS.mmm, cue 설정, NOTE/STYLE/REGION 을 처리한다', () => {
  const raw = [
    'WEBVTT - 한국어',
    '',
    'STYLE',
    '::cue { color: yellow }',
    '',
    'REGION',
    'id:fred width:40%',
    '',
    'NOTE 이 블록은 무시',
    '',
    'cue-1',
    '00:01.500 --> 00:03.000 align:start position:10%',
    '<c.yellow>안녕</c> &amp; 반가워',
    '',
    '01:00:00.000 --> 01:00:02.500',
    '<v 철수>한 시간 뒤</v>',
    '',
  ].join('\n');
  const cues = parseReferenceCcDocument(raw);
  assert.deepEqual(cues, [
    { start: 1.5, end: 3, text: '안녕 & 반가워' },
    { start: 3600, end: 3602.5, text: '한 시간 뒤' },
  ]);
  assert.deepEqual(parseReferenceCcDocument(raw, 'webvtt'), cues);
});

test('Netflix DFXP: tickRate 틱, s, ms, 시계, 프레임, <br/>, 엔티티를 처리한다', () => {
  const raw = `<?xml version="1.0" encoding="UTF-8"?>
<tt xmlns="http://www.w3.org/ns/ttml" xmlns:ttp="http://www.w3.org/ns/ttml#parameter" ttp:tickRate="10000000" ttp:frameRate="25">
  <body><div>
    <p xml:id="s2" begin="120000000t" end="135000000t" region="r1">둘째 줄<br/>&lt;이어서&gt;</p>
    <p xml:id="s1" begin="10000000t" end="25000000t"><span style="s1">첫째</span> <span>대사 &amp; 소리</span></p>
    <p begin="20.5s" end="22s">초 단위</p>
    <p begin="30000ms" dur="1500ms">밀리초 단위</p>
    <p begin="00:01:00.250" end="00:01:02.000">시계 단위</p>
    <p begin="00:02:00:10" end="00:02:01:00">프레임 단위</p>
    <p begin="40s" end="41s">[음악]</p>
    <p begin="50s" end="51s"></p>
    <p begin="60s" end="61s"/>
  </div></body>
</tt>`;
  const cues = parseReferenceCcDocument(raw);
  assert.deepEqual(cues.map((c) => c.text), [
    '첫째 대사 & 소리', '둘째 줄\n<이어서>', '초 단위', '밀리초 단위', '[음악]', '시계 단위', '프레임 단위',
  ]);
  assert.deepEqual([cues[0].start, cues[0].end], [1, 2.5]);
  assert.deepEqual([cues[1].start, cues[1].end], [12, 13.5]);
  assert.deepEqual([cues[2].start, cues[2].end], [20.5, 22]);
  assert.deepEqual([cues[3].start, cues[3].end], [30, 31.5]);
  assert.deepEqual([cues[5].start, cues[5].end], [60.25, 62]);
  assert.deepEqual([cues[6].start, cues[6].end], [120.4, 121]);
});

test('DFXP: tickRate 가 없으면 10000000, frameRate 가 없으면 30 을 쓴다', () => {
  const raw = '<tt xmlns="http://www.w3.org/ns/ttml"><body><div>'
    + '<p begin="50000000t" end="60000000t">기본 틱</p>'
    + '<p begin="00:00:10:15" end="00:00:11:00">기본 프레임</p>'
    + '</div></body></tt>';
  const cues = parseReferenceCcDocument(raw, 'dfxp');
  assert.deepEqual(cues, [
    { start: 5, end: 6, text: '기본 틱' },
    { start: 10.5, end: 11, text: '기본 프레임' },
  ]);
});

test('DFXP: 다른 tickRate 와 작은따옴표 속성을 처리한다', () => {
  const raw = "<tt ttp:tickRate='1000'><body><p begin='2500t' end='4000t'>틱 천</p></body></tt>";
  assert.deepEqual(parseReferenceCcDocument(raw, 'ttml'), [{ start: 2.5, end: 4, text: '틱 천' }]);
});

test('빈 입력과 잘못된 입력은 빈 배열을 돌려준다', () => {
  assert.deepEqual(parseReferenceCcDocument(''), []);
  assert.deepEqual(parseReferenceCcDocument(null), []);
  assert.deepEqual(parseReferenceCcDocument('그냥 텍스트'), []);
});

// ---------------------------------------------------------------- 전체 CC 트랙 기준

test('전체 CC: 녹음에 광고 32초가 들어가 늦어진 경우 +32.0 을 제안한다', () => {
  const cc = makeCues(LINES, 1000);
  // STT 시작 시각은 CC 보다 조금씩 흔들린다.
  const jitter = [0.1, -0.2, 0.3, 0, -0.1, 0.2, 0, 0.1, -0.3, 0, 0.2, -0.1, 0, 0.1, 0, -0.2, 0.1, 0];
  const rec = shiftCues(cc, 32).map((cue, i) => ({ ...cue, start: cue.start + jitter[i] }));
  const result = computeLocalCcSyncOffset({
    recordedKoCues: rec,
    referenceCcCues: cc,
    currentVideoTime: 1060,
  });
  assert.equal(result.ok, true, JSON.stringify(result));
  assert.equal(result.suggestedOffset, 32);
  assert.equal(result.method, 'manifest_cc');
  assert.equal(result.confidence, 'high');
  assert.ok(result.clusterSize >= 5);
  assert.ok(Math.abs(result.rawDeltaSeconds - 32) <= 0.2);
  // 영화 시각 cc.start 에서 녹음 자막 rec.start 가 표시되어야 한다.
  assert.ok(Math.abs(displayedTime(cc[5].start, 0, result.suggestedOffset) - (cc[5].start + 32)) < 0.05);
});

test('전체 CC: -32초 차이와 기존 subtitleBaseOffset 을 함께 반영한다', () => {
  const cc = makeCues(LINES, 2000);
  const rec = shiftCues(cc, -32);
  const result = computeLocalCcSyncOffset({
    recordedKoCues: rec,
    referenceCcCues: cc,
    currentVideoTime: 2050,
    subtitleBaseOffset: -30,
  });
  assert.equal(result.ok, true, JSON.stringify(result));
  assert.equal(result.rawDeltaSeconds, -32);
  assert.equal(result.suggestedOffset, -2);
  assert.equal(displayedTime(cc[3].start, -30, result.suggestedOffset), rec[3].start);
});

test('전체 CC: 엇나간 앵커(반복 대사 오매칭)는 합의 군집에서 제외한다', () => {
  const cc = makeCues(LINES, 1000);
  const rec = shiftCues(cc, 32);
  // 두 줄은 녹음에서 50초 이른 위치에만 나온 것처럼 만든다(오매칭 유도).
  rec[2] = { ...rec[2], start: cc[2].start - 50, end: cc[2].start - 47 };
  rec[9] = { ...rec[9], start: cc[9].start - 50, end: cc[9].start - 47 };
  const result = computeLocalCcSyncOffset({
    recordedKoCues: rec,
    referenceCcCues: cc,
    currentVideoTime: 1060,
  });
  assert.equal(result.ok, true, JSON.stringify(result));
  assert.equal(result.suggestedOffset, 32);
  assert.ok(result.anchorCount > result.clusterSize);
});

test('전체 CC: 효과음 큐는 앵커로 쓰지 않고, CC 2줄 병합과 STT 분할도 맞춘다', () => {
  const cc = [
    { start: 100, end: 101, text: '[음악]' },
    { start: 102, end: 106, text: '- 오늘 저녁에 뭐 먹을까\n- 우리 치킨 시킬까' },
    ...makeCues(LINES.slice(0, 4), 110),
  ];
  const rec = [
    { start: 100 + 12, end: 101 + 12, text: '음악' },
    { start: 102.2 + 12, end: 104 + 12, text: '오늘 저녁에 뭐 먹을까' },
    { start: 104.2 + 12, end: 106 + 12, text: '우리 치킨 시킬까' },
    ...shiftCues(makeCues(LINES.slice(0, 4), 110), 12),
  ];
  const result = computeLocalCcSyncOffset({ recordedKoCues: rec, referenceCcCues: cc, currentVideoTime: 110 });
  assert.equal(result.ok, true, JSON.stringify(result));
  assert.equal(result.anchorCount, 5);
  assert.equal(result.suggestedOffset, 12);
});

test('전체 CC: 앵커가 3개 미만이면 ok:false(insufficient_anchors)', () => {
  const cc = makeCues(LINES.slice(0, 6), 500);
  const rec = shiftCues(makeCues(LINES.slice(0, 2), 500), 5)
    .concat([{ start: 530, end: 532, text: '전혀 상관없는 다른 문장이에요' }]);
  const result = computeLocalCcSyncOffset({ recordedKoCues: rec, referenceCcCues: cc, currentVideoTime: 520 });
  assert.equal(result.ok, false);
  assert.equal(result.reason, 'insufficient_anchors');
  assert.equal(result.anchorCount, 2);
});

test('전체 CC: 델타가 제각각이면 합의가 없어 ok:false(no_consensus)', () => {
  const cc = makeCues(LINES.slice(0, 4), 500);
  const deltas = [5, 20, -40, 70];
  const rec = cc.map((cue, i) => ({ ...cue, start: cue.start + deltas[i], end: cue.end + deltas[i] }));
  const result = computeLocalCcSyncOffset({ recordedKoCues: rec, referenceCcCues: cc, currentVideoTime: 510 });
  assert.equal(result.ok, false);
  assert.equal(result.reason, 'no_consensus');
  assert.equal(result.anchorCount, 4);
});

test('전체 CC: maxOffsetDeltaSeconds 를 넘는 차이는 앵커로 받지 않는다', () => {
  const cc = makeCues(LINES, 1000);
  const rec = shiftCues(cc, 200);
  const result = computeLocalCcSyncOffset({ recordedKoCues: rec, referenceCcCues: cc, currentVideoTime: 1060 });
  assert.equal(result.ok, false);
  assert.equal(result.anchorCount, 0);
});

test('전체 CC: 현재 위치 주변 큐가 부족하면 창을 넓혀 찾는다', () => {
  const cc = makeCues(LINES, 1000);
  const rec = shiftCues(cc, 7);
  // 큐는 1000~1136초. 1500초에서는 ±90초·±240초 모두 비므로 전체 트랙을 쓴다.
  const result = computeLocalCcSyncOffset({ recordedKoCues: rec, referenceCcCues: cc, currentVideoTime: 1500 });
  assert.equal(result.ok, true, JSON.stringify(result));
  assert.equal(result.suggestedOffset, 7);
});

test('전체 CC: 입력이 비면 이유와 함께 ok:false', () => {
  assert.deepEqual(
    computeLocalCcSyncOffset({ recordedKoCues: [], referenceCcCues: makeCues(LINES, 0), currentVideoTime: 0 }),
    { ok: false, reason: 'no_recorded_cues', anchorCount: 0 },
  );
  assert.deepEqual(
    computeLocalCcSyncOffset({ recordedKoCues: makeCues(LINES, 0), referenceCcCues: [{ start: 1, end: 2, text: '[음악]' }] }),
    { ok: false, reason: 'no_reference_cues', anchorCount: 0 },
  );
});

// ---------------------------------------------------------------- 화면 CC 관찰 기준

test('화면 CC: 광고 32초가 재생 시계에 섞인 경우 3개 관찰로 -32.0 을 제안한다', () => {
  const rec = makeCues(LINES, 1000);
  const observations = [
    { text: LINES[3], effectiveTime: rec[3].start + 32 + 0.1 },
    { text: LINES[3], effectiveTime: rec[3].start + 32 + 0.6 }, // 같은 자막 재폴링
    { text: '[음악]', effectiveTime: rec[3].start + 35 },
    { text: LINES[4], effectiveTime: rec[4].start + 32 },
    { text: `- ${LINES[5]}`, effectiveTime: rec[5].start + 32 - 0.1 },
  ];
  const result = computeLiveDomCcSyncOffset({ observations, recordedKoCues: rec });
  assert.equal(result.ok, true, JSON.stringify(result));
  assert.equal(result.suggestedOffset, -32);
  assert.equal(result.matchCount, 3);
  assert.equal(result.confidence, 'high');
  assert.equal(result.method, 'live_dom_cc');
  assert.equal(displayedTime(rec[4].start + 32, 0, result.suggestedOffset), rec[4].start);
});

test('화면 CC: 2개 관찰과 0 이 아닌 subtitleBaseOffset 에서도 부호가 맞다', () => {
  const rec = makeCues(LINES, 1000);
  const observations = [
    { text: LINES[8], effectiveTime: rec[8].start + 32 },
    { text: LINES[9], effectiveTime: rec[9].start + 32 },
  ];
  const result = computeLiveDomCcSyncOffset({ observations, recordedKoCues: rec, subtitleBaseOffset: -30 });
  assert.equal(result.ok, true, JSON.stringify(result));
  assert.equal(result.rawDeltaSeconds, -32);
  assert.equal(result.suggestedOffset, -2);
  assert.equal(displayedTime(observations[0].effectiveTime, -30, result.suggestedOffset), rec[8].start);
});

test('화면 CC: 유일하고 강한 관찰 1개는 수동 요청에서 single_high 로 받아들인다', () => {
  const rec = makeCues(LINES, 1000);
  const observations = [
    { text: LINES[10], effectiveTime: rec[10].start + 32 },
    { text: LINES[10], effectiveTime: rec[10].start + 33 },
  ];
  const manual = computeLiveDomCcSyncOffset({ observations, recordedKoCues: rec });
  assert.equal(manual.ok, true, JSON.stringify(manual));
  assert.equal(manual.confidence, 'single_high');
  assert.equal(manual.matchCount, 1);
  assert.equal(manual.suggestedOffset, -32);
});

test('화면 CC: 같은 단일 관찰도 자동 싱크(allowSingleStrongMatch:false)에서는 거절한다', () => {
  const rec = makeCues(LINES, 1000);
  const observations = [{ text: LINES[10], effectiveTime: rec[10].start + 32 }];
  const auto = computeLiveDomCcSyncOffset({ observations, recordedKoCues: rec, allowSingleStrongMatch: false });
  assert.equal(auto.ok, false);
  assert.equal(auto.matchCount, 1);
});

test('화면 CC: 깜박임으로 같은 문구가 다시 보여도 관찰 2개로 세지 않는다', () => {
  const rec = makeCues(LINES, 1000);
  const observations = [
    { text: LINES[10], effectiveTime: rec[10].start + 32 },
    { text: '', effectiveTime: rec[10].start + 32.3 },
    { text: LINES[10], effectiveTime: rec[10].start + 32.5 },
  ];
  const result = computeLiveDomCcSyncOffset({ observations, recordedKoCues: rec });
  assert.equal(result.confidence, 'single_high');
  const auto = computeLiveDomCcSyncOffset({ observations, recordedKoCues: rec, allowSingleStrongMatch: false });
  assert.equal(auto.ok, false);
});

test('화면 CC: 반복되는 "안녕하세요" 한 줄은 모호해서 거절한다', () => {
  const rec = [
    { start: 100, end: 101, text: '안녕하세요' },
    ...makeCues(LINES.slice(0, 3), 110),
    { start: 200, end: 201, text: '안녕하세요!' },
    { start: 300, end: 301, text: '- 안녕하세요.' },
  ];
  const result = computeLiveDomCcSyncOffset({
    observations: [{ text: '안녕하세요', effectiveTime: 232 }],
    recordedKoCues: rec,
  });
  assert.equal(result.ok, false);
  assert.equal(result.reason, 'ambiguous_match');
});

test('화면 CC: 8자 이상이라도 녹음에 두 번 나오는 문장은 단독으로 받지 않는다', () => {
  const repeated = '정말 고마워요 잊지 않을게요';
  const rec = [
    { start: 100, end: 102, text: repeated },
    ...makeCues(LINES.slice(0, 3), 110),
    { start: 180, end: 182, text: repeated },
  ];
  const result = computeLiveDomCcSyncOffset({
    observations: [{ text: repeated, effectiveTime: 150 }],
    recordedKoCues: rec,
  });
  assert.equal(result.ok, false);
});

test('화면 CC: Netflix 한 줄이 STT 큐 2개에 걸치면 결합 후보로 맞춘다', () => {
  const rec = [
    ...makeCues(LINES.slice(0, 3), 900),
    { start: 950, end: 951.4, text: '그럼 내일 아침에' },
    { start: 951.6, end: 953.5, text: '다시 만나서 이야기하자' },
    ...makeCues(LINES.slice(3, 6), 960),
  ];
  const observations = [
    { text: '- 그럼 내일 아침에\n다시 만나서 이야기하자', effectiveTime: 950 - 20 },
    { text: LINES[3], effectiveTime: 960 - 20 },
  ];
  const result = computeLiveDomCcSyncOffset({ observations, recordedKoCues: rec });
  assert.equal(result.ok, true, JSON.stringify(result));
  assert.equal(result.suggestedOffset, 20);
  assert.equal(result.matchCount, 2);

  // 결합 줄 하나만 있어도 단일 큐의 부분 일치에 흔들리지 않고 single_high 가 된다.
  const single = computeLiveDomCcSyncOffset({ observations: observations.slice(0, 1), recordedKoCues: rec });
  assert.equal(single.ok, true, JSON.stringify(single));
  assert.equal(single.confidence, 'single_high');
  assert.equal(single.suggestedOffset, 20);
});

test('화면 CC: 검색 반경 밖의 극단적 차이는 전체 녹음에서 한 번 더 찾는다', () => {
  const rec = makeCues(LINES, 1000);
  const observations = [
    { text: LINES[0], effectiveTime: rec[0].start + 300 },
    { text: LINES[1], effectiveTime: rec[1].start + 300 },
  ];
  const result = computeLiveDomCcSyncOffset({ observations, recordedKoCues: rec, maxSearchSeconds: 240 });
  assert.equal(result.ok, true, JSON.stringify(result));
  assert.equal(result.suggestedOffset, -300);
});

test('화면 CC: 효과음·짧은 자막만 있으면 no_usable_observations', () => {
  const rec = makeCues(LINES, 1000);
  const result = computeLiveDomCcSyncOffset({
    observations: [
      { text: '[음악]', effectiveTime: 1000 },
      { text: '(웃음)', effectiveTime: 1002 },
      { text: '네', effectiveTime: 1004 },
    ],
    recordedKoCues: rec,
  });
  assert.deepEqual(result, { ok: false, reason: 'no_usable_observations', matchCount: 0 });
});

test('화면 CC: 녹음에 없는 대사는 no_matches', () => {
  const rec = makeCues(LINES, 1000);
  const result = computeLiveDomCcSyncOffset({
    observations: [{ text: '이 문장은 녹음 어디에도 없습니다', effectiveTime: 1010 }],
    recordedKoCues: rec,
  });
  assert.deepEqual(result, { ok: false, reason: 'no_matches', matchCount: 0 });
});

test('화면 CC: 서로 어긋나는 강한 관찰 2개는 받아들이지 않는다', () => {
  const rec = makeCues(LINES, 1000);
  const observations = [
    { text: LINES[2], effectiveTime: rec[2].start + 10 },
    { text: LINES[12], effectiveTime: rec[12].start - 40 },
  ];
  const result = computeLiveDomCcSyncOffset({ observations, recordedKoCues: rec });
  assert.equal(result.ok, false);
  assert.equal(result.reason, 'conflicting_matches');
  assert.equal(result.matchCount, 2);
});

test('브라우저 전역 JimakuCcSync 로도 노출된다', () => {
  assert.equal(globalThis.JimakuCcSync, ccSync);
});
