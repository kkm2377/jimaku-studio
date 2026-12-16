const test = require("node:test");
const assert = require("node:assert/strict");
const {
  createAdTimelineTracker,
  describeVideoVisibility,
  detectAdPlaybackState,
  isAdSupportedStreamingUrl,
  shouldFinalizeSustainedSilence,
  shouldStopStalledRecording,
  wasResetAfterNearEnd,
} = require("../video-state.js");

function mockVideo({ rect, style = {}, connected = true } = {}) {
  return {
    isConnected: connected,
    getBoundingClientRect() {
      return rect || { left: 0, top: 0, right: 1280, bottom: 720, width: 1280, height: 720 };
    },
    _style: { display: "block", visibility: "visible", opacity: "1", ...style },
  };
}

const env = {
  viewportWidth: 1280,
  viewportHeight: 720,
  getComputedStyle(video) {
    return video._style;
  },
};

test("Prime 상세 화면의 display:none 잔존 video는 숨은 영상이다", () => {
  const visibility = describeVideoVisibility(
    mockVideo({ style: { display: "none" } }),
    env,
  );
  assert.equal(visibility.visible, false);
  assert.equal(visibility.reason, "display_none");
  assert.equal(shouldFinalizeSustainedSilence({
    hasVideo: true,
    visible: visibility.visible,
    effectiveEnded: false,
  }), true);
});

test("크기가 0인 잔존 video도 숨은 영상이다", () => {
  const visibility = describeVideoVisibility(mockVideo({
    rect: { left: 0, top: 0, right: 0, bottom: 0, width: 0, height: 0 },
  }), env);
  assert.equal(visibility.visible, false);
  assert.equal(visibility.reason, "zero_or_tiny_rect");
});

test("보이는 영상이 중간에 일시정지된 경우에는 종료하지 않는다", () => {
  assert.equal(shouldFinalizeSustainedSilence({
    hasVideo: true,
    visible: true,
    effectiveEnded: false,
  }), false);
});

test("보이는 영상이라도 실제 ended 상태이면 종료한다", () => {
  assert.equal(shouldFinalizeSustainedSilence({
    hasVideo: true,
    visible: true,
    effectiveEnded: true,
  }), true);
});

test("영상 요소가 없고 지속 무음이면 종료한다", () => {
  assert.equal(shouldFinalizeSustainedSilence({
    hasVideo: false,
    effectiveEnded: false,
  }), true);
});

test("영상 상태 조회 자체가 실패하면 임의 종료하지 않는다", () => {
  assert.equal(shouldFinalizeSustainedSilence(null), false);
});

test("영상이 멈춘 채 장시간 무음인 녹음은 미완성으로 중단한다", () => {
  const video = {
    hasVideo: true, visible: true, effectiveEnded: false, paused: true,
    currentTime: 44.7, duration: 7642.9,
  };
  assert.equal(shouldFinalizeSustainedSilence(video), false);
  assert.equal(shouldStopStalledRecording(video, {
    consecutiveSilentChunks: 210,
  }), true);
  assert.equal(shouldStopStalledRecording(video, {
    consecutiveSilentChunks: 3,
  }), false);
  assert.equal(shouldStopStalledRecording({ ...video, paused: false }, {
    consecutiveSilentChunks: 210,
  }), false);
  assert.equal(shouldStopStalledRecording({ ...video, currentTime: 3000 }, {
    consecutiveSilentChunks: 210,
  }), true);
  assert.equal(shouldStopStalledRecording(null, {
    consecutiveSilentChunks: 20,
  }), true);
  assert.equal(shouldStopStalledRecording(null, {
    consecutiveSilentChunks: 19,
  }), false);
});

test("끝 부근을 실제 관찰한 뒤 시작 위치에서 멈추면 재생 종료로 판정한다", () => {
  const video = { paused: true, currentTime: 44.7, duration: 7642.9 };
  assert.equal(wasResetAfterNearEnd(video, true), true);
  assert.equal(wasResetAfterNearEnd(video, false), false);
  assert.equal(wasResetAfterNearEnd({ ...video, paused: false }, true), false);
  assert.equal(wasResetAfterNearEnd({ ...video, currentTime: 3000 }, true), false);
});

test("광고형 OTT 스트리밍 도메인(Netflix/TVING)만 지원 대상으로 판별한다", () => {
  assert.equal(isAdSupportedStreamingUrl("https://www.netflix.com/watch/81234567"), true);
  assert.equal(isAdSupportedStreamingUrl("https://www.tving.com/player/E004615360"), true);
  assert.equal(isAdSupportedStreamingUrl("https://www.youtube.com/watch?v=abc"), false);
  assert.equal(isAdSupportedStreamingUrl("https://www.PrimeVideo.com/detail/123"), false);
  assert.equal(isAdSupportedStreamingUrl(""), false);
});

