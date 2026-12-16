/**
 * Jimaku - 프라임 비디오 자막 트랙 수집 (페이지 MAIN world, document_start)
 *
 * 프라임 플레이어는 video.textTracks를 노출하지 않으므로, 재생 API 응답에서
 * timed-text 자막 목록만 수동으로 읽어 content.js로 넘깁니다. 요청이나 응답을
 * 바꾸지 않으며, 자막 URL·대사를 저장하지 않습니다.
 */
(() => {
  if (window.__jimakuPrimeSubtitleHook) return;
  window.__jimakuPrimeSubtitleHook = true;

  const MESSAGE_SOURCE = "jimaku-prime-subtitles";
  const REQUEST_SOURCE = "jimaku-content";
  const RESOURCE_MARKER = "/GetVodPlaybackResources";
  const MAX_SUBTITLE_CHARS = 8 * 1024 * 1024;
  const DOWNLOAD_TIMEOUT_MS = 60000;
  const SUPPORTED_FORMATS = new Map([
    ["ttmlv2", "ttml"],
    ["dfxp", "ttml"],
    ["ttml", "ttml"],
    ["webvtt", "webvtt"],
    ["vtt", "webvtt"],
    ["srt", "auto"],
  ]);
  const LANGUAGE_ALIASES = {
    kor: "ko",
    kr: "ko",
    jpn: "ja",
    jp: "ja",
    eng: "en",
    chi: "zh",
    zho: "zh",
  };
  const primeTracksByVideo = new Map();
  // 마지막으로 본 재생 요청(엔드포인트+playbackEnvelope)입니다. 서명된 자막
  // 주소가 만료됐을 때 timed-text 목록을 새로고침하는 데만 씁니다.
  let lastPlaybackRequest = null;

  function normalizePrimeLanguage(value) {
    const code = String(value || "").trim().toLowerCase().replace(/_/g, "-").split(/[-]/)[0];
    if (!code) return "";
    return LANGUAGE_ALIASES[code] || code;
  }

  function normalizePrimeFormat(value) {
    const key = String(value || "").trim().toLowerCase();
    return SUPPORTED_FORMATS.get(key) || "";
  }

  function isUsableSubtitleUrl(value) {
    try {
      const url = new URL(String(value || ""), window.location.href);
      return url.protocol === "https:" && !url.username && !url.password;
    } catch (_error) {
      return false;
    }
  }

  function primeDetailIdFromPath() {
    try {
      const match = window.location.pathname.match(/(?:^|\/)detail\/([A-Za-z0-9_-]{1,64})/);
      return match ? match[1] : "";
    } catch (_error) {
      return "";
    }
  }

  function primeTitleIdFromRequestUrl(rawUrl) {
    try {
      const params = new URL(String(rawUrl || ""), window.location.href).searchParams;
      for (const key of ["titleId", "titleID", "contentId", "contentID", "asin", "gti"]) {
        const value = (params.get(key) || "").trim();
        if (/^[A-Za-z0-9_.-]{1,64}$/.test(value)) return value;
      }
    } catch (_error) {}
    return "";
  }

  function normalizePrimeTrack(entry, forced) {
    const language = normalizePrimeLanguage(entry?.languageCode);
    if (!["ko", "en", "ja", "zh"].includes(language)) return null;
    const format = normalizePrimeFormat(entry?.format);
    if (!format) return null;
    const url = String(entry?.url || "");
    if (!isUsableSubtitleUrl(url)) return null;
    const type = String(entry?.type || "");
    const subtype = String(entry?.subtype || "");
    return {
      language,
      label: String(entry?.languageDisplayName || entry?.displayName || entry?.languageName || entry?.languageCode || language),
      kind: type,
      subtype,
      forced: forced || /forced/i.test(`${type} ${subtype}`),
      format,
      url,
    };
  }

  function post(videoId) {
    const entry = primeTracksByVideo.get(videoId);
    if (!entry) return;
    window.postMessage({ source: MESSAGE_SOURCE, type: "TRACKS", payload: entry }, window.location.origin);
  }

  function collectPrimeTracks(result, requestUrl) {
    const lists = [];
    if (Array.isArray(result?.subtitleUrls)) lists.push({ items: result.subtitleUrls, forced: false });
    if (Array.isArray(result?.forcedNarrativeUrls)) lists.push({ items: result.forcedNarrativeUrls, forced: true });
    if (lists.length === 0) return;

    const pageVideoId = primeDetailIdFromPath();
    const resourceTitleId = primeTitleIdFromRequestUrl(requestUrl);
    const videoId = pageVideoId || resourceTitleId;
    if (!/^[A-Za-z0-9_-]{1,64}$/.test(videoId)) return;

    const tracks = [];
    for (const list of lists) {
      for (const item of list.items) {
        const track = normalizePrimeTrack(item, list.forced);
        if (track) tracks.push(track);
      }
    }
    primeTracksByVideo.set(videoId, {
      videoId,
      resourceTitleId,
      tracks,
      capturedAt: Date.now(),
    });
    console.info(
      `[Jimaku] 프라임 자막 트랙 감지: videoId=${videoId}, 텍스트 자막 ${tracks.length}개`,
      tracks.map((track) => `${track.label}${track.forced ? "(forced)" : ""}`).join(", "),
    );
    post(videoId);
  }

  function inspectPrimeResponse(value, requestUrl) {
    try {
      const result = value?.timedTextUrls?.result;
      if (!result || typeof result !== "object") return;
      collectPrimeTracks(result, requestUrl);
    } catch (_error) {
      // 재생 응답 구조가 바뀌어도 프라임 재생에는 영향을 주지 않습니다.
    }
  }

  function isPrimeResourceRequest(rawUrl) {
    const urlStr = typeof rawUrl === "string"
      ? rawUrl
      : (rawUrl && typeof rawUrl.href === "string" ? rawUrl.href : String(rawUrl?.url || ""));
    return Boolean(urlStr) && urlStr.includes(RESOURCE_MARKER);
  }

  function requestUrlFromFetchArgs(args) {
    const target = args?.[0];
    if (typeof target === "string") return target;
    if (target && typeof target.href === "string") return target.href;
    return String(target?.url || "");
  }

  function requestBodyFromFetchArgs(args) {
    const init = args?.[1];
    if (typeof init === "string") return init;
    const body = init?.body;
    return typeof body === "string" ? body : "";
  }

  function stashPlaybackRequest(requestUrl, rawBody) {
    if (!isPrimeResourceRequest(requestUrl) || typeof rawBody !== "string" || !rawBody) return;
    try {
      const body = JSON.parse(rawBody);
      const envelope = body?.globalParameters?.playbackEnvelope;
      if (typeof envelope !== "string" || !envelope) return;
      lastPlaybackRequest = { endpoint: String(requestUrl), envelope };
    } catch (_error) {}
  }

  const originalFetch = window.fetch.bind(window);
  window.fetch = function (...args) {
    const requestUrl = requestUrlFromFetchArgs(args);
    const target = isPrimeResourceRequest(requestUrl);
    if (target) stashPlaybackRequest(requestUrl, requestBodyFromFetchArgs(args));
    const responsePromise = originalFetch(...args);
    if (target) {
      responsePromise.then((response) => {
        try {
          response.clone().json().then(
            (value) => inspectPrimeResponse(value, requestUrl),
            () => {},
          );
        } catch (_error) {}
      }, () => {});
    }
    return responsePromise;
  };

  const originalXhrOpen = XMLHttpRequest.prototype.open;
  const originalXhrSend = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.open = function (method, url, ...rest) {
    try {
      this.__jimakuPrimeResourceUrl = isPrimeResourceRequest(url) ? String(url) : "";
    } catch (_error) {
      this.__jimakuPrimeResourceUrl = "";
    }
    return originalXhrOpen.call(this, method, url, ...rest);
  };
  XMLHttpRequest.prototype.send = function (...args) {
    const requestUrl = this.__jimakuPrimeResourceUrl;
    if (requestUrl) {
      stashPlaybackRequest(requestUrl, args?.[0]);
      const handleLoad = () => {
        try {
          let data;
          if (this.responseType === "json") {
            data = this.response;
          } else if (this.responseType === "" || this.responseType === "text") {
            if (typeof this.responseText !== "string") return;
            data = JSON.parse(this.responseText);
          } else {
            return;
          }
          inspectPrimeResponse(data, requestUrl);
        } catch (_error) {}
      };
      try {
        this.addEventListener("load", handleLoad, { once: true });
      } catch (_error) {}
    }
    return originalXhrSend.apply(this, args);
  };

  function respondDownload(requestId, payload) {
    window.postMessage(
      { source: MESSAGE_SOURCE, type: "SUBTITLE_DOCUMENT", requestId, ...payload },
      window.location.origin,
    );
  }

  async function fetchText(url, timeoutMs) {
    const controller = typeof AbortController === "function" ? new AbortController() : null;
    const timer = controller
      ? setTimeout(() => controller.abort(), timeoutMs)
      : null;
    try {
      // 자막 주소는 서명을 쿼리로 들고 다닙니다. 쿠키를 함께 보내면 자막 CDN의
      // CORS 검사를 통과하지 못해 "Failed to fetch" 로 실패합니다. 그래서
      // 자격 증명 없이 받습니다. 재생 API 요청(아래 refresh)은 페이지와 같은
      // 자격 증명으로 보내야 하므로 이 규칙과 다릅니다.
      const response = await window.fetch(
        url,
        controller ? { signal: controller.signal } : undefined,
      );
      if (!response.ok) {
        throw new Error(`자막 응답 오류 (${response.status})`);
      }
      const content = await response.text();
      if (content.length > MAX_SUBTITLE_CHARS) {
        throw new Error("자막 파일이 너무 큽니다.");
      }
      return content;
    } catch (error) {
      if (error?.name === "AbortError") {
        throw new Error("프라임 자막 응답이 지연되고 있습니다.");
      }
      throw error instanceof Error ? error : new Error("프라임 자막을 받지 못했습니다.");
    } finally {
      if (timer) clearTimeout(timer);
    }
  }

  async function refreshPrimeTracks() {
    // 서명된 자막 주소는 시간이 지나면 만료됩니다. 재생 시작 때 본 요청을
    // 그대로 다시 보내 timed-text 목록을 새로고침합니다. 요청 본문을 새로
    // 만드는 것이 아니라, 페이지가 이미 보낸 것과 같은 요청을 반복합니다.
    if (!lastPlaybackRequest) return false;
    try {
      const response = await window.fetch(lastPlaybackRequest.endpoint, {
        method: "POST",
        credentials: "include",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          globalParameters: {
            deviceCapabilityFamily: "WebPlayer",
            playbackEnvelope: lastPlaybackRequest.envelope,
          },
          timedTextUrlsRequest: { supportedTimedTextFormats: ["TTMLv2", "DFXP"] },
        }),
      });
      if (!response.ok) return false;
      const value = await response.json().catch(() => null);
      if (!value?.timedTextUrls?.result || typeof value.timedTextUrls.result !== "object") {
        return false;
      }
      inspectPrimeResponse(value, lastPlaybackRequest.endpoint);
      return true;
    } catch (_error) {
      return false;
    }
  }

  async function downloadPrimeSubtitle(message) {
    const requestId = Number(message?.requestId);
    const url = String(message?.url || "");
    const language = String(message?.language || "");
    const videoId = String(message?.videoId || "");
    if (!Number.isInteger(requestId) || !isUsableSubtitleUrl(url)) {
      respondDownload(requestId, { ok: false, error: "프라임 자막 주소를 확인하지 못했습니다." });
      return;
    }
    try {
      respondDownload(requestId, { ok: true, content: await fetchText(url, DOWNLOAD_TIMEOUT_MS) });
      return;
    } catch (firstError) {
      // 첫 실패가 서명 만료일 수 있으므로 목록을 새로고침하고 같은 언어
      // 트랙의 새 주소로 한 번만 다시 시도합니다.
      const refreshed = await refreshPrimeTracks();
      const track = refreshed
        ? (primeTracksByVideo.get(videoId)?.tracks || []).find((item) => item.language === language)
        : null;
      if (track && track.url !== url) {
        try {
          respondDownload(requestId, { ok: true, content: await fetchText(track.url, DOWNLOAD_TIMEOUT_MS) });
          return;
        } catch (_error) {}
      }
      console.warn("[Jimaku] 프라임 자막 다운로드 실패:", firstError?.message || firstError);
      respondDownload(requestId, {
        ok: false,
        error: "프라임 자막 파일을 받지 못했습니다. 영상을 잠시 재생한 뒤 다시 시도해 주세요.",
      });
    }
  }

  // 개발자 도구 콘솔에서 `__jimakuPrimeSubtitleDebug()`로 감지 결과를 확인합니다.
  // URL은 서명된 주소일 수 있어 디버그 출력에 포함하지 않습니다.
  window.__jimakuPrimeSubtitleDebug = () => Array.from(primeTracksByVideo.values()).map((entry) => ({
    videoId: entry.videoId,
    resourceTitleId: entry.resourceTitleId,
    tracks: entry.tracks.map(({ url, ...track }) => track),
  }));

  window.addEventListener("message", (event) => {
    if (event.source !== window || event.origin !== window.location.origin) return;
    if (event.data?.source !== REQUEST_SOURCE) return;
    if (event.data.type === "REQUEST_PRIME_TRACKS") {
      for (const videoId of primeTracksByVideo.keys()) post(videoId);
      // 트랙이 하나도 없어도 훅이 살아 있음과 지금까지 본 영상 ID 를 알려, 실패 원인을 구분하게 합니다.
      window.postMessage({
        source: MESSAGE_SOURCE,
        type: "HOOK_STATUS",
        knownVideoIds: Array.from(primeTracksByVideo.keys()),
      }, window.location.origin);
    } else if (event.data.type === "FETCH_PRIME_SUBTITLE") {
      downloadPrimeSubtitle(event.data);
    }
  });
})();
