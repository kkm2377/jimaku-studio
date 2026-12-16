/**
 * Jimaku - Google Drive 클라이언트 모듈
 *
 * 백엔드가 Google Drive 공유 폴더에 업로드한 metadata.json과 SRT 파일을
 * 공개 다운로드 URL로 직접 가져옵니다.
 * OAuth 불필요 — 공개 공유 링크로 HTTP GET만 수행합니다.
 *
 * 사용 방법:
 *   const gdrive = new JimakuGDrive();
 *   const metadata = await gdrive.fetchMetadata("https://drive.google.com/uc?export=download&id=...");
 *   const srtContent = await gdrive.downloadSubtitle("https://drive.google.com/uc?export=download&id=...");
 */

// Google Drive API 키 (Drive API 읽기 전용, 공개 파일 접근용)
// 오픈소스 공개판에는 개인 API 키를 내장하지 않습니다.
// 공개 공유 폴더 조회가 필요하면 Google Cloud Console 에서 Drive API 전용 키를
// 발급받아 chrome.storage.local 의 gdriveApiKey 로 설정해 사용하세요.
const _EMBEDDED_GDRIVE_API_KEY = "";

let _gdriveApiKeyPromise = null;

/** Drive API 키를 돌려줍니다. 회전한 키는 저장소 수정 없이 주입합니다. */
function _gdriveApiKey() {
  if (_gdriveApiKeyPromise) return _gdriveApiKeyPromise;
  _gdriveApiKeyPromise = new Promise((resolve) => {
    const finish = (value) => {
      const key = typeof value === "string" ? value.trim() : "";
      if (key) {
        resolve(key);
        return;
      }
      console.warn(
        "[Jimaku GDrive] gdriveApiKey 가 설정되지 않았습니다. " +
        "Google Drive 공개 폴더 조회를 쓰려면 chrome.storage.local.gdriveApiKey 를 설정해 주세요.",
      );
      resolve(_EMBEDDED_GDRIVE_API_KEY);
    };

    if (typeof chrome === "undefined" || !chrome.storage?.local) {
      finish("");
      return;
    }
    try {
      chrome.storage.local.get("gdriveApiKey", (result) => {
        finish(result?.gdriveApiKey);
      });
    } catch (_error) {
      finish("");
    }
  });
  return _gdriveApiKeyPromise;
}

// Drive 가 응답하지 않을 때 자막 자동 로드가 끝없이 기다리지 않도록 타임아웃을 둡니다.
const _GDRIVE_LIST_TIMEOUT_MS = 15000;
const _GDRIVE_DOWNLOAD_TIMEOUT_MS = 30000;

function _gdriveFetch(url, init = {}, timeoutMs = _GDRIVE_LIST_TIMEOUT_MS) {
  if (typeof AbortSignal !== "undefined" && typeof AbortSignal.timeout === "function") {
    return fetch(url, { ...init, signal: AbortSignal.timeout(timeoutMs) });
  }
  return fetch(url, init);
}

class JimakuGDrive {
  /**
   * Google Drive 공유 URL에서 파일 ID를 추출합니다.
   *
   * 다양한 형식 지원:
   *   - https://drive.google.com/file/d/FILE_ID/view
   *   - https://drive.google.com/uc?export=download&id=FILE_ID
   *   - https://drive.google.com/open?id=FILE_ID
   *   - https://drive.google.com/drive/folders/FOLDER_ID
   *   - 순수 ID 문자열
   *
   * @param {string} urlOrId - Google Drive URL 또는 파일/폴더 ID
   * @returns {string|null} 파일/폴더 ID 또는 null
   */
  extractId(urlOrId) {
    if (!urlOrId) return null;

    // 이미 순수 ID인 경우 (영숫자, -, _ 로만 구성)
    if (/^[\w-]{10,}$/.test(urlOrId)) {
      return urlOrId;
    }

    // /file/d/ID/ 패턴
    let match = urlOrId.match(/\/file\/d\/([\w-]+)/);
    if (match) return match[1];

    // /folders/ID 패턴
    match = urlOrId.match(/\/folders\/([\w-]+)/);
    if (match) return match[1];

    // ?id=ID 패턴
    match = urlOrId.match(/[?&]id=([\w-]+)/);
    if (match) return match[1];

    return null;
  }