test("광고 재생 상태는 DOM 요소, 배지 텍스트, 보조 비디오, 단기 클립 길이를 기준으로 판별한다", () => {
  const netflixUrl = "https://www.netflix.com/watch/81234567";
  assert.deepEqual(detectAdPlaybackState({
    url: netflixUrl,
    adSkipEnabled: false,
    hasAdUiElement: true,
  }), { isAdPlaying: false, reason: "ad_skip_disabled" });

  assert.deepEqual(detectAdPlaybackState({
    url: "https://www.youtube.com/watch?v=123",
    hasAdUiElement: true,
  }), { isAdPlaying: false, reason: "unsupported_service" });

  assert.deepEqual(detectAdPlaybackState({
    url: netflixUrl,
    hasAdUiElement: true,
  }), { isAdPlaying: true, reason: "ad_ui_element" });

  assert.deepEqual(detectAdPlaybackState({
    url: netflixUrl,
    adBadgeText: "광고 1/2 · 0:14",
  }), { isAdPlaying: true, reason: "ad_badge_text" });

  assert.deepEqual(detectAdPlaybackState({
    url: netflixUrl,
    mainVideoPausedWithSecondaryPlaying: true,
  }), { isAdPlaying: true, reason: "secondary_ad_video" });

  assert.deepEqual(detectAdPlaybackState({
    url: netflixUrl,
    knownMainDuration: 3600,
    activeVideoDuration: 15,
  }), { isAdPlaying: true, reason: "short_ad_clip_duration" });

  assert.deepEqual(detectAdPlaybackState({
    url: netflixUrl,
    knownMainDuration: 3600,
    activeVideoDuration: 120,
  }), { isAdPlaying: true, reason: "short_ad_clip_duration" });

  assert.deepEqual(detectAdPlaybackState({
    url: netflixUrl,
    knownMainDuration: 3600,
    activeVideoDuration: 240,
  }), { isAdPlaying: true, reason: "short_ad_clip_duration" });

  assert.deepEqual(detectAdPlaybackState({
    url: netflixUrl,
    adBadgeText: "광고 3개 중 2번째 · 0:58",
  }), { isAdPlaying: true, reason: "ad_badge_text" });

  assert.deepEqual(detectAdPlaybackState({
    url: netflixUrl,
    adBadgeText: "Ad 2 of 3 · 1:45",
  }), { isAdPlaying: true, reason: "ad_badge_text" });

  assert.deepEqual(detectAdPlaybackState({
    url: netflixUrl,
    knownMainDuration: 3600,
    activeVideoDuration: 3600,
  }), { isAdPlaying: false, reason: "content_playing" });
});

test("광고 중에는 무음 자동 완료나 정체 중단이 발동하지 않는다", () => {
  assert.equal(shouldFinalizeSustainedSilence({
    hasVideo: false,
    effectiveEnded: true,
    isAdPlaying: true,
  }), false);

  assert.equal(shouldStopStalledRecording({
    hasVideo: true,
    visible: true,
    effectiveEnded: false,
    paused: true,
    isAdPlaying: true,
  }, { consecutiveSilentChunks: 250 }), false);
});

test("광고 타임라인 추적기는 본편 복귀 시점과 스트림 합산(stitched) 광고 오프셋을 자동 보정한다", () => {
  const tracker = createAdTimelineTracker();
  const url = "https://www.netflix.com/watch/81234567";

  // 1) 본편 120초 지점 재생 중
  const step1 = tracker.update({ url, currentTime: 120, duration: 3600 }, 1000);
  assert.equal(step1.isAdPlaying, false);
  assert.equal(step1.transition, "NONE");
  assert.equal(step1.effectiveContentTimeSeconds, 120);

  // 2) 15초짜리 별도 광고 진입 (광고 클립 자체 currentTime은 0~15초로 진행)
  const step2 = tracker.update({
    url,
    currentTime: 2,
    duration: 15,
    hasAdUiElement: true,
  }, 2000);
  assert.equal(step2.isAdPlaying, true);
  assert.equal(step2.transition, "AD_ENTERED");
  assert.equal(step2.effectiveContentTimeSeconds, 120);

  // 3) 광고 종료 후 플레이어가 본편 120.5초로 정상 복귀한 경우 (비합산 스트림)
  const step3 = tracker.update({
    url,
    currentTime: 120.5,
    duration: 3600,
    hasAdUiElement: false,
  }, 17000);
  assert.equal(step3.isAdPlaying, false);
  assert.equal(step3.transition, "AD_EXITED");
  assert.equal(step3.skippedAdCount, 1);
  assert.equal(step3.skippedAdDurationSeconds, 15);
  assert.equal(step3.stitchedAdOffsetSeconds, 0);
  assert.equal(step3.effectiveContentTimeSeconds, 120.5);

  // 4) 두 번째 광고 진입 (본편 300초 시점, 30초 동안 진행)
  tracker.update({ url, currentTime: 300, duration: 3600 }, 20000);
  const step4 = tracker.update({
    url,
    currentTime: 310,
    duration: 3630,
    adBadgeText: "Ad 1/1 · 0:20",
  }, 21000);
  assert.equal(step4.isAdPlaying, true);
  assert.equal(step4.transition, "AD_ENTERED");

  // 5) 광고 종료 후 스트림 타임라인에 광고 30초가 합산(stitched)되어 currentTime이 330초로 점프한 경우
  const step5 = tracker.update({
    url,
    currentTime: 330,
    duration: 3630,
  }, 51000);
  assert.equal(step5.isAdPlaying, false);
  assert.equal(step5.transition, "AD_EXITED");
  assert.equal(step5.skippedAdCount, 2);
  assert.equal(step5.stitchedAdOffsetSeconds, 30);
  assert.equal(step5.effectiveContentTimeSeconds, 300);
});

