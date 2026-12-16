(function initJimakuVideoState(root, factory) {
  const api = factory();
  root.JimakuVideoState = api;
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function createVideoStateApi() {
  "use strict";

  function describeVideoVisibility(video, environment = {}) {
    if (!video || video.isConnected === false) {
      return { visible: false, reason: "detached" };
    }

    const getStyle = environment.getComputedStyle
      || (typeof globalThis.getComputedStyle === "function"
        ? globalThis.getComputedStyle.bind(globalThis)
        : null);
    const style = getStyle ? getStyle(video) : {};
    const rect = typeof video.getBoundingClientRect === "function"
      ? video.getBoundingClientRect()
      : { width: 0, height: 0, left: 0, top: 0, right: 0, bottom: 0 };
    const viewportWidth = Number(environment.viewportWidth ?? globalThis.innerWidth ?? 0);
    const viewportHeight = Number(environment.viewportHeight ?? globalThis.innerHeight ?? 0);
    const displayHidden = style.display === "none";
    const visibilityHidden = style.visibility === "hidden" || style.visibility === "collapse";
    const transparent = Number.parseFloat(style.opacity ?? "1") <= 0.01;
    const largeEnough = Number(rect.width || 0) >= 160 && Number(rect.height || 0) >= 90;
    const intersectsViewport = (
      Number(rect.right || 0) > 0
      && Number(rect.bottom || 0) > 0
      && Number(rect.left || 0) < viewportWidth
      && Number(rect.top || 0) < viewportHeight
    );
    const visible = !displayHidden
      && !visibilityHidden
      && !transparent
      && largeEnough
      && intersectsViewport;

    let reason = "visible";
    if (displayHidden) reason = "display_none";
    else if (visibilityHidden) reason = "visibility_hidden";
    else if (transparent) reason = "transparent";
    else if (!largeEnough) reason = "zero_or_tiny_rect";
    else if (!intersectsViewport) reason = "outside_viewport";

    return {
      visible,
      reason,
      width: Number(rect.width || 0),
      height: Number(rect.height || 0),
    };
  }

  // 타임라인 탐색 바의 단순 마커([data-uia="ad-break-indicator"])는 본편 재생 중
  // 마우스 이동만으로도 노출되므로 제외하고, 실제 광고 안내 컨테이너·배지만 감시합니다.
  const AD_UI_SELECTORS = [
    '[data-uia="ads-info-container"]',
    '[data-uia^="ads-info-"]',
    ".watch-video--ads-info-container",
    ".PlayerControlsNeo__ad-info",
    '[data-testid="ad-badge"]',
  ];
  const MAX_AD_TRANSITION_HOLD_MS = 25000;

  function isAdSupportedStreamingUrl(rawUrl) {
    if (!rawUrl || typeof rawUrl !== "string") return false;
    try {
      const parsed = new URL(rawUrl);
      const host = parsed.hostname.toLowerCase();
      return (
        host === "netflix.com"
        || host.endsWith(".netflix.com")
        || host === "tving.com"
        || host.endsWith(".tving.com")
      );
    } catch (_error) {
      return false;
    }
  }

  function detectAdPlaybackState(snapshot = {}) {
    if (snapshot.adSkipEnabled === false) {
      return { isAdPlaying: false, reason: "ad_skip_disabled" };
    }
    if (!isAdSupportedStreamingUrl(snapshot.url)) {
      return { isAdPlaying: false, reason: "unsupported_service" };
    }
    if (snapshot.hasAdUiElement === true) {
      return { isAdPlaying: true, reason: "ad_ui_element" };
    }
    const badgeText = String(snapshot.adBadgeText || "").trim();
    if (
      badgeText
      && /^(?:광고|ads?\b).*(\d+\s*\/\s*\d+|\d+\s*개\s*중\s*\d+|\d+\s*of\s*\d+|\d+:\d{2})/i.test(badgeText)
    ) {
      return { isAdPlaying: true, reason: "ad_badge_text" };
    }
    if (snapshot.mainVideoPausedWithSecondaryPlaying === true) {
      return { isAdPlaying: true, reason: "secondary_ad_video" };
    }
    const knownMainDuration = Number(snapshot.knownMainDuration) || 0;
    const activeDuration = Number(snapshot.activeVideoDuration) || 0;
    if (knownMainDuration >= 300 && activeDuration > 0 && activeDuration < 300) {
      return { isAdPlaying: true, reason: "short_ad_clip_duration" };
    }
    return { isAdPlaying: false, reason: "content_playing" };
  }

  // 넷플릭스에서는 같은 영상 시계에 광고가 이어지는 경우도 있습니다.
  function isStitchedTimelineService(rawUrl) {
    if (!rawUrl || typeof rawUrl !== "string") return false;
    try {
      const host = new URL(rawUrl).hostname.toLowerCase();
      return host === "netflix.com" || host.endsWith(".netflix.com");
    } catch (_error) {
      return false;
    }
  }

  const AD_TRANSITION_HINT_MAX_AGE_MS = 2000;
  const POST_AD_HANDOFF_MS = 10000;

  function _round3(value) {
    return Math.round(value * 1000) / 1000;
  }

  function createAdTimelineTracker() {
    let phase = "CONTENT";
    let knownMainDuration = 0;
    let preAdMainDuration = 0;
    let lastContentTimeSeconds = 0;
    // 본편 타임라인에서 마지막으로 본 영상 시각(광고 보정 전)과 그때의 시계입니다.
    let lastContentRawSeconds = null;
    let lastContentObservedAtMs = null;
    let adEnteredAtMs = null;
    // 광고가 시작된 영상 시각(광고 보정 전)입니다. 본편을 본 적이 없으면 null 입니다.
    let adEntryRawSeconds = null;
    let adEntryMovieSeconds = null;
    let adEntryMovieFromPlayer = false;
    let movieDurationSeconds = 0;
    let movieAnchor = null;
    let lastSliderPosition = null;
    let postAdHandoffUntilMs = null;
    let adUsesLocalClock = false;
    let adUsedEntryHint = false;
    // 광고가 본편과 다른 짧은 영상으로 재생됐는지입니다.
    let adSawSeparateClip = false;
    // 광고 중 영상이 멈춰 있던 시간입니다. 광고 길이는 재생된 시간으로 봅니다.
    let adPausedMs = 0;
    let adLastObservedAtMs = null;
    let adLastObservedPaused = false;
    let zeroDurationHoldSinceMs = null;
    let stitchedAdOffsetSeconds = 0;
    let stitchedAdBreaks = [];
    let skippedAdCount = 0;
    let skippedAdDurationSeconds = 0;

    // 영상 길이가 작품 전체 길이의 절반 미만이면 부분 영상의 시계로 봅니다.
    function _isPartialMovieStream(duration) {
      return duration > 0 && duration < movieDurationSeconds / 2;
    }

    function _usesLocalClock(raw, duration) {
      return _isPartialMovieStream(duration)
        || (adEntryMovieSeconds !== null && raw + 5 < adEntryMovieSeconds);
    }

    function _computeStitchedOffsetAt(rawCurrentTime, currentDuration) {
      if (stitchedAdBreaks.length === 0) return 0;
      // 플레이어가 스트림 길이를 원래 본편 길이로 되돌린 경우 누적 합산 오프셋을 초기화합니다.
      if (preAdMainDuration >= 300 && currentDuration >= 300 && currentDuration <= preAdMainDuration - stitchedAdOffsetSeconds + 2) {
        stitchedAdBreaks = [];
        stitchedAdOffsetSeconds = 0;
        return 0;
      }
      let offset = 0;
      for (const brk of stitchedAdBreaks) {
        if (rawCurrentTime >= brk.streamStart) {
          offset += brk.offsetDelta;
        }
      }
      return Math.round(offset * 1000) / 1000;
    }

    // 탐색 막대가 사라진 동안에는 마지막 본편 위치에서 영상 시계의 경과만큼 진행합니다.
    function _movieTime(raw, offset, nowMs, sliderPosition, { resumePosition = null, withinHandoff = false } = {}) {
      const base = raw - offset;
      if (resumePosition !== null || (sliderPosition !== null && sliderPosition !== lastSliderPosition)) {
        movieAnchor = { base, position: sliderPosition ?? resumePosition };
        if (sliderPosition !== null) postAdHandoffUntilMs = null;
      } else if (movieAnchor && !_continuesContent(raw, nowMs, false)) {
        if (withinHandoff && base < movieAnchor.base - 2 && raw <= 5) {
          // 새 영상 시계가 0에서 시작한 뒤 흐른 시간도 본편 위치에 더합니다.
          movieAnchor = { base, position: lastContentTimeSeconds + raw };
        } else if (Math.abs(raw - lastContentTimeSeconds) <= (withinHandoff ? 5 : 2)) {
          // 절대 시각을 쓰는 본편 영상으로 돌아왔습니다.
          movieAnchor = { base, position: raw };
          postAdHandoffUntilMs = null;
        }
      }
      lastSliderPosition = sliderPosition;
      const seconds = movieAnchor ? movieAnchor.position + (base - movieAnchor.base) : base;
      return Math.max(0, _round3(seconds));
    }

    // 광고 표시가 나타나거나 사라진 순간에 잰 표본입니다.
    // 방금 잰 것이고 본편 타임라인에서 잰 것일 때만 씁니다.
    function _usableHint(hint, expectedPresent, nowMs) {
      if (!hint || hint.present !== expectedPresent) return null;
      const rawTimeSeconds = Number(hint.rawTimeSeconds);
      const atMs = Number(hint.atMs);
      if (!Number.isFinite(rawTimeSeconds) || !Number.isFinite(atMs)) return null;
      if (atMs > nowMs || nowMs - atMs > AD_TRANSITION_HINT_MAX_AGE_MS) return null;
      if (!(Number(hint.durationSeconds) >= 300)) return null;
      return { rawTimeSeconds: Math.max(0, rawTimeSeconds), atMs };
    }

    // 마지막 본편 관찰에서 그대로 이어진 시각인지 봅니다(탐색이나 영상 교체가 아닌지).
    // 표본은 마지막 본편 관찰보다 조금 앞선 시각일 수 있어 뒤쪽 여유를 더 줍니다.
    function _continuesContent(rawSeconds, atMs, isHint) {
      if (lastContentRawSeconds === null || lastContentObservedAtMs === null) return false;
      const advance = rawSeconds - lastContentRawSeconds;
      const elapsedSeconds = Math.max(0, (atMs - lastContentObservedAtMs) / 1000);
      const backwardSlack = isHint ? AD_TRANSITION_HINT_MAX_AGE_MS / 1000 + 0.5 : 0.25;
      return advance >= -backwardSlack && advance <= elapsedSeconds * 2 + 0.5;
    }

    function _trackAdPause(observation, atMs) {
      if (adLastObservedPaused && adLastObservedAtMs !== null) {
        adPausedMs += Math.max(0, atMs - adLastObservedAtMs);
      }
      adLastObservedAtMs = atMs;
      adLastObservedPaused = observation.paused === true;
    }

    function reset() {
      phase = "CONTENT";
      knownMainDuration = 0;
      movieDurationSeconds = 0;
      movieAnchor = null;
      lastSliderPosition = null;
      postAdHandoffUntilMs = null;
      adUsesLocalClock = false;
      adEntryMovieSeconds = null;
      adEntryMovieFromPlayer = false;
      preAdMainDuration = 0;
      lastContentTimeSeconds = 0;
      lastContentRawSeconds = null;
      lastContentObservedAtMs = null;
      adEnteredAtMs = null;
      adEntryRawSeconds = null;
      adUsedEntryHint = false;
      adSawSeparateClip = false;
      adPausedMs = 0;
      adLastObservedAtMs = null;
      adLastObservedPaused = false;
      zeroDurationHoldSinceMs = null;
      stitchedAdOffsetSeconds = 0;
      stitchedAdBreaks = [];
      skippedAdCount = 0;
      skippedAdDurationSeconds = 0;
    }

    function update(observation = {}, nowMs = Date.now()) {
      const currentDuration = Number(observation.duration) || 0;
      const rawCurrentTime = Math.max(0, Number(observation.currentTime) || 0);

      // 끈 뒤에는 광고 구간, 탐색 막대 기준점, 이전 영상 길이가 모두 무효입니다.
      if (observation.adSkipEnabled === false) {
        const transition = phase === "AD" ? "AD_EXITED" : "NONE";
        reset();
        return {
          isAdPlaying: false, transition, reason: "ad_skip_disabled",
          effectiveContentTimeSeconds: rawCurrentTime, stitchedAdOffsetSeconds: 0,
          skippedAdCount: 0, skippedAdDurationSeconds: 0,
        };
      }

      const detection = detectAdPlaybackState({
        url: observation.url,
        adSkipEnabled: observation.adSkipEnabled,
        hasAdUiElement: observation.hasAdUiElement,
        adBadgeText: observation.adBadgeText,
        activeVideoDuration: currentDuration,
        knownMainDuration,
        mainVideoPausedWithSecondaryPlaying: observation.mainVideoPausedWithSecondaryPlaying,
      });

      if (!detection.isAdPlaying && currentDuration >= 300) {
        knownMainDuration = Math.max(knownMainDuration, currentDuration);
      }

      const movieClock = observation.movieClock;
      // 컨트롤을 숨기면 탐색 막대가 없어집니다. 작품 길이만 다음 관찰까지 보존합니다.
      const observedMovieDuration = movieClock?.duration
        || (!detection.isAdPlaying && isStitchedTimelineService(observation.url) ? knownMainDuration : 0);
      if (Number.isFinite(observedMovieDuration) && observedMovieDuration > movieDurationSeconds) {
        movieDurationSeconds = observedMovieDuration;
        // 본편을 보기 전에는 긴 광고 영상에서 계산한 차감도 잠정값입니다.
        stitchedAdBreaks = stitchedAdBreaks.filter((brk) => !_isPartialMovieStream(brk.mediaDuration));
        stitchedAdOffsetSeconds = _round3(stitchedAdBreaks.reduce((sum, brk) => sum + brk.offsetDelta, 0));
      }
      const moviePosition = movieClock?.position ?? null;

      if (detection.isAdPlaying) {
        zeroDurationHoldSinceMs = null;
        const transition = phase === "CONTENT" ? "AD_ENTERED" : "NONE";
        if (phase === "CONTENT") {
          phase = "AD";
          adEnteredAtMs = nowMs;
          adEntryRawSeconds = lastContentRawSeconds;
          adEntryMovieSeconds = moviePosition ?? (lastContentRawSeconds !== null ? lastContentTimeSeconds : null);
          adEntryMovieFromPlayer = moviePosition !== null || movieAnchor !== null;
          postAdHandoffUntilMs = null;
          adUsesLocalClock = false;
          adUsedEntryHint = false;
          adSawSeparateClip = false;
          adPausedMs = 0;
          adLastObservedAtMs = null;
          adLastObservedPaused = false;
          // 광고가 같은 타임라인에서 시작됐다면 표시가 뜬 순간의 영상 시각이 광고 시작입니다.
          const hint = _usableHint(observation.transitionHint, true, nowMs);
          const entryRaw = hint ? hint.rawTimeSeconds : rawCurrentTime;
          const entryAtMs = hint ? hint.atMs : nowMs;
          if ((hint || currentDuration >= 300) && _continuesContent(entryRaw, entryAtMs, Boolean(hint))) {
            adEntryRawSeconds = entryRaw;
            adEnteredAtMs = entryAtMs;
            adUsedEntryHint = Boolean(hint);
          }
        }
        _trackAdPause(observation, nowMs);
        adUsesLocalClock ||= _usesLocalClock(rawCurrentTime, currentDuration);
        if ((currentDuration > 0 && currentDuration < 300) || observation.mainVideoPausedWithSecondaryPlaying) {
          adSawSeparateClip = true;
        }
        return {
          isAdPlaying: true,
          transition,
          reason: detection.reason,
          effectiveContentTimeSeconds: lastContentTimeSeconds,
          skippedAdCount,
          skippedAdDurationSeconds,
          stitchedAdOffsetSeconds,
        };
      }

      if (phase === "AD") {
        // 연속 광고(1/3 -> 2/3 -> 3/3) 사이에서 다음 광고 클립을 로딩하느라
        // duration이 일시적으로 0/NaN인 상태에서는 본편 복귀로 오판하지 않고 광고 상태를 유지합니다.
        // 단, 포스트롤 광고 후 영상이 끝나 duration=0 이 MAX_AD_TRANSITION_HOLD_MS 이상 지속되면 해제합니다.
        if (observation.adSkipEnabled !== false && knownMainDuration >= 300 && currentDuration < 300) {
          if (zeroDurationHoldSinceMs === null) {
            zeroDurationHoldSinceMs = nowMs;
          }
          if (nowMs - zeroDurationHoldSinceMs <= MAX_AD_TRANSITION_HOLD_MS) {
            _trackAdPause(observation, nowMs);
            if (currentDuration > 0) {
              adSawSeparateClip = true;
            }
            return {
              isAdPlaying: true,
              transition: "NONE",
              reason: "ad_pod_transition_hold",
              effectiveContentTimeSeconds: lastContentTimeSeconds,
              skippedAdCount,
              skippedAdDurationSeconds,
              stitchedAdOffsetSeconds,
            };
          }
        }
        zeroDurationHoldSinceMs = null;

        phase = "CONTENT";
        // 광고가 끝나는 표본에서 영상 시계 전환을 처음 볼 수도 있습니다.
        const exitUsesLocalClock = _usesLocalClock(rawCurrentTime, currentDuration);
        adUsesLocalClock ||= adSawSeparateClip || exitUsesLocalClock;
        const resumePosition = exitUsesLocalClock ? adEntryMovieSeconds : null;
        // 광고 표시가 사라진 순간의 표본이 있으면 그 시각을 광고 끝으로 씁니다.
        const exitHint = currentDuration >= 300
          ? _usableHint(observation.transitionHint, false, nowMs)
          : null;
        const exitRawSeconds = exitHint
          ? Math.min(exitHint.rawTimeSeconds, rawCurrentTime)
          : rawCurrentTime;
        const exitAtMs = exitHint ? exitHint.atMs : nowMs;
        _trackAdPause(observation, exitAtMs);

        const adWallDurationSec = adEnteredAtMs !== null
          ? Math.max(0, (exitAtMs - adEnteredAtMs) / 1000)
          : 0;
        const adPlayDurationSec = Math.max(0, adWallDurationSec - adPausedMs / 1000);
        adEnteredAtMs = null;
        skippedAdCount += 1;
        skippedAdDurationSeconds = Math.round((skippedAdDurationSeconds + adWallDurationSec) * 10) / 10;

        // 광고 동안 영상 시각이 얼마나 흘렀는지(jumpDelta)와 영상 길이가 얼마나 늘었는지(durationDelta)를 봅니다.
        const priorOffset = _computeStitchedOffsetAt(exitRawSeconds, currentDuration);
        const entryRawSeconds = adEntryRawSeconds;
        const hasEntryRaw = entryRawSeconds !== null;
        const jumpDelta = hasEntryRaw
          ? exitRawSeconds - entryRawSeconds
          : (exitRawSeconds - priorOffset) - lastContentTimeSeconds;
        const durationDelta = (preAdMainDuration >= 300 && currentDuration >= 300)
          ? Math.round((currentDuration - preAdMainDuration) * 1000) / 1000
          : 0;
        const jumpFitsAd = adPlayDurationSec >= 4
          && jumpDelta >= Math.max(4, adPlayDurationSec * 0.5)
          && jumpDelta <= adPlayDurationSec * 1.5 + 8;
        // 영상 길이가 광고만큼 늘었으면 어느 서비스든 이어 붙은 광고로 봅니다.
        // 비합산(CSAI) 스트림에서 광고 UI가 늦게 사라져 currentTime이 몇 초 앞선 경우 오작동하지 않도록 합니다.
        const stitchedByDuration = !adUsesLocalClock && durationDelta >= 4 && jumpFitsAd;
        // 넷플릭스는 영상 길이가 늘지 않아도 광고 동안 영상 시각이 광고 길이만큼 흐릅니다.
        // 광고가 다른 짧은 영상으로 재생됐거나 본편을 본 적이 없으면 추정하지 않습니다.
        const stitchedByAdvance = !stitchedByDuration
          && hasEntryRaw
          && !adUsesLocalClock
          && currentDuration >= 300
          && jumpFitsAd
          && isStitchedTimelineService(observation.url);
        let breakSource = adUsesLocalClock ? "separate" : "none";
        if (resumePosition !== null) breakSource = "player";
        let appliedDelta = 0;
        if (stitchedByDuration || stitchedByAdvance) {
          // DOM 배지 출현·소멸 지터가 섞인 jumpDelta 대신 컨테이너 duration 증가분을 우선 사용합니다.
          const useDuration = stitchedByDuration && Math.abs(durationDelta - jumpDelta) <= 8;
          breakSource = useDuration ? "duration" : "advance";
          appliedDelta = useDuration ? durationDelta : _round3(jumpDelta);
          const streamStart = hasEntryRaw ? entryRawSeconds : lastContentTimeSeconds + priorOffset;
          // 임시 복귀에 쓰는 추정값은 같은 광고인지 확인하는 데 쓰지 않습니다.
          const verifiedMoviePosition = adEntryMovieFromPlayer ? adEntryMovieSeconds : null;
          // 되감아서 같은 광고 구간을 다시 지나간 것이면 새로 더하지 않습니다.
          const overlapping = stitchedAdBreaks.find(
            (brk) => streamStart < brk.streamEnd - 0.5 && exitRawSeconds > brk.streamStart + 0.5,
          );
          if (overlapping) {
            // 원시 시각만 겹치면 같은 광고인지 알 수 없습니다. 작품 위치까지 일치해야 합니다.
            const samePosition = verifiedMoviePosition !== null && overlapping.moviePosition !== null
              && Math.abs(verifiedMoviePosition - overlapping.moviePosition) <= 2;
            breakSource = samePosition ? "known" : "unverified";
            appliedDelta = 0;
          } else {
            stitchedAdBreaks.push({
              streamStart,
              streamEnd: exitRawSeconds,
              offsetDelta: appliedDelta,
              mediaDuration: currentDuration,
              moviePosition: verifiedMoviePosition,
            });
            stitchedAdOffsetSeconds = _round3(stitchedAdOffsetSeconds + appliedDelta);
          }
        }
        // 진단용: 이번 광고를 어떻게 판단했는지 남깁니다.
        const adBreak = {
          source: breakSource,
          appliedSeconds: appliedDelta,
          entryMovieSeconds: adEntryMovieSeconds,
          exitMovieSeconds: moviePosition,
          movieDurationSeconds: movieDurationSeconds || null,
          jumpSeconds: _round3(jumpDelta),
          durationDeltaSeconds: durationDelta,
          wallSeconds: Math.round(adWallDurationSec * 10) / 10,
          playSeconds: Math.round(adPlayDurationSec * 10) / 10,
          entryRawSeconds: hasEntryRaw ? _round3(entryRawSeconds) : null,
          exitRawSeconds: _round3(exitRawSeconds),
          sawSeparateClip: adSawSeparateClip,
          usedEntryHint: adUsedEntryHint,
          usedExitHint: Boolean(exitHint),
        };
        adEntryRawSeconds = null;

        if (currentDuration >= 300) {
          preAdMainDuration = currentDuration;
        }
        const activeOffset = _computeStitchedOffsetAt(rawCurrentTime, currentDuration);
        const effectiveContentTimeSeconds = _movieTime(rawCurrentTime, activeOffset, nowMs, moviePosition, { resumePosition });
        if (resumePosition !== null && moviePosition === null) {
          postAdHandoffUntilMs = nowMs + POST_AD_HANDOFF_MS;
        }
        if (knownMainDuration < 300 || currentDuration >= 300) {
          lastContentTimeSeconds = effectiveContentTimeSeconds;
          lastContentRawSeconds = rawCurrentTime;
          lastContentObservedAtMs = nowMs;
        }

        return {
          isAdPlaying: false,
          transition: "AD_EXITED",
          reason: detection.reason,
          effectiveContentTimeSeconds,
          adDurationSeconds: Math.round(adWallDurationSec * 10) / 10,
          skippedAdCount,
          skippedAdDurationSeconds,
          stitchedAdOffsetSeconds: activeOffset,
          adBreak,
        };
      }

      if (currentDuration >= 300) {
        preAdMainDuration = currentDuration;
      }
      const activeOffset = _computeStitchedOffsetAt(rawCurrentTime, currentDuration);
      const hasContentSample = knownMainDuration < 300 || currentDuration >= 300;
      const withinHandoff = hasContentSample && currentDuration > 0 && moviePosition === null
        && postAdHandoffUntilMs !== null && nowMs <= postAdHandoffUntilMs;
      const effectiveContentTimeSeconds = _movieTime(rawCurrentTime, activeOffset, nowMs, moviePosition, { withinHandoff });
      // 스트림 전환 직전 duration이 일시적으로 0/NaN일 때 마지막 본편 시각을 덮어쓰지 않습니다.
      if (hasContentSample) {
        lastContentTimeSeconds = effectiveContentTimeSeconds;
        lastContentRawSeconds = rawCurrentTime;
        lastContentObservedAtMs = nowMs;
      }

      return {
        isAdPlaying: false,
        transition: "NONE",
        reason: detection.reason,
        effectiveContentTimeSeconds: (knownMainDuration >= 300 && currentDuration < 300)
          ? lastContentTimeSeconds
          : effectiveContentTimeSeconds,
        skippedAdCount,
        skippedAdDurationSeconds,
        stitchedAdOffsetSeconds: activeOffset,
      };
    }

    function getState() {
      return {
        isAdPlaying: phase === "AD",
        knownMainDuration,
        preAdMainDuration,
        lastContentTimeSeconds,
        stitchedAdOffsetSeconds,
        stitchedAdBreaks: stitchedAdBreaks.slice(),
        skippedAdCount,
        skippedAdDurationSeconds,
      };
    }

    return {
      update,
      reset,
      getState,
    };
  }

  function shouldFinalizeSustainedSilence(videoState) {
    if (!videoState) return false;
    if (videoState.isAdPlaying) return false;
    if (!videoState.hasVideo) return true;
    if (videoState.effectiveEnded) return true;
    return videoState.visible === false;
  }

  function wasResetAfterNearEnd(video, observedNearEnd) {
    if (!observedNearEnd || !video || video.paused !== true) return false;
    const duration = Number(video.duration);
    const position = Number(video.currentTime);
    return Number.isFinite(duration) && duration >= 300
      && Number.isFinite(position) && position >= 0
      && position <= Math.min(60, duration * 0.05);
  }

  function shouldStopStalledRecording(videoState, recordingState = {}) {
    const silentChunks = Number(recordingState.consecutiveSilentChunks);
    const hasSustainedSilence = Number.isFinite(silentChunks) && silentChunks >= 20;
    if (!videoState) {
      // 탭 상태 조회가 불능(null)이더라도 10분 이상(20개 청크) 완전 무음이 지속되면
      // 무한 무음 녹음을 막기 위해 정체 녹음으로 중단합니다.
      return hasSustainedSilence;
    }
    if (!videoState.hasVideo || videoState.effectiveEnded || videoState.paused !== true) return false;
    if (videoState.isAdPlaying) return false;
    // 실제 종료를 확인하지 못한 채 영상이 멈춰 10분 이상 디지털 무음이면
    // 녹음을 계속 쌓지 않고 미완성으로 보존합니다.
    return hasSustainedSilence;
  }

  function isAdPlaceholderTitle(value) {
    const title = String(value || "").normalize("NFKC").toLowerCase();
    const compact = title.replace(/\s+/g, "");
    return /広告の後[にで](?:始まります|続きます)|広告が終わると始まります|まもなく始まります|광고후(?:시작|계속)|광고가끝나면(?:시작|계속)|곧시작됩니다/.test(compact) ||
      /(?:start|begin|resume|continue)s? after (?:the )?ads?/i.test(title);
  }

  return {
    AD_UI_SELECTORS,
    createAdTimelineTracker,
    describeVideoVisibility,
    detectAdPlaybackState,
    isAdPlaceholderTitle,
    isAdSupportedStreamingUrl,
    isStitchedTimelineService,
    shouldFinalizeSustainedSilence,
    shouldStopStalledRecording,
    wasResetAfterNearEnd,
  };
});