  /**
   * 파일 ID로 직접 다운로드 URL을 생성합니다.
   *
   * @param {string} fileId - Google Drive 파일 ID
   * @returns {string} 다운로드 URL
   */
  getDownloadUrl(fileId) {
    return `https://drive.google.com/uc?export=download&id=${fileId}`;
  }

  /**
   * metadata.json을 다운로드하여 세션 메타데이터를 가져옵니다.
   *
   * @param {string} metadataUrl - metadata.json의 공유 다운로드 URL
   * @returns {Promise<Object>} 세션 메타데이터 딕셔너리
   */
  async fetchMetadata(metadataUrl) {
    // Google Drive는 여러 URL 형식을 지원 — 가장 안정적인 형식으로 변환
    const url = this._toDirectUrl(metadataUrl);
    const response = await _gdriveFetch(url, { redirect: "follow", credentials: "omit", cache: "no-store" }, _GDRIVE_DOWNLOAD_TIMEOUT_MS);

    if (!response.ok) {
      throw new Error(`메타데이터 조회 실패 (${response.status})`);
    }

    // Google Drive가 HTML 경고 페이지를 반환할 수 있으므로 텍스트로 먼저 확인
    const text = await response.text();

    try {
      return JSON.parse(text);
    } catch {
      // HTML 응답인 경우 — 아직 confirm= 파라미터가 없을 때만 재시도합니다.
      if (url.includes("confirm=")) {
        throw new Error("Google Drive 메타데이터 응답이 JSON이 아닙니다 (권한 또는 공유 설정을 확인하세요).");
      }
      const retryUrl = this._addConfirmParam(url);
      const retryResp = await _gdriveFetch(retryUrl, { redirect: "follow", credentials: "omit", cache: "no-store" }, _GDRIVE_DOWNLOAD_TIMEOUT_MS);
      if (!retryResp.ok) throw new Error(`메타데이터 조회 실패 (${retryResp.status})`);
      const retryText = await retryResp.text();
      try {
        return JSON.parse(retryText);
      } catch {
        throw new Error("Google Drive 메타데이터 응답이 JSON이 아닙니다.");
      }
    }
  }

  /**
   * Google Drive URL을 직접 다운로드 URL로 변환하고 캐시 무효화 타임스탬프를 추가합니다.
   */
  _toDirectUrl(url) {
    const id = this.extractId(url);
    if (id) {
      return this._addCacheBuster(`https://drive.usercontent.google.com/download?id=${id}&export=download&confirm=t`);
    }
    // ID 를 뽑지 못한 URL 은 https 와 Google 호스트만 그대로 요청합니다.
    let parsed;
    try {
      parsed = new URL(url);
    } catch {
      throw new Error("Google Drive URL 형식이 올바르지 않습니다.");
    }
    const host = parsed.hostname.toLowerCase();
    const googleHost = host === "google.com" || host.endsWith(".google.com")
      || host === "googleusercontent.com" || host.endsWith(".googleusercontent.com");
    if (parsed.protocol !== "https:" || !googleHost) {
      throw new Error("Google Drive 주소가 아닌 URL 은 요청하지 않습니다.");
    }
    return this._addCacheBuster(url);
  }

  /**
   * URL에 캐시 무효화를 위한 타임스탬프 파라미터를 추가합니다.
   */
  _addCacheBuster(url) {
    if (!url) return url;
    const separator = url.includes("?") ? "&" : "?";
    return `${url}${separator}_t=${Date.now()}`;
  }

  /**
   * URL에 confirm=t 파라미터를 추가합니다 (바이러스 스캔 경고 우회).
   */
  _addConfirmParam(url) {
    let result = url;
    if (!result.includes("confirm=")) {
      const separator = result.includes("?") ? "&" : "?";
      result = `${result}${separator}confirm=t`;
    }
    return this._addCacheBuster(result);
  }