test("연속 광고(1분짜리 3개 연속 재생 및 2분 광고)와 광고 간 로딩 공백에서도 끊김 없이 광고 상태를 유지한다", () => {
  const tracker = createAdTimelineTracker();
  const url = "https://www.netflix.com/watch/81234567";

  // 본편 600초(10분) 재생 중
  tracker.update({ url, currentTime: 600, duration: 3600 }, 1000);

  // 1번째 60초 광고 시작
  const ad1 = tracker.update({
    url,
    currentTime: 1,
    duration: 60,
    adBadgeText: "광고 1/3 · 0:59",
  }, 2000);
  assert.equal(ad1.isAdPlaying, true);
  assert.equal(ad1.transition, "AD_ENTERED");
  assert.equal(ad1.effectiveContentTimeSeconds, 600);

  // 1번째 광고 -> 2번째 광고 넘어가는 찰나: 배지가 잠시 사라지고 duration이 0(버퍼링)이 되더라도 AD_EXITED 오판 금지
  const gap12 = tracker.update({
    url,
    currentTime: 0,
    duration: 0,
    hasAdUiElement: false,
    adBadgeText: "",
  }, 62000);
  assert.equal(gap12.isAdPlaying, true);
  assert.equal(gap12.transition, "NONE");
  assert.equal(gap12.reason, "ad_pod_transition_hold");
  assert.equal(gap12.effectiveContentTimeSeconds, 600);

  // 2번째 120초(2분) 광고 재생 (DOM 배지가 없더라도 duration 120 < 300으로 계속 광고 유지)
  const ad2 = tracker.update({
    url,
    currentTime: 45,
    duration: 120,
    hasAdUiElement: false,
  }, 107000);
  assert.equal(ad2.isAdPlaying, true);
  assert.equal(ad2.transition, "NONE");
  assert.equal(ad2.effectiveContentTimeSeconds, 600);

  // 3번째 60초 광고 재생
  const ad3 = tracker.update({
    url,
    currentTime: 10,
    duration: 60,
    adBadgeText: "광고 3개 중 3번째 · 0:50",
  }, 192000);
  assert.equal(ad3.isAdPlaying, true);
  assert.equal(ad3.transition, "NONE");

  // 총 240초(4분)의 연속 광고가 모두 끝나고 본편(duration 3600, currentTime 600.2)으로 복귀
  const resumed = tracker.update({
    url,
    currentTime: 600.2,
    duration: 3600,
    hasAdUiElement: false,
  }, 242000);
  assert.equal(resumed.isAdPlaying, false);
  assert.equal(resumed.transition, "AD_EXITED");
  assert.equal(resumed.skippedAdCount, 1);
  assert.equal(resumed.skippedAdDurationSeconds, 240);
  assert.equal(resumed.effectiveContentTimeSeconds, 600.2);

  // 포스트롤 광고 후 영상이 종료되어 duration=0 이 25초 넘게 지속되면 무한 대기하지 않고 AD_EXITED로 해제
  tracker.update({ url, currentTime: 700, duration: 60, adBadgeText: "광고 1/1 · 0:30" }, 300000);
  const holdStart = tracker.update({ url, currentTime: 0, duration: 0, hasAdUiElement: false }, 330000);
  assert.equal(holdStart.isAdPlaying, true);
  assert.equal(holdStart.reason, "ad_pod_transition_hold");
  const holdExpired = tracker.update({ url, currentTime: 0, duration: 0, hasAdUiElement: false }, 360000);
  assert.equal(holdExpired.isAdPlaying, false);
  assert.equal(holdExpired.transition, "AD_EXITED");
});

