/** 영상·시리즈별 프리셋 선택과 팝업 입력 복원 규칙. */
(function (root) {
  const STORAGE_KEY = 'hintPresetChoices';
  const MAX_CHOICES = 100;

  function normalizedText(value) {
    return String(value || '').normalize('NFKC').toLocaleLowerCase().replace(/[^\p{L}\p{N}]/gu, '');
  }

  function cleanSeriesTitle(title) {
    return String(title || '').normalize('NFKC')
      .replace(/\s*(?:\||[-–—])\s*(?:TVING|Netflix|Prime Video|YouTube)\s*$/i, '')
      .replace(/^\s*\d+\.\s*/, '')
      .replace(/\s*(?:제\s*)?\d+\s*(?:화|회|편)\s*$/u, '')
      .replace(/\s*(?:[-:–—]\s*)?\b(?:episode|ep)\s*\d+\s*$/i, '').trim();
  }

  function seriesTitle(title) {
    const cleaned = cleanSeriesTitle(title);
    const compact = normalizedText(cleaned);
    return /^(?:netflix|tving|primevideo|youtube|넷플릭스|티빙|제목확인중)$/.test(compact) ? '' : compact;
  }

  function targetKeys(tab) {
    try {
      const url = new URL(tab?.url || '');
      if (!['http:', 'https:'].includes(url.protocol)) return { video: '', series: '' };
      const host = url.hostname.toLowerCase().replace(/^www\./, '');
      let video = url.href;
      const isPrimeHost = host === 'primevideo.com' || host.endsWith('.primevideo.com');
      const primeDetail = isPrimeHost
        && (url.pathname.match(/\/detail\/([\w-]+)/) || [])[1];
      if ((host === 'tving.com' && /^\/player\/[\w-]+\/?$/.test(url.pathname))
        || (host === 'netflix.com' && /^\/watch\/\d+\/?$/.test(url.pathname))) {
        video = `${host}${url.pathname.replace(/\/$/, '')}`;
      } else if (primeDetail) {
        // 프라임은 /ref= 접미사·쿼리·지역 서브도메인이 바뀌어도 같은 detail ID로 기억합니다.
        video = `primevideo.com/detail/${primeDetail}`;
      } else if (host === 'youtube.com' && url.pathname === '/watch' && url.searchParams.get('v')) {
        video = `${host}/watch?v=${url.searchParams.get('v')}`;
      }
      const series = seriesTitle(tab?.title);
      return { video, series: series ? `${host}:${series}` : '' };
    } catch (_error) {
      return { video: '', series: '' };
    }
  }

  function titleMatches(title, name) {
    const candidate = normalizedText(name);
    if (!candidate) return false;
    const cleaned = cleanSeriesTitle(title);
    // 작품 전체 이름 또는 콜론 앞의 시리즈 이름만 비교합니다.
    // Lost를 Lost in Space에 적용하는 부분 문자열 오인은 피합니다.
    return seriesTitle(title) === candidate
      || normalizedText(cleaned.split(/[:：]/u)[0]) === candidate;
  }

  function matchedPreset(presets, title) {
    const matches = presets.filter((preset) => {
      const declared = /^(?:프로그램|작품|show|series)\s*:\s*(.+)$/im.exec(preset.contextHint || '')?.[1];
      return titleMatches(title, preset.name) || (declared && titleMatches(title, declared));
    });
    return matches.length === 1 ? matches[0] : null;
  }

  function resolve(presets, tab, state = {}) {
    const keys = targetKeys(tab);
    const available = presets.filter((preset) => preset.deletedAt == null);
    const videoChoice = state.videos?.[keys.video];
    const seriesChoice = state.series?.[keys.series];
    const saved = videoChoice || seriesChoice;
    const preset = saved
      ? available.find((item) => item.id === saved.presetId)
      : matchedPreset(available, tab?.title);
    const dirty = Boolean(videoChoice?.dirty && (!videoChoice.presetId || preset));
    return {
      presetId: preset?.id || '',
      contextHint: dirty ? String(videoChoice.contextHint || '') : preset?.contextHint || '',
      labels: dirty ? String(videoChoice.labels || '') : preset?.labels || '',
      dirty,
      reason: saved ? (preset || !saved.presetId ? 'saved' : 'missing') : (preset ? 'matched' : 'none'),
    };
  }

  function bounded(entries) {
    return Object.fromEntries(Object.entries(entries)
      .sort((a, b) => (b[1].updatedAt || 0) - (a[1].updatedAt || 0))
      .slice(0, MAX_CHOICES));
  }

  function remember(state, tab, choice, { series = false } = {}) {
    const keys = targetKeys(tab);
    const next = { videos: { ...(state?.videos || {}) }, series: { ...(state?.series || {}) } };
    const updatedAt = Date.now();
    if (keys.video) next.videos[keys.video] = {
      presetId: String(choice.presetId || ''),
      contextHint: String(choice.contextHint || '').slice(0, 20000),
      labels: String(choice.labels || '').slice(0, 5000),
      dirty: choice.dirty === true,
      updatedAt,
    };
    if (series && keys.series) next.series[keys.series] = {
      presetId: String(choice.presetId || ''), updatedAt,
    };
    return { videos: bounded(next.videos), series: bounded(next.series) };
  }

  const api = { STORAGE_KEY, targetKeys, resolve, remember, titleMatches };
  root.JimakuPresetSelection = api;
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
})(globalThis);