  /**
   * metadata.json에서 특정 언어의 자막 목록을 추출합니다.
   *
   * @param {Object} metadata - fetchMetadata의 반환값
   * @param {string} language - 언어 코드 ("ja" 또는 "ko")
   * @returns {Array} 자막 정보 리스트
   */
  getSubtitleList(metadata, language) {
    const subtitles = [];

    for (const [sessionId, info] of Object.entries(metadata)) {
      const files = info.files || {};
      const downloadUrl = files[language];

      if (!downloadUrl) continue;

      subtitles.push({
        filename: `${sessionId}.srt`,
        language: language,
        session_id: sessionId,
        title: info.title || null,
        program_name: info.program_name || null,
        episode_label: info.episode_label || null,
        labels: Array.isArray(info.labels) ? info.labels : [],
        url: info.url || null,
        duration_seconds: info.duration_seconds || null,
        subtitle_sync_offset_seconds: info.subtitle_sync_offset_seconds != null
          && Number.isFinite(Number(info.subtitle_sync_offset_seconds))
          ? Number(info.subtitle_sync_offset_seconds)
          : null,
        updated_at: info.updated_at || null,
        created_at: info.created_at || null,
        download_url: downloadUrl,
      });
    }

    // 최신 갱신순 정렬 (updated_at 우선, 없으면 created_at, 날짜 없는 항목은 뒤로 배치)
    subtitles.sort((a, b) => {
      const aTime = Date.parse(a.updated_at || a.created_at || "");
      const bTime = Date.parse(b.updated_at || b.created_at || "");
      const aValid = Number.isFinite(aTime);
      const bValid = Number.isFinite(bTime);
      if (!aValid && !bValid) return 0;
      if (!aValid) return 1;
      if (!bValid) return -1;
      return bTime - aTime;
    });

    return subtitles;
  }

  /**
   * Google Drive에서 SRT 파일 내용을 다운로드합니다.
   *
   * @param {string} downloadUrl - 직접 다운로드 URL
   * @returns {Promise<string>} SRT 파일 텍스트
   */
  async downloadSubtitle(downloadUrl) {
    const url = this._toDirectUrl(downloadUrl);
    const response = await _gdriveFetch(url, { redirect: "follow", credentials: "omit", cache: "no-store" }, _GDRIVE_DOWNLOAD_TIMEOUT_MS);

    if (!response.ok) {
      throw new Error(`자막 다운로드 실패 (${response.status})`);
    }

    return response.text();
  }

  /**
   * Google Drive 폴더 내 하위 폴더를 이름으로 찾습니다.
   *
   * @param {string} parentId - 부모 폴더 ID
   * @param {string} name - 찾을 폴더 이름
   * @returns {Promise<string|null>} 폴더 ID 또는 null
   */
  async _findSubfolder(parentId, name) {
    const query = encodeURIComponent(
      `'${parentId}' in parents and name='${name}' and mimeType='application/vnd.google-apps.folder' and trashed=false`
    );
    const url = this._addCacheBuster(`https://www.googleapis.com/drive/v3/files?q=${query}&fields=files(id)&key=${await _gdriveApiKey()}`);
    const response = await _gdriveFetch(url, { cache: "no-store" });
    // 429/5xx 를 "폴더 없음" 으로 돌려주면 일시 장애가 빈 목록으로 보입니다.
    if (!response.ok) throw new Error(`Drive 폴더 조회 실패 (${response.status})`);
    const data = await response.json();
    const files = data.files || [];
    return files.length > 0 ? files[0].id : null;
  }

  /**
   * Google Drive 폴더 내 파일 목록을 조회합니다 (폴더 제외).
   *
   * @param {string} folderId - 폴더 ID
   * @returns {Promise<Array<{name: string, id: string, size?: string, modifiedTime?: string}>>} 파일 목록
   */
  async _listFilesInFolder(folderId) {
    const query = encodeURIComponent(
      `'${folderId}' in parents and trashed=false and mimeType!='application/vnd.google-apps.folder'`
    );
    const apiKey = await _gdriveApiKey();
    const files = [];
    let pageToken = "";
    const seenTokens = new Set();

    while (true) {
      const tokenParam = pageToken ? `&pageToken=${encodeURIComponent(pageToken)}` : "";
      const url = this._addCacheBuster(
        `https://www.googleapis.com/drive/v3/files?q=${query}&fields=nextPageToken,files(id,name,size,modifiedTime)&key=${apiKey}&pageSize=200${tokenParam}`
      );
      const response = await _gdriveFetch(url, { cache: "no-store" });
      // 일부만 읽은 목록을 정상 결과처럼 돌려주지 않습니다.
      if (!response.ok) throw new Error(`Drive 파일 목록 조회 실패 (${response.status})`);
      const data = await response.json();
      if (Array.isArray(data.files)) {
        files.push(...data.files);
      }
      const nextToken = typeof data.nextPageToken === "string" ? data.nextPageToken.trim() : "";
      if (!nextToken || seenTokens.has(nextToken)) break;
      seenTokens.add(nextToken);
      pageToken = nextToken;
    }

    return files;
  }