test("비합산 광고(CSAI)에서 배지가 늦게 사라지거나 전환 직전 duration=0이 되어도 자막 오프셋이 영구 틀어지지 않는다", () => {
  const tracker = createAdTimelineTracker();
  const url = "https://www.netflix.com/watch/81234567";

  // 1) 본편 400초 재생 중
  tracker.update({ url, currentTime: 400, duration: 3600 }, 1000);

  // 2) 광고 진입 직전 스트림 전환 찰나 duration=0, currentTime=0 → lastContentTimeSeconds(400) 보존
  const swapBlip = tracker.update({ url, currentTime: 0, duration: 0 }, 1500);
  assert.equal(swapBlip.isAdPlaying, false);
  assert.equal(swapBlip.effectiveContentTimeSeconds, 400);
  assert.equal(tracker.getState().lastContentTimeSeconds, 400);

  // 3) 6초짜리 짧은 광고 진입 후 본편 복귀했는데 광고 배지가 5초 늦게 사라진 상황 (duration은 3600 그대로)
  tracker.update({ url, currentTime: 2, duration: 6, hasAdUiElement: true }, 2000);
  const resumedLateBadge = tracker.update({
    url,
    currentTime: 405,
    duration: 3600,
    hasAdUiElement: false,
  }, 8500);
  assert.equal(resumedLateBadge.transition, "AD_EXITED");
  assert.equal(resumedLateBadge.stitchedAdOffsetSeconds, 0);
  assert.equal(resumedLateBadge.effectiveContentTimeSeconds, 405);
});

test("합산 광고(SSAI)에서는 배지 지연 오차 대신 duration 증가분을 사용하고, 광고 이전으로 되감으면 오프셋을 제외한다", () => {
  const tracker = createAdTimelineTracker();
  const url = "https://www.tving.com/player/E004615360";

  // 본편 300초 재생 (길이 3600)
  tracker.update({ url, currentTime: 300, duration: 3600 }, 10000);

  // 30초 합산 광고 진입 (스트림 길이 3630으로 증가)
  tracker.update({ url, currentTime: 305, duration: 3630, adBadgeText: "광고 1/1 · 0:25" }, 11000);

  // 광고 종료 후 배지가 2.5초 늦게 사라져 rawCurrentTime=332.5 시점에 AD_EXITED 발생
  const resumed = tracker.update({ url, currentTime: 332.5, duration: 3630 }, 43500);
  assert.equal(resumed.transition, "AD_EXITED");
  // 노이즈 섞인 32.5초 대신 정확한 durationDelta 30초만 차감
  assert.equal(resumed.stitchedAdOffsetSeconds, 30);
  assert.equal(resumed.effectiveContentTimeSeconds, 302.5);

  // 광고 이전(150초)으로 되감으면 뒤쪽 광고의 30초 오프셋을 빼지 않음
  const soughtBack = tracker.update({ url, currentTime: 150, duration: 3630 }, 45000);
  assert.equal(soughtBack.stitchedAdOffsetSeconds, 0);
  assert.equal(soughtBack.effectiveContentTimeSeconds, 150);

  // 다시 광고 이후(400초)로 이동하면 30초 오프셋이 정상 적용됨
  const soughtForward = tracker.update({ url, currentTime: 400, duration: 3630 }, 46000);
  assert.equal(soughtForward.stitchedAdOffsetSeconds, 30);
  assert.equal(soughtForward.effectiveContentTimeSeconds, 370);
});


// ─── 광고 뒤 싱크: 같은 타임라인에 이어 붙는 광고(넷플릭스) ───

test("넷플릭스: 영상 길이가 늘지 않아도 광고 동안 흐른 영상 시각만큼 뺀다", () => {
  const tracker = createAdTimelineTracker();
  const url = "https://www.netflix.com/watch/81234567";

  tracker.update({ url, currentTime: 600, duration: 3600 }, 100000);
  tracker.update({ url, currentTime: 600.9, duration: 3600 }, 100900);
  // 광고 표시가 뜬 순간의 영상 시각은 601.0 이다. 광고 30.2초가 같은 타임라인에서 흐른다.
  const entered = tracker.update({ url, currentTime: 601, duration: 3600, hasAdUiElement: true }, 101000);
  assert.equal(entered.transition, "AD_ENTERED");
  tracker.update({ url, currentTime: 615, duration: 3600, hasAdUiElement: true }, 115000);

  const resumed = tracker.update({ url, currentTime: 631.2, duration: 3600 }, 131200);
  assert.equal(resumed.transition, "AD_EXITED");
  assert.equal(resumed.stitchedAdOffsetSeconds, 30.2);
  assert.equal(resumed.effectiveContentTimeSeconds, 601);
  assert.equal(resumed.adBreak.source, "advance");

  // 이후 본편은 계속 30.2초를 뺀 시각으로 본다.
  const later = tracker.update({ url, currentTime: 700, duration: 3600 }, 200000);
  assert.equal(later.effectiveContentTimeSeconds, 669.8);
});

