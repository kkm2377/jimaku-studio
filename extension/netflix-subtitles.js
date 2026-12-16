/**
 * Jimaku - 넷플릭스 자막 트랙 수집 (페이지 MAIN world, document_start)
 *
 * 넷플릭스 플레이어가 재생 시작 때 받는 매니페스트에서 텍스트 자막 파일 주소만 읽어
 * content.js로 넘깁니다. 영상·음성 스트림이나 DRM에는 관여하지 않습니다.
 */
(() => {
  if (window.__jimakuNetflixSubtitleHook) return;
  window.__jimakuNetflixSubtitleHook = true;

  const MESSAGE_SOURCE = "jimaku-netflix-subtitles";
  const REQUEST_SOURCE = "jimaku-content";
  // 이미지 자막(nflx-cmisc)은 번역할 수 없으므로 텍스트 형식만 요청·수집합니다.
  const TEXT_PROFILES = ["webvtt-lssdh-ios8", "dfxp-ls-sdh", "simplesdh", "imsc1.1"];
  const REQUESTED_PROFILES = ["webvtt-lssdh-ios8", "dfxp-ls-sdh"];
  const tracksByMovie = new Map();
  let reportedMissingTracks = false;

  // 개발자 도구 콘솔에서 `__jimakuNetflixSubtitleDebug()`로 감지 결과를 확인합니다.
  window.__jimakuNetflixSubtitleDebug = () => Array.from(tracksByMovie.values()).map((entry) => ({
    movieId: entry.movieId,
    nativeAudioLanguage: entry.nativeAudioLanguage,
    tracks: entry.tracks.map((track) => ({
      language: track.language,
      label: track.label,
      forced: track.forced,
      closedCaptions: track.closedCaptions,
      profiles: Object.keys(track.downloads),
    })),
  }));

  function addTextProfiles(value) {
    const profiles = value?.params?.profiles;
    if (!Array.isArray(profiles)) return;
    for (const profile of REQUESTED_PROFILES) {
      if (!profiles.includes(profile)) profiles.push(profile);
    }
  }

  function downloadUrls(downloadable) {
    // 매니페스트 버전에 따라 urls 배열 또는 downloadUrls 객체로 옵니다.
    const urls = [];
    if (Array.isArray(downloadable?.urls)) {
      for (const entry of downloadable.urls) {
        const url = typeof entry === "string" ? entry : entry?.url;
        if (typeof url === "string") urls.push(url);
      }
    }
    if (downloadable?.downloadUrls && typeof downloadable.downloadUrls === "object") {
      for (const url of Object.values(downloadable.downloadUrls)) {
        if (typeof url === "string") urls.push(url);
      }
    }
    return urls;
  }

  function post(movieId) {
    const entry = tracksByMovie.get(movieId);
    if (!entry) return;
    window.postMessage({ source: MESSAGE_SOURCE, type: "TRACKS", payload: entry }, window.location.origin);
  }

  function collectTracks(result) {
    const movieId = String(result?.movieId ?? "");
    if (!/^\d{1,20}$/.test(movieId) || !Array.isArray(result?.timedtexttracks)) return;

    const nativeAudio = Array.isArray(result.audio_tracks)
      ? result.audio_tracks.find((track) => track?.isNative === true)?.language || ""
      : "";
    const tracks = [];
    for (const track of result.timedtexttracks) {
      if (!track || track.isNoneTrack) continue;
      const downloads = {};
      for (const [profile, downloadable] of Object.entries(track.ttDownloadables || {})) {
        if (!TEXT_PROFILES.includes(profile)) continue;
        const [url] = downloadUrls(downloadable);
        if (url) downloads[profile] = url;
      }
      if (Object.keys(downloads).length === 0) continue;
      tracks.push({
        language: String(track.language || ""),
        label: String(track.languageDescription || track.language || ""),
        forced: track.isForcedNarrative === true,
        closedCaptions: track.rawTrackType === "closedcaptions",
        downloads,
      });
    }

    tracksByMovie.set(movieId, {
      movieId,
      nativeAudioLanguage: String(nativeAudio),
      tracks,
      capturedAt: Date.now(),
    });
    console.info(
      `[Jimaku] 넷플릭스 자막 트랙 감지: movieId=${movieId}, 텍스트 자막 ${tracks.length}개`,
      tracks.map((track) => `${track.label}${track.forced ? "(forced)" : ""}`).join(", "),
    );
    post(movieId);
  }

  function inspect(value) {
    try {
      if (value?.result?.timedtexttracks) collectTracks(value.result);
      else if (value?.timedtexttracks && value?.movieId) collectTracks(value);
      else if (!reportedMissingTracks && value?.result?.movieId && value.result.video_tracks) {
        // 영상 매니페스트인데 자막 목록 위치가 바뀐 경우를 진단하기 위한 로그입니다.
        reportedMissingTracks = true;
        console.info("[Jimaku] 자막 목록 없는 넷플릭스 매니페스트:", Object.keys(value.result));
      }
    } catch (_error) {
      // 매니페스트 구조가 바뀌어도 넷플릭스 재생에는 영향을 주지 않습니다.
    }
  }

  const originalStringify = JSON.stringify;
  JSON.stringify = function (value, ...rest) {
    try {
      addTextProfiles(value);
    } catch (_error) {}
    return originalStringify.call(this, value, ...rest);
  };

  const originalParse = JSON.parse;
  JSON.parse = function (...args) {
    const value = originalParse.apply(this, args);
    inspect(value);
    return value;
  };

  const originalResponseJson = Response.prototype.json;
  Response.prototype.json = async function (...args) {
    const value = await originalResponseJson.apply(this, args);
    inspect(value);
    return value;
  };

  window.addEventListener("message", (event) => {
    if (event.source !== window || event.data?.source !== REQUEST_SOURCE) return;
    if (event.data.type !== "REQUEST_NETFLIX_TRACKS") return;
    for (const movieId of tracksByMovie.keys()) post(movieId);
    // 트랙이 하나도 없어도 훅이 살아 있음과 지금까지 본 영상 ID 를 알려, 실패 원인을 구분하게 합니다.
    window.postMessage({
      source: MESSAGE_SOURCE,
      type: "HOOK_STATUS",
      knownMovieIds: Array.from(tracksByMovie.keys()),
    }, window.location.origin);
  });
})();