  /**
   * Drive 폴더를 스캔하여 실제 존재하는 자막 파일 목록을 반환합니다.
   * metadata.json 대신 실제 파일 기반이므로 404 링크가 발생하지 않습니다.
   *
   * @param {string} rootFolderId - Google Drive 루트 공유 폴더 ID
   * @returns {Promise<Object>} 언어별 파일 목록 [{filename, fileId, downloadUrl, modifiedTime}]
   */
  async scanSubtitleFiles(rootFolderId) {
    const languages = ["ja", "ko", "en", "zh"];
    const result = { ja: [], ko: [], en: [], zh: [] };

    try {
      const subtitlesFolderId = await this._findSubfolder(rootFolderId, "subtitles");
      if (!subtitlesFolderId) return result;

      const folderIds = await Promise.all(
        languages.map(language => this._findSubfolder(subtitlesFolderId, language)),
      );
      const fileGroups = await Promise.all(
        folderIds.map(folderId => folderId ? this._listFilesInFolder(folderId) : []),
      );
      languages.forEach((language, index) => {
        result[language] = fileGroups[index]
          .filter(f => f.name.endsWith(".srt"))
          .map(f => ({
          filename: f.name,
          fileId: f.id,
          downloadUrl: this.getDownloadUrl(f.id),
          size: parseInt(f.size) || 0,
          modifiedTime: f.modifiedTime || null,
          }));
      });
    } catch (e) {
      console.warn("[Jimaku GDrive] 폴더 스캔 실패:", e.message);
      // 호출부가 "비어 있음" 과 "읽지 못함" 을 구분할 수 있도록 다시 던집니다.
      throw e;
    }

    return result;
  }