test("티빙은 영상 길이가 늘지 않으면 광고 시간을 빼지 않는다", () => {
  const tracker = createAdTimelineTracker();
  const url = "https://www.tving.com/player/E004615360";

  tracker.update({ url, currentTime: 600, duration: 3600 }, 100000);
  tracker.update({ url, currentTime: 601, duration: 3600, hasAdUiElement: true }, 101000);
  const resumed = tracker.update({ url, currentTime: 631.2, duration: 3600 }, 131200);
  assert.equal(resumed.transition, "AD_EXITED");
  assert.equal(resumed.stitchedAdOffsetSeconds, 0);
  assert.equal(resumed.effectiveContentTimeSeconds, 631.2);
});

test("광고 표시가 바뀐 순간의 표본이 있으면 그 시각을 광고 경계로 쓴다", () => {
  const tracker = createAdTimelineTracker();
  const url = "https://www.netflix.com/watch/81234567";

  tracker.update({ url, currentTime: 600, duration: 3600 }, 100000);
  // 표시는 100400 에 나타났지만(영상 시각 600.4) 확인은 0.6초 늦었다.
  tracker.update({
    url,
    currentTime: 601,
    duration: 3600,
    hasAdUiElement: true,
    transitionHint: { present: true, rawTimeSeconds: 600.4, durationSeconds: 3600, atMs: 100400 },
  }, 101000);
  // 표시는 130400 에 사라졌고(영상 시각 630.4) 확인은 0.6초 늦었다.
  const resumed = tracker.update({
    url,
    currentTime: 631,
    duration: 3600,
    transitionHint: { present: false, rawTimeSeconds: 630.4, durationSeconds: 3600, atMs: 130400 },
  }, 131000);
  assert.equal(resumed.transition, "AD_EXITED");
  assert.equal(resumed.stitchedAdOffsetSeconds, 30);
  assert.equal(resumed.effectiveContentTimeSeconds, 601);
  assert.equal(resumed.adDurationSeconds, 30);
});

test("오래된 표본이나 본편 타임라인이 아닌 표본은 쓰지 않는다", () => {
  const tracker = createAdTimelineTracker();
  const url = "https://www.netflix.com/watch/81234567";

  tracker.update({ url, currentTime: 600, duration: 3600 }, 100000);
  tracker.update({
    url,
    currentTime: 601,
    duration: 3600,
    hasAdUiElement: true,
    // 5초 전 표본: 너무 오래됐다.
    transitionHint: { present: true, rawTimeSeconds: 596, durationSeconds: 3600, atMs: 96000 },
  }, 101000);
  const resumed = tracker.update({
    url,
    currentTime: 631,
    duration: 3600,
    // 짧은 광고 영상에서 잰 표본: 본편 타임라인이 아니다.
    transitionHint: { present: false, rawTimeSeconds: 29.5, durationSeconds: 30, atMs: 130900 },
  }, 131000);
  assert.equal(resumed.stitchedAdOffsetSeconds, 30);
  assert.equal(resumed.effectiveContentTimeSeconds, 601);
});

test("광고 중에 영상을 멈춰 둬도 재생된 시간으로 광고 길이를 본다", () => {
  const tracker = createAdTimelineTracker();
  const url = "https://www.netflix.com/watch/81234567";

  tracker.update({ url, currentTime: 600, duration: 3600 }, 100000);
  tracker.update({ url, currentTime: 601, duration: 3600, hasAdUiElement: true, paused: false }, 101000);
  // 광고 10초 지점에서 2분간 멈춘다.
  tracker.update({ url, currentTime: 611, duration: 3600, hasAdUiElement: true, paused: true }, 111000);
  tracker.update({ url, currentTime: 611, duration: 3600, hasAdUiElement: true, paused: true }, 231000);
  tracker.update({ url, currentTime: 611.3, duration: 3600, hasAdUiElement: true, paused: false }, 231300);

  const resumed = tracker.update({ url, currentTime: 631, duration: 3600, paused: false }, 251000);
  assert.equal(resumed.transition, "AD_EXITED");
  assert.equal(resumed.stitchedAdOffsetSeconds, 30);
  assert.equal(resumed.effectiveContentTimeSeconds, 601);
});

