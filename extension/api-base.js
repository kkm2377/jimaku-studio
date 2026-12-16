(function (root) {
  'use strict';

  const DEFAULT_API_BASES = Object.freeze([
    'http://jimaku.local:8000',
    'http://localhost:8000',
  ]);
  const SERVER_HEALTH_TIMEOUT_MS = 2500;
  const RESOLVED_BASE_TTL_MS = 5 * 60 * 1000;

  function normalizeServerBase(value) {
    if (value === null || value === undefined) return '';
    const text = String(value).trim().replace(/\/+$/, '');
    if (!text) return '';
    let url;
    try {
      url = new URL(/^[a-zA-Z][a-zA-Z0-9+.-]*:\/\//.test(text) ? text : `http://${text}`);
    } catch (_error) {
      return '';
    }
    if (url.protocol !== 'http:' && url.protocol !== 'https:') return '';
    if (!url.hostname) return '';
    const path = url.pathname === '/' ? '' : url.pathname.replace(/\/+$/, '');
    return `${url.protocol}//${url.host}${path}`;
  }

  function candidateServerBases(explicitServerBase) {
    const explicit = normalizeServerBase(explicitServerBase);
    if (explicit) return [explicit];
    return DEFAULT_API_BASES.slice();
  }

  async function isServerBaseHealthy(fetchImpl, base, timeoutMs = SERVER_HEALTH_TIMEOUT_MS) {
    if (typeof fetchImpl !== 'function') {
      throw new TypeError('fetchImpl must be a function');
    }
    const normalized = normalizeServerBase(base);
    if (!normalized) return false;
    const controller = typeof AbortController === 'function' ? new AbortController() : null;
    const timer = controller && timeoutMs > 0
      ? setTimeout(() => controller.abort(), timeoutMs)
      : null;
    try {
      const response = await fetchImpl(
        `${normalized}/health`,
        controller ? { signal: controller.signal } : undefined,
      );
      if (!response || !response.ok) return false;
      const body = await response.json().catch(() => null);
      return Boolean(body) && body.service === 'jimaku' && body.status === 'healthy';
    } catch (_error) {
      return false;
    } finally {
      if (timer) clearTimeout(timer);
    }
  }

  function createServerBaseResolver(options = {}) {
    const {
      readStoredServerBase,
      fetchImpl = fetch,
      timeoutMs = SERVER_HEALTH_TIMEOUT_MS,
      bases = DEFAULT_API_BASES,
      cacheTtlMs = RESOLVED_BASE_TTL_MS,
      now = () => Date.now(),
    } = options || {};
    if (typeof readStoredServerBase !== 'function') {
      throw new TypeError('readStoredServerBase must be a function');
    }
    let cachedBase = '';
    let cachedAt = 0;
    let inFlight = null;

    function readCachedBase() {
      if (!cachedBase) return '';
      if (cacheTtlMs > 0 && now() - cachedAt >= cacheTtlMs) {
        cachedBase = '';
        cachedAt = 0;
        return '';
      }
      return cachedBase;
    }

    async function discoverBase(candidates) {
      for (const candidate of candidates) {
        const base = normalizeServerBase(candidate);
        if (!base || !bases.includes(candidate)) continue;
        if (await isServerBaseHealthy(fetchImpl, base, timeoutMs)) return base;
      }
      throw new Error('지마쿠 서버에 연결할 수 없습니다.');
    }

    async function resolve(force = false) {
      const stored = normalizeServerBase(await readStoredServerBase());
      if (stored) {
        cachedBase = stored;
        cachedAt = now();
        return stored;
      }
      if (!force) {
        const cached = readCachedBase();
        if (cached) return cached;
      }
      if (!inFlight) {
        const attempt = discoverBase(candidateServerBases(''))
          .then(base => {
            cachedBase = base;
            cachedAt = now();
            return base;
          })
          .finally(() => {
            if (inFlight === attempt) inFlight = null;
          });
        inFlight = attempt;
      }
      return inFlight;
    }

    // 진행 중인 프로브는 그대로 두어 중복 요청을 막습니다.
    // 저장된 주소가 있으면 resolve() 가 그 주소를 먼저 쓰므로 무효화해도 안전합니다.
    function invalidate() {
      cachedBase = '';
      cachedAt = 0;
    }

    return Object.freeze({ resolve, invalidate });
  }

  root.JimakuApiBase = Object.freeze({
    DEFAULT_API_BASES,
    SERVER_HEALTH_TIMEOUT_MS,
    RESOLVED_BASE_TTL_MS,
    normalizeServerBase,
    candidateServerBases,
    isServerBaseHealthy,
    createServerBaseResolver,
  });
})(typeof globalThis !== 'undefined' ? globalThis : this);