  /**
   * URL을 정규화합니다 (자동 자막 매칭용).
   * 백엔드의 _normalize_url과 동일한 로직.
   *
   * @param {string} url - 정규화할 URL
   * @returns {string} 정규화된 URL
   */
  static normalizeUrl(url) {
    try {
      const parsed = new URL(url);
      const host = parsed.hostname.toLowerCase().replace("www.", "");

      if (host.includes("youtube.com")) {
        const videoId = parsed.searchParams.get("v");
        if (videoId) return `youtube:${videoId}`;
      }
      if (host.includes("youtu.be")) {
        const videoId = parsed.pathname.replace(/^\//, "");
        if (videoId) return `youtube:${videoId}`;
      }

      return `${parsed.protocol}//${host}${parsed.pathname}`;
    } catch {
      return url;
    }
  }

  /**
   * 영상별·자막별 사용자 설정 저장 키를 생성합니다.
   * 같은 세션의 로컬/Google Drive 사본은 같은 키를 사용하고,
   * 같은 영상의 새 개선 세션은 별도 키를 사용합니다.
   */
  static buildSubtitlePreferenceKey({
    url = "",
    language = "",
    sessionId = "",
    filename = "",
    source = "",
  } = {}) {
    const normalizedUrl = url ? JimakuGDrive.normalizeUrl(url) : "unknown-url";
    const normalizedLanguage = String(language || "unknown-language").toLowerCase();
    const filenameStem = String(filename || "").replace(/\.srt$/i, "");
    const subtitleIdentity = String(sessionId || filenameStem || `${source}:unknown-subtitle`);
    return ["v2", normalizedUrl, normalizedLanguage, subtitleIdentity]
      .map((part) => encodeURIComponent(part))
      .join("|");
  }

  /**
   * 텍스트에서 에피소드 정수 번호를 추출합니다.
   * @param {string} text
   * @returns {number|null}
   */
  static extractEpisodeNumber(text) {
    if (!text) return null;
    const normalized = text
      .replace(/＃/g, "#")
      .replace(/：/g, ":")
      .replace(/　/g, " ")
      .replace(/[０-９]/g, s => String.fromCharCode(s.charCodeAt(0) - 0xFEE0));

    const patterns = [
      /(?:\b|[\._-])(?:E|EP|Episode|S\d+E)\.?\s*0*(\d+)(?:\b|[\._-])/i,
      /(?:제|第)\s*0*(\d+)\s*(?:화|회|話)/i,
      /(?:\b|\s)0*(\d+)\s*(?:화|회|話)/i,
      /#\s*0*(\d+)(?:\b|\s|[\.:])/i,
      /^\s*0*(\d+)\s*[\.:\s-]/i,
      /\b(?:시즌\s*\d+\s*)?0*(\d+)\s*부\b/i,
    ];

    for (const pat of patterns) {
      const m = normalized.match(pat);
      if (m) {
        const num = parseInt(m[1], 10);
        if (!isNaN(num)) return num;
      }
    }
    return null;
  }

  /**
   * metadata.json 내에서 특정 URL에 해당하는 자막을 검색합니다.
   * 동일 URL에 복수 에피소드가 있으면 title/에피소드 번호 일치도를 최우선 평가합니다.
   *
   * @param {Object} metadata - fetchMetadata의 반환값
   * @param {string} url - 매칭할 페이지 URL
   * @param {string} language - 언어 코드 ("ja" 또는 "ko")
   * @param {string} [title=""] - 탭/영상 제목 힌트
   * @returns {Object|null} {sessionId, downloadUrl, title} 또는 null
   */
  static titleAffinity(title, info) {
    if (!title) return 0;
    const queryEp = this.extractEpisodeNumber(title);
    const sessionEp = this.extractEpisodeNumber(info.title || "")
      ?? this.extractEpisodeNumber(info.episode_label || "");
    let score = queryEp != null && sessionEp != null
      ? (queryEp === sessionEp ? 10000 : -5000)
      : (queryEp != null ? -500 : 0);
    const normalize = value => String(value).toLowerCase().replace(/[^\p{L}\p{N}_\s]/gu, " ");
    const target = normalize(`${info.title || ""} ${info.program_name || ""}`);
    for (const token of normalize(title).split(/\s+/).filter(t => t.length >= 2)) {
      if (target.includes(token)) score += 100;
    }
    return score;
  }

  findSubtitleByUrl(metadata, url, language, title = "") {
    const normalizedUrl = JimakuGDrive.normalizeUrl(url);
    let bestMatch = null;
    let bestScore = -Infinity;
    let bestRecencyKey = "";

    for (const [sessionId, info] of Object.entries(metadata)) {
      const sessionUrl = info.url;
      if (!sessionUrl) continue;
      if (JimakuGDrive.normalizeUrl(sessionUrl) !== normalizedUrl) continue;

      const files = info.files || {};
      const downloadUrl = files[language];
      if (!downloadUrl) continue;
      const status = String(info.status || "").toLowerCase();
      if (status && status !== "done" && status !== "done_ko_only") continue;
      if (status === "done_ko_only" && language !== "ko") continue;
      const experimentalLabels = new Set(["ocr 보강", "ocr보강", "타입 보정", "타입보정", "ocr assist", "ocr_assist", "ocr-assist"]);
      if ((Array.isArray(info.labels) ? info.labels : []).some(label => experimentalLabels.has(String(label).toLowerCase()))
        || /\[(?:ocr 보강|타입 보정|ocr assist)\]/i.test(info.title || "")) continue;

      const updatedAt = info.updated_at || "";
      const createdAt = info.created_at || "";
      const recency = Date.parse(updatedAt) || Date.parse(createdAt) || 0;
      const isLiveCache = String(sessionId).startsWith("live_")
        || String(info.source_kind || "").toLowerCase().endsWith("_subtitles");
      const qualityTier = isLiveCache ? "0" : "1";
      const recencyKey = `${qualityTier}|${String(recency).padStart(16, "0")}|${sessionId}`;
      const rawAffinity = JimakuGDrive.titleAffinity(title, info);
      // 명시적 회차 불일치(rawAffinity < 0)에는 녹음 가산점을 주지 않습니다.
      // 반환 객체의 titleAffinity 에는 가산점 없는 순수 일치도를 넣어 로컬 후보와 같은 척도로 비교합니다.
      const score = rawAffinity + (!isLiveCache && rawAffinity >= 0 ? 50000 : 0);
      if (!bestMatch || score > bestScore || (score === bestScore && recencyKey > bestRecencyKey)) {
        bestScore = score;
        bestRecencyKey = recencyKey;
        bestMatch = {
          sessionId,
          downloadUrl,
          title: info.title || "",
          filename: info.filename || "",
          subtitleSyncOffsetSeconds: info.subtitle_sync_offset_seconds != null
            && Number.isFinite(Number(info.subtitle_sync_offset_seconds))
            ? Number(info.subtitle_sync_offset_seconds)
            : null,
          updatedAt,
          createdAt,
          status,
          titleAffinity: rawAffinity,
        };
      }
    }

    return bestMatch;
  }

  /**
   * 공개 폴더 내에서 metadata.json 파일을 검색합니다.
   * Google Drive API v3 + API 키를 사용하여 백엔드 없이도 작동합니다.
   *
   * @param {string} folderId - Google Drive 폴더 ID
   * @returns {Promise<string|null>} metadata.json의 다운로드 URL 또는 null
   */
  async findMetadataInFolder(folderId) {
    return this.findFileInFolder(folderId, "metadata.json");
  }

  /** 공개 폴더 안의 지정 파일을 찾아 다운로드 URL을 반환합니다. */
  async findFileInFolder(folderId, filename) {
    try {
      const safeName = String(filename || "").replace(/'/g, "\\'");
      const query = encodeURIComponent(`'${folderId}' in parents and name='${safeName}' and trashed=false`);
      const url = this._addCacheBuster(`https://www.googleapis.com/drive/v3/files?q=${query}&fields=files(id)&key=${await _gdriveApiKey()}`);
      const response = await _gdriveFetch(url, { cache: "no-store" });

      if (!response.ok) return null;

      const data = await response.json();
      const files = data.files || [];

      if (files.length > 0) {
        return this.getDownloadUrl(files[0].id);
      }
    } catch (e) {
      console.warn(`[Jimaku GDrive] 폴더 내 ${filename} 검색 실패:`, e.message);
    }

    return null;
  }

  /** 공개 파일 ID에서 그 파일이 들어 있는 부모 폴더 ID를 찾습니다. */
  async findParentFolderId(fileId) {
    if (!fileId) return null;
    try {
      const url = this._addCacheBuster(
        `https://www.googleapis.com/drive/v3/files/${encodeURIComponent(fileId)}?fields=parents&key=${await _gdriveApiKey()}`
      );
      const response = await _gdriveFetch(url, { cache: "no-store" });
      if (!response.ok) return null;
      const data = await response.json();
      return Array.isArray(data.parents) && data.parents.length > 0 ? data.parents[0] : null;
    } catch (e) {
      console.warn("[Jimaku GDrive] 부모 폴더 검색 실패:", e.message);
      return null;
    }
  }

  /**
   * 연결 테스트 — metadata.json URL에 접근 가능한지 확인합니다.
   *
   * @param {string} metadataUrl - metadata.json의 공유 다운로드 URL
   * @returns {Promise<boolean>} 접근 가능 여부
   */
  async testConnection(metadataUrl) {
    try {
      const data = await this.fetchMetadata(metadataUrl);
      return typeof data === "object" && data !== null;
    } catch {
      return false;
    }
  }

  /**
   * SRT 콘텐츠의 첫 줄에서 JIMAKU_META 헤더를 추출합니다.
   *
   * @param {string} srtContent - SRT 파일 전체 내용
   * @returns {Object|null} {title, url, session_id, duration_seconds, created_at} 또는 null
   */
  static parseSrtMeta(srtContent) {
    if (!srtContent) return null;
    const prefix = ";; JIMAKU_META: ";
    const firstLine = srtContent.split("\n", 1)[0];
    if (!firstLine.startsWith(prefix)) return null;
    try {
      return JSON.parse(firstLine.slice(prefix.length));
    } catch {
      return null;
    }
  }
}

// 글로벌 싱글턴
const jimakuGDrive = new JimakuGDrive();