test("광고가 본편과 다른 짧은 영상으로 재생되면 넷플릭스라도 빼지 않는다", () => {
  const tracker = createAdTimelineTracker();
  const url = "https://www.netflix.com/watch/81234567";

  tracker.update({ url, currentTime: 600, duration: 3600 }, 100000);
  tracker.update({ url, currentTime: 3, duration: 30, hasAdUiElement: true }, 101000);
  const resumed = tracker.update({ url, currentTime: 620, duration: 3600 }, 131000);
  assert.equal(resumed.transition, "AD_EXITED");
  assert.equal(resumed.stitchedAdOffsetSeconds, 0);
  assert.equal(resumed.effectiveContentTimeSeconds, 620);
});

test("같은 광고 구간을 다시 지나가도 두 번 빼지 않는다", () => {
  const tracker = createAdTimelineTracker();
  const url = "https://www.netflix.com/watch/81234567";

  tracker.update({ url, currentTime: 600, duration: 3600 }, 100000);
  tracker.update({ url, currentTime: 601, duration: 3600, hasAdUiElement: true }, 101000);
  tracker.update({ url, currentTime: 631, duration: 3600 }, 131000);

  // 광고 앞으로 되감았다가 같은 광고를 다시 본다.
  const rewound = tracker.update({ url, currentTime: 590, duration: 3600 }, 200000);
  assert.equal(rewound.effectiveContentTimeSeconds, 590);
  tracker.update({ url, currentTime: 600.5, duration: 3600 }, 210500);
  tracker.update({ url, currentTime: 601, duration: 3600, hasAdUiElement: true }, 211000);
  const again = tracker.update({ url, currentTime: 631, duration: 3600 }, 241000);
  assert.equal(again.transition, "AD_EXITED");
  assert.equal(again.adBreak.source, "unverified");
  assert.equal(again.stitchedAdOffsetSeconds, 30);
  assert.equal(again.effectiveContentTimeSeconds, 601);
  assert.equal(tracker.getState().stitchedAdBreaks.length, 1);
});

test("본편을 보기 전에 나온 광고(프리롤)는 길이를 추정하지 않는다", () => {
  const tracker = createAdTimelineTracker();
  const url = "https://www.netflix.com/watch/81234567";

  tracker.update({ url, currentTime: 2, duration: 3600, hasAdUiElement: true }, 100000);
  const resumed = tracker.update({ url, currentTime: 30, duration: 3600 }, 128000);
  assert.equal(resumed.transition, "AD_EXITED");
  assert.equal(resumed.stitchedAdOffsetSeconds, 0);
  assert.equal(resumed.effectiveContentTimeSeconds, 30);
});

test("파일럿의 898초 광고 영상에 임시로 붙인 보정을 6667초 본편에 적용하지 않는다", () => {
  const tracker = createAdTimelineTracker();
  const url = "https://www.netflix.com/watch/81234567";
  const short = { url, duration: 898.689 };
  const movie = { url, duration: 6667.243, movieClock: { position: 1044, duration: 6667.243 } };

  tracker.update({ ...short, currentTime: 0 }, 0);
  tracker.update({ ...short, currentTime: 0.006, hasAdUiElement: true }, 6);
  tracker.update({ ...short, currentTime: 31.210 }, 31210);
  const main = tracker.update({ ...movie, currentTime: 1044 }, 40000);
  assert.equal(main.effectiveContentTimeSeconds, 1044);
  assert.equal(main.stitchedAdOffsetSeconds, 0);

  tracker.update({ ...short, currentTime: 0.011, hasAdUiElement: true }, 41000);
  const badgeGone = tracker.update({ ...short, currentTime: 15.970 }, 57000);
  assert.equal(badgeGone.transition, "AD_EXITED");
  assert.equal(badgeGone.effectiveContentTimeSeconds, 1044);
  const resumed = tracker.update({ ...movie, movieClock: null, currentTime: 1044.25 }, 57250);
  assert.equal(badgeGone.adBreak.source, "player");
  assert.equal(badgeGone.adBreak.appliedSeconds, 0);
  assert.equal(resumed.effectiveContentTimeSeconds, 1044.25);
});

test("같은 길이의 영상도 본편 슬라이더가 1044초이고 광고 시계가 0초이면 구별한다", () => {
  const tracker = createAdTimelineTracker();
  const sample = { url: "https://www.netflix.com/watch/81234567", duration: 6667,
    movieClock: { position: 1044, duration: 6667 } };
  tracker.update({ ...sample, currentTime: 1044 }, 0);
  tracker.update({ ...sample, currentTime: 0.01, hasAdUiElement: true }, 100);
  const exited = tracker.update({ ...sample, currentTime: 16, movieClock: null }, 16100);
  assert.equal(exited.transition, "AD_EXITED");
  assert.equal(exited.adBreak.source, "player");
  assert.equal(exited.adBreak.entryMovieSeconds, 1044);
  assert.equal(exited.effectiveContentTimeSeconds, 1044);
  const resumed = tracker.update({ ...sample, movieClock: null, currentTime: 1044.3 }, 16400);
  assert.equal(resumed.effectiveContentTimeSeconds, 1044.3);
});

test("광고 뒤에도 영상 시계가 0부터 흐르면 탐색 막대의 본편 시각을 이어 간다", () => {
  const tracker = createAdTimelineTracker();
  const sample = { url: "https://www.netflix.com/watch/81234567", duration: 6667.244 };
  const at = (position) => ({ position, duration: 6667.243 });
  tracker.update({ ...sample, currentTime: 0, movieClock: at(2075.448) }, 0);
  tracker.update({ ...sample, currentTime: 0.01, hasAdUiElement: true }, 10);
  const exited = tracker.update({ ...sample, currentTime: 16.279 }, 16279);
  assert.equal(exited.effectiveContentTimeSeconds, 2075.448);
  assert.equal(exited.adBreak.source, "player");
  assert.equal(tracker.update({ ...sample, currentTime: 17.279 }, 17279).effectiveContentTimeSeconds, 2076.448);
  const resynced = tracker.update({ ...sample, currentTime: 32.945, movieClock: at(2103.638) }, 32945);
  assert.equal(resynced.effectiveContentTimeSeconds, 2103.638);
  assert.equal(tracker.update({ ...sample, currentTime: 34.945 }, 34945).effectiveContentTimeSeconds, 2105.638);
  tracker.reset();
  assert.equal(tracker.update({ ...sample, currentTime: 6 }, 36000).effectiveContentTimeSeconds, 6);
});

test("넷플릭스 탐색 막대가 계속 숨겨져도 32초 광고 전의 본편 위치를 보존한다", () => {
  const tracker = createAdTimelineTracker();
  const sample = { url: "https://www.netflix.com/watch/81234567", duration: 3600, movieClock: null };
  tracker.update({ ...sample, currentTime: 1800 }, 1000);
  tracker.update({ ...sample, currentTime: 0, duration: 32, hasAdUiElement: true }, 1100);

  const exited = tracker.update({ ...sample, currentTime: 32 }, 33100);
  assert.equal(exited.transition, "AD_EXITED");
  assert.equal(exited.adBreak.entryMovieSeconds, 1800);
  assert.equal(exited.effectiveContentTimeSeconds, 1800);
  assert.equal(exited.stitchedAdOffsetSeconds, 0);
});

test("넷플릭스 광고 종료 때 감지한 영상 시계가 0초 부근으로 돌아가도 본편 위치가 이어진다", () => {
  const tracker = createAdTimelineTracker();
  const sample = { url: "https://www.netflix.com/watch/81234567", duration: 3600, movieClock: null };
  tracker.update({ ...sample, currentTime: 1800 }, 1000);
  tracker.update({ ...sample, currentTime: 1800, hasAdUiElement: true }, 1100);

  const exited = tracker.update({ ...sample, currentTime: 32 }, 33100);
  assert.equal(exited.transition, "AD_EXITED");
  assert.equal(exited.adBreak.source, "player");
  assert.equal(exited.effectiveContentTimeSeconds, 1800);

  const resumed = tracker.update({ ...sample, currentTime: 0.1 }, 33300);
  assert.equal(resumed.effectiveContentTimeSeconds, 1800.1);
  assert.equal(resumed.stitchedAdOffsetSeconds, 0);
  assert.equal(tracker.update({ ...sample, currentTime: 1.1 }, 34300).effectiveContentTimeSeconds, 1801.1);
});

test("광고 뒤 영상 시계를 복구한 후 탐색 막대가 나타나면 본편 위치를 즉시 보정한다", () => {
  const tracker = createAdTimelineTracker();
  const sample = { url: "https://www.netflix.com/watch/81234567", duration: 3600, movieClock: null };
  tracker.update({ ...sample, currentTime: 1800 }, 1000);
  tracker.update({ ...sample, currentTime: 0, hasAdUiElement: true }, 1100);
  tracker.update({ ...sample, currentTime: 32 }, 33100);
  assert.equal(tracker.update({ ...sample, currentTime: 0.1 }, 33300).effectiveContentTimeSeconds, 1800.1);

  const withSlider = tracker.update({
    ...sample,
    currentTime: 0.3,
    movieClock: { position: 1801.5, duration: 3600 },
  }, 33500);
  assert.equal(withSlider.effectiveContentTimeSeconds, 1801.5);
  assert.equal(tracker.update({ ...sample, currentTime: 1.3 }, 34500).effectiveContentTimeSeconds, 1802.5);
});

test("광고 직후에는 직전 본편 위치와 5초 이내인 절대 시계로 복귀한다", () => {
  const tracker = createAdTimelineTracker();
  const sample = { url: "https://www.netflix.com/watch/81234567", duration: 3600, movieClock: null };
  tracker.update({ ...sample, currentTime: 1800, movieClock: { position: 1800, duration: 3600 } }, 1000);
  tracker.update({ ...sample, currentTime: 0, hasAdUiElement: true }, 1100);
  tracker.update({ ...sample, currentTime: 32 }, 33100);

  const resumed = tracker.update({ ...sample, currentTime: 1804.5 }, 33300);
  assert.equal(resumed.effectiveContentTimeSeconds, 1804.5);
  assert.equal(resumed.stitchedAdOffsetSeconds, 0);
});

test("별도 광고 영상이 재생되면 영상 길이가 늘어도 합산 오프셋을 추가하지 않는다", () => {
  const tracker = createAdTimelineTracker();
  const sample = { url: "https://www.netflix.com/watch/81234567", duration: 3600, movieClock: null };
  tracker.update({ ...sample, currentTime: 1800 }, 1000);
  tracker.update({ ...sample, currentTime: 1800, mainVideoPausedWithSecondaryPlaying: true }, 1100);

  const exited = tracker.update({ ...sample, duration: 3632, currentTime: 1832 }, 33100);
  assert.equal(exited.transition, "AD_EXITED");
  assert.equal(exited.adBreak.sawSeparateClip, true);
  assert.equal(exited.adBreak.appliedSeconds, 0);
  assert.equal(exited.stitchedAdOffsetSeconds, 0);
  assert.equal(exited.effectiveContentTimeSeconds, 1832);
});

test("본편 관찰 없이 시작한 프리롤에는 광고 진입 위치를 만들지 않는다", () => {
  const tracker = createAdTimelineTracker();
  const sample = { url: "https://www.netflix.com/watch/81234567", movieClock: null };
  tracker.update({ ...sample, currentTime: 0, duration: 32, hasAdUiElement: true }, 1000);

  const exited = tracker.update({ ...sample, currentTime: 0.2, duration: 3600 }, 33200);
  assert.equal(exited.transition, "AD_EXITED");
  assert.equal(exited.adBreak.entryMovieSeconds, null);
  assert.equal(exited.stitchedAdOffsetSeconds, 0);
  assert.equal(exited.effectiveContentTimeSeconds, 0.2);
});

test("되감은 뒤 작품 위치와 원시 구간이 모두 일치하면 같은 광고로 확인한다", () => {
  const tracker = createAdTimelineTracker();
  const sample = { url: "https://www.netflix.com/watch/81234567", duration: 3600 };
  const movieClock = { position: 601, duration: 3600 };
  for (const start of [10000, 60000]) {
    tracker.update({ ...sample, currentTime: 600, movieClock: { ...movieClock, position: 600 } }, start);
    tracker.update({ ...sample, currentTime: 601, movieClock, hasAdUiElement: true }, start + 1000);
    const result = tracker.update({ ...sample, currentTime: 631, movieClock }, start + 31000);
    assert.equal(result.adBreak.source, start === 10000 ? "advance" : "known");
    assert.equal(result.effectiveContentTimeSeconds, 601);
    assert.equal(result.stitchedAdOffsetSeconds, 30);
  }
});

test("광고 보호를 끄면 탐색 막대의 6.5초 차이와 광고 보정이 즉시 사라진다", () => {
  const tracker = createAdTimelineTracker();
  const video = { url: "https://www.netflix.com/watch/1", duration: 5400 };
  tracker.update({ ...video, currentTime: 100, movieClock: { position: 93.5, duration: 5400 } }, 0);
  const off = tracker.update({ ...video, currentTime: 101, adSkipEnabled: false }, 1000);
  assert.equal(off.effectiveContentTimeSeconds, 101);
  assert.equal(tracker.update({ ...video, currentTime: 102 }, 2000).effectiveContentTimeSeconds, 102);
  tracker.update({ ...video, currentTime: 103, hasAdUiElement: true }, 3000);
  const resumed = tracker.update({ ...video, currentTime: 125, adSkipEnabled: false }, 25000);
  assert.equal(resumed.transition, "AD_EXITED");
  assert.equal(resumed.stitchedAdOffsetSeconds, 0);
  assert.equal(resumed.effectiveContentTimeSeconds, 125);
  assert.equal(tracker.update({ ...video, currentTime: 126, adSkipEnabled: false }, 26000).transition, "NONE");
});
