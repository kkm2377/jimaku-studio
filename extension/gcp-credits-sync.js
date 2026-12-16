/**
 * Google Cloud Billing Credits 탭 실시간 파서 및 자동 동기화 콘텐츠 스크립트.
 * Node 테스트 환경(module.exports)과 브라우저 Content Script 양쪽에서 동작합니다.
 */
(function (root, factory) {
  const api = factory();
  if (typeof module === "object" && module.exports) {
    module.exports = api;
  }
  if (root && typeof root === "object") {
    root.JimakuGcpCreditsSync = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict";

  const MAX_SCAN_WAIT_MS = 15000;
  const RETRY_INTERVAL_MS = 500;
  const TOAST_DURATION_MS = 3500;
  const TOAST_ID = "jimaku-gcp-sync-toast";

  const MONTH_MAP = {
    jan: 1,
    january: 1,
    feb: 2,
    february: 2,
    mar: 3,
    march: 3,
    apr: 4,
    april: 4,
    may: 5,
    jun: 6,
    june: 6,
    jul: 7,
    july: 7,
    aug: 8,
    august: 8,
    sep: 9,
    sept: 9,
    september: 9,
    oct: 10,
    october: 10,
    nov: 11,
    november: 11,
    dec: 12,
    december: 12,
  };

  /**
   * GCP Billing URL에서 결제 계정 ID, 프로젝트 ID, authuser, Credits 페이지 여부를 추출합니다.
   */
  function extractBillingContextFromUrl(href) {
    const raw = String(href || "").trim();
    const result = {
      billing_account_id: "",
      project_id: "",
      authuser: "",
      is_credits_page: false,
    };
    if (!raw) return result;

    let pathname = raw;
    let searchParams = null;
    try {
      const parsed = new URL(raw, "https://console.cloud.google.com");
      pathname = parsed.pathname || "";
      searchParams = parsed.searchParams;
    } catch (_error) {
      pathname = raw.split("?")[0] || "";
    }

    const billingMatch = pathname.match(/\/billing\/([0-9A-Z]{6}-[0-9A-Z]{6}-[0-9A-Z]{6})/i);
    if (billingMatch) {
      result.billing_account_id = billingMatch[1].toUpperCase();
    }

    if (searchParams) {
      result.project_id = String(searchParams.get("project") || "").trim();
      result.authuser = String(searchParams.get("authuser") || "").trim();
    } else {
      const projMatch = raw.match(/[?&]project=([^&#]+)/i);
      const authMatch = raw.match(/[?&]authuser=([^&#]+)/i);
      if (projMatch) result.project_id = decodeURIComponent(projMatch[1]).trim();
      if (authMatch) result.authuser = decodeURIComponent(authMatch[1]).trim();
    }

    result.is_credits_page = /\/credits(?:\/|$)/i.test(pathname);
    return result;
  }

  /**
   * 통화 기호·코드가 포함된 금액 문자열을 { currency_code, currency_symbol, amount }로 파싱합니다.
   */
  function parseMoneyText(text) {
    const raw = String(text || "").replace(/\u00A0/g, " ").trim();
    if (!raw || raw === "-" || raw === "—") return null;

    let currencyCode = "";
    let currencySymbol = "";

    if (/US\s*\$|\bUSD\b/i.test(raw)) {
      currencyCode = "USD";
      currencySymbol = "$";
    } else if (/[¥￥]|\bJPY\b/i.test(raw)) {
      currencyCode = "JPY";
      currencySymbol = "¥";
    } else if (/₩|\bKRW\b|원/.test(raw)) {
      currencyCode = "KRW";
      currencySymbol = "₩";
    } else if (/€|\bEUR\b/i.test(raw)) {
      currencyCode = "EUR";
      currencySymbol = "€";
    } else if (/\$/.test(raw)) {
      currencyCode = "USD";
      currencySymbol = "$";
    }

    const numMatch = raw.match(/-?\d[\d,]*(?:\.\d+)?/);
    if (!numMatch) return null;

    const amount = Number(numMatch[0].replace(/,/g, ""));
    if (!Number.isFinite(amount)) return null;

    return {
      currency_code: currencyCode,
      currency_symbol: currencySymbol,
      amount,
    };
  }

  function _formatIsoDate(year, month, day) {
    const y = Number(year);
    const m = Number(month);
    const d = Number(day);
    if (!Number.isInteger(y) || !Number.isInteger(m) || !Number.isInteger(d)) return null;
    if (y < 1970 || y > 2100 || m < 1 || m > 12 || d < 1 || d > 31) return null;
    const probe = new Date(Date.UTC(y, m - 1, d));
    if (
      probe.getUTCFullYear() !== y
      || probe.getUTCMonth() !== m - 1
      || probe.getUTCDate() !== d
    ) {
      return null;
    }
    return `${String(y).padStart(4, "0")}-${String(m).padStart(2, "0")}-${String(d).padStart(2, "0")}`;
  }

  /**
   * 영어·한국어·일본어·ISO 날짜 문자열을 "YYYY-MM-DD"로 정규화합니다.
   */
  function parseCreditDate(text) {
    const raw = String(text || "").replace(/\u00A0/g, " ").trim();
    if (!raw || raw === "-" || raw === "—") return null;

    // 1) YYYY-MM-DD 또는 YYYY/MM/DD
    let match = raw.match(/(\d{4})\s*[-/]\s*(\d{1,2})\s*[-/]\s*(\d{1,2})/);
    if (match) {
      return _formatIsoDate(match[1], match[2], match[3]);
    }

    // 2) 한국어(YYYY년 M월 D일) / 일본어(YYYY年M月D日)
    match = raw.match(/(\d{4})\s*[년年]\s*(\d{1,2})\s*[월月]\s*(\d{1,2})\s*[일日]?/);
    if (match) {
      return _formatIsoDate(match[1], match[2], match[3]);
    }

    // 3) 한국어 점 표기(2026. 11. 27. 또는 2026.11.27)
    match = raw.match(/(\d{4})\s*\.\s*(\d{1,2})\s*\.\s*(\d{1,2})\.?/);
    if (match) {
      return _formatIsoDate(match[1], match[2], match[3]);
    }

    // 4) 영어 Month D, YYYY (예: August 28, 2026 / Nov 27, 2026)
    match = raw.match(/\b([A-Za-z]+)\.?\s+(\d{1,2}),?\s+(\d{4})\b/);
    if (match) {
      const monthNum = MONTH_MAP[match[1].toLowerCase()];
      if (monthNum) {
        return _formatIsoDate(match[3], monthNum, match[2]);
      }
    }

    // 5) 영어 D Month YYYY (예: 28 August 2026)
    match = raw.match(/\b(\d{1,2})\s+([A-Za-z]+)\.?,?\s+(\d{4})\b/);
    if (match) {
      const monthNum = MONTH_MAP[match[2].toLowerCase()];
      if (monthNum) {
        return _formatIsoDate(match[3], monthNum, match[1]);
      }
    }

    return null;
  }

  function _parsePercent(text) {
    const raw = String(text || "").trim();
    if (!raw) return null;
    const match = raw.match(/(-?\d+(?:\.\d+)?)\s*%/);
    if (!match) return null;
    const val = Number(match[1]);
    return Number.isFinite(val) ? val : null;
  }

  function _resolveColumnMap(headers, rows) {
    const normalizedHeaders = Array.isArray(headers)
      ? headers.map((h) => String(h || "").replace(/\s+/g, " ").trim().toLowerCase())
      : [];

    const matchers = {
      name: /credit\s*name|크레딧\s*이름|크레딧명|クレジット名|プロモーション/,
      status: /^status$|상태|ステータス/,
      percent: /percent\s*remaining|남은\s*비율|残高の割合|残り割合|残存率/,
      remaining: /remaining\s*(?:value|amount)|남은\s*금액|残額|残高/,
      original: /original\s*(?:value|amount)|원래\s*금액|元の金額|初期金額/,
      start: /start\s*date|effective\s*date|시작일|開始日/,
      end: /end\s*date|expiration\s*date|종료일|만료일|終了日/,
      credit_id: /credit\s*id|크레딧\s*id|クレジット\s*id/,
    };

    const colMap = {};
    const usedIndices = new Set();

    for (const [key, regex] of Object.entries(matchers)) {
      const idx = normalizedHeaders.findIndex((h, i) => !usedIndices.has(i) && h && regex.test(h));
      if (idx !== -1) {
        colMap[key] = idx;
        usedIndices.add(idx);
      }
    }

    // 헤더가 누락되었거나 일부만 일치할 때 표준 GCP Credits 테이블 컬럼 위치 폴백
    const maxRowLen = rows.reduce((max, row) => Math.max(max, Array.isArray(row) ? row.length : 0), 0);
    const fallbackOrder = {
      name: 0,
      status: 1,
      percent: 2,
      remaining: 3,
      original: 4,
      start: 5,
      end: 6,
      credit_id: 7,
    };
    for (const [key, fallbackIdx] of Object.entries(fallbackOrder)) {
      if (colMap[key] == null && fallbackIdx < maxRowLen && !usedIndices.has(fallbackIdx)) {
        colMap[key] = fallbackIdx;
        usedIndices.add(fallbackIdx);
      }
    }

    return colMap;
  }

  /**
   * GCP Credits 테이블의 헤더와 행 배열에서 활성 무료 크레딧 스냅샷을 추출합니다.
   */
  function parseCreditsTableFromRows(headers, rows, url) {
    if (!Array.isArray(rows) || rows.length === 0) return null;

    const cleanRows = rows
      .filter((row) => Array.isArray(row) && row.some((cell) => String(cell || "").trim()))
      .map((row) => row.map((cell) => String(cell || "").replace(/\s+/g, " ").trim()));
    if (cleanRows.length === 0) return null;

    const colMap = _resolveColumnMap(headers, cleanRows);
    const getCell = (row, key) => {
      const idx = colMap[key];
      return idx != null && idx < row.length ? row[idx] : "";
    };

    const candidates = [];
    for (let i = 0; i < cleanRows.length; i += 1) {
      const row = cleanRows[i];
      const nameText = getCell(row, "name");
      const statusText = getCell(row, "status");
      const percentText = getCell(row, "percent");
      const remainingText = getCell(row, "remaining");
      const originalText = getCell(row, "original");
      const startText = getCell(row, "start");
      const endText = getCell(row, "end");

      // 표 안에 반복 삽입된 헤더 행 방어
      if (
        /^(credit\s*name|크레딧\s*이름|クレジット名)$/i.test(nameText)
        && /^(status|상태|ステータス)$/i.test(statusText)
      ) {
        continue;
      }

      // 만료 완료된 행은 건너뜀 (단, 'Expiring in ...' / '만료 예정' / '3일 후 만료'는 유지)
      const isExpired = /\bexpired\b|만료됨|期限切れ/i.test(statusText);
      if (isExpired) continue;

      const remainingMoney = parseMoneyText(remainingText);
      const originalMoney = parseMoneyText(originalText);
      const startDate = parseCreditDate(startText);
      const endDate = parseCreditDate(endText);

      let percent = _parsePercent(percentText);
      if (percent == null && remainingMoney && originalMoney && originalMoney.amount > 0) {
        percent = Math.round((remainingMoney.amount / originalMoney.amount) * 100);
      }

      const hasPositiveBalance = (remainingMoney?.amount ?? 0) > 0;
      // "비활성" 은 "활성" 을 포함하므로 먼저 걸러냅니다.
      const isInactive = /비활성|\binactive\b|無効/i.test(statusText);
      const isActiveOrExpiring = !isInactive
        && /\bactive\b|\bexpiring\b|활성|만료|유효|有効|期限/i.test(statusText);
      if (!isActiveOrExpiring && !hasPositiveBalance && !originalMoney) {
        continue;
      }

      const isPreferredName = /welcome\s*credit|free\s*trial|무료\s*체험|無料トライアル|ウェルカム/i.test(nameText);
      let score = 0;
      if (isPreferredName) score += 1000;
      if (isActiveOrExpiring) score += 100;
      if (hasPositiveBalance) score += 10;
      if (endDate) score += 1;

      candidates.push({
        index: i,
        score,
        nameText,
        statusText,
        percent,
        remainingMoney,
        originalMoney,
        startDate,
        endDate,
      });
    }

    if (candidates.length === 0) return null;

    candidates.sort((a, b) => {
      if (b.score !== a.score) return b.score - a.score;
      const remDiff = (b.remainingMoney?.amount ?? 0) - (a.remainingMoney?.amount ?? 0);
      if (remDiff !== 0) return remDiff;
      return a.index - b.index;
    });

    const best = candidates[0];
    const ctx = extractBillingContextFromUrl(url || "");
    const primaryMoney = best.remainingMoney || best.originalMoney;
    const defaultBillingUrl = ctx.billing_account_id
      ? `https://console.cloud.google.com/billing/${ctx.billing_account_id}/credits`
      : "https://console.cloud.google.com/billing";

    return {
      billing_console_url: String(url || "").trim() || defaultBillingUrl,
      billing_account_id: ctx.billing_account_id,
      project_label: ctx.project_id || best.nameText || "Jimaku GCP 무료 크레딧",
      synced_credit_name: best.nameText,
      synced_status_text: best.statusText,
      currency_code: primaryMoney ? primaryMoney.currency_code : "",
      currency_symbol: primaryMoney ? primaryMoney.currency_symbol : "",
      synced_remaining_amount: best.remainingMoney ? best.remainingMoney.amount : null,
      synced_original_amount: best.originalMoney ? best.originalMoney.amount : null,
      synced_percent_remaining: best.percent,
      trial_start_date: best.startDate,
      trial_end_date: best.endDate,
      last_synced_at: new Date().toISOString(),
    };
  }

  /**
   * DOM 내 표준 table 또는 ARIA role="table" 요소에서 크레딧 스냅샷을 스캔합니다.
   */
  function scanDocumentForCredits(doc, href) {
    if (!doc || typeof doc.querySelectorAll !== "function") return null;
    const tables = Array.from(doc.querySelectorAll('table, [role="table"], [role="grid"]'));

    for (const table of tables) {
      const isNativeTable = String(table.tagName || "").toUpperCase() === "TABLE";
      let headers = [];
      let rows = [];

      if (isNativeTable) {
        const theadRows = Array.from(table.querySelectorAll("thead tr"));
        const headerRow = theadRows.length > 0
          ? theadRows[theadRows.length - 1]
          : Array.from(table.querySelectorAll("tr")).find((tr) => tr.querySelector("th"));

        if (headerRow) {
          headers = Array.from(headerRow.querySelectorAll("th, td"))
            .map((cell) => (cell.innerText || cell.textContent || "").replace(/\s+/g, " ").trim());
        }

        const bodyRows = Array.from(table.querySelectorAll("tbody tr"));
        const targetRows = bodyRows.length > 0
          ? bodyRows
          : Array.from(table.querySelectorAll("tr")).filter((tr) => tr !== headerRow);

        rows = targetRows.map((tr) =>
          Array.from(tr.querySelectorAll("td, th"))
            .map((cell) => (cell.innerText || cell.textContent || "").replace(/\s+/g, " ").trim())
        );
      } else {
        const allRoleRows = Array.from(table.querySelectorAll('[role="row"]'));
        const headerRoleRow = allRoleRows.find((r) => r.querySelector('[role="columnheader"]'));
        if (headerRoleRow) {
          headers = Array.from(headerRoleRow.querySelectorAll('[role="columnheader"]'))
            .map((cell) => (cell.innerText || cell.textContent || "").replace(/\s+/g, " ").trim());
        } else {
          headers = Array.from(table.querySelectorAll('[role="columnheader"]'))
            .map((cell) => (cell.innerText || cell.textContent || "").replace(/\s+/g, " ").trim());
        }

        rows = allRoleRows
          .filter((r) => r !== headerRoleRow)
          .map((r) =>
            Array.from(r.querySelectorAll('[role="cell"], [role="gridcell"]'))
              .map((cell) => (cell.innerText || cell.textContent || "").replace(/\s+/g, " ").trim())
          )
          .filter((cells) => cells.length > 0);
      }

      const snapshot = parseCreditsTableFromRows(headers, rows, href);
      if (snapshot) return snapshot;
    }

    return null;
  }

  function _snapshotSignature(snapshot) {
    if (!snapshot) return "";
    const copy = Object.assign({}, snapshot);
    delete copy.last_synced_at;
    return JSON.stringify(copy);
  }

  function _showSyncToast(doc) {
    if (!doc || !doc.body) return;
    const prev = doc.getElementById(TOAST_ID);
    if (prev && prev.parentNode) {
      prev.parentNode.removeChild(prev);
    }

    const toast = doc.createElement("div");
    toast.id = TOAST_ID;
    toast.textContent = "Jimaku · 크레딧 동기화 완료";
    toast.setAttribute("role", "status");
    toast.setAttribute("aria-live", "polite");
    toast.style.cssText = [
      "position:fixed",
      "right:20px",
      "bottom:20px",
      "z-index:2147483647",
      "padding:10px 14px",
      "border-radius:10px",
      "background:linear-gradient(135deg,#1d4ed8,#2563eb)",
      "color:#f8fafc",
      "font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif",
      "font-size:12.5px",
      "font-weight:600",
      "letter-spacing:0.1px",
      "box-shadow:0 8px 24px rgba(15,23,42,0.38)",
      "border:1px solid rgba(147,197,253,0.45)",
      "pointer-events:none",
      "opacity:1",
      "transition:opacity 0.25s ease",
    ].join(";");

    doc.body.appendChild(toast);
    setTimeout(() => {
      toast.style.opacity = "0";
      setTimeout(() => {
        if (toast.parentNode) toast.parentNode.removeChild(toast);
      }, 280);
    }, TOAST_DURATION_MS);
  }

  // 브라우저 Content Script 실행부
  if (typeof document !== "undefined" && typeof window !== "undefined" && typeof chrome !== "undefined" && chrome?.runtime?.sendMessage) {
    let lastSentSignature = "";
    let activeObserver = null;
    let retryTimer = null;
    let stopTimer = null;
    let debounceTimer = null;
    let lastObservedHref = window.location.href;
    let saveRetryCount = 0;
    const MAX_SAVE_RETRIES = 5;
    const SAVE_RETRY_DELAY_MS = 30000;

    const cleanupWatchers = () => {
      if (activeObserver) {
        activeObserver.disconnect();
        activeObserver = null;
      }
      if (retryTimer) {
        clearInterval(retryTimer);
        retryTimer = null;
      }
      if (stopTimer) {
        clearTimeout(stopTimer);
        stopTimer = null;
      }
      if (debounceTimer) {
        clearTimeout(debounceTimer);
        debounceTimer = null;
      }
    };

    const sendSnapshot = (snapshot, { showToastOnSuccess = true } = {}) => {
      if (!snapshot) return false;
      const sig = _snapshotSignature(snapshot);
      if (sig === lastSentSignature) return true;
      lastSentSignature = sig;

      try {
        chrome.runtime.sendMessage({ type: "GCP_CREDITS_SYNCED", snapshot }, (response) => {
          if (chrome.runtime?.lastError) {
            // 전송 실패 시 다음 스캔에서 재시도 가능하도록 서명 초기화
            lastSentSignature = "";
            return;
          }
          if (response && response.ok === false) {
            // 서버 저장이 실패했습니다(서버 꺼짐 등). 서명을 비우고 감시를 다시 시작해
            // 새로고침 없이도 다시 보냅니다. 재시도는 횟수를 제한합니다.
            lastSentSignature = "";
            if (saveRetryCount < MAX_SAVE_RETRIES) {
              saveRetryCount += 1;
              setTimeout(() => startCreditsWatcher(), SAVE_RETRY_DELAY_MS);
            }
            return;
          }
          saveRetryCount = 0;
          if (showToastOnSuccess && (!response || response.ok !== false)) {
            _showSyncToast(document);
          }
        });
      } catch (_error) {
        lastSentSignature = "";
        return false;
      }
      return true;
    };

    const tryScanAndSync = () => {
      const href = window.location.href;
      if (!extractBillingContextFromUrl(href).is_credits_page) return false;
      const snapshot = scanDocumentForCredits(document, href);
      if (!snapshot) return false;
      const sent = sendSnapshot(snapshot, { showToastOnSuccess: true });
      if (sent) {
        cleanupWatchers();
      }
      return sent;
    };

    const startCreditsWatcher = () => {
      cleanupWatchers();
      if (!extractBillingContextFromUrl(window.location.href).is_credits_page) return;
      if (tryScanAndSync()) return;

      const rootNode = document.body || document.documentElement;
      if (rootNode && typeof MutationObserver !== "undefined") {
        activeObserver = new MutationObserver(() => {
          if (debounceTimer) clearTimeout(debounceTimer);
          debounceTimer = setTimeout(() => {
            tryScanAndSync();
          }, 150);
        });
        activeObserver.observe(rootNode, {
          childList: true,
          subtree: true,
          characterData: true,
        });
      }

      retryTimer = setInterval(() => {
        tryScanAndSync();
      }, RETRY_INTERVAL_MS);

      stopTimer = setTimeout(() => {
        cleanupWatchers();
      }, MAX_SCAN_WAIT_MS);
    };

    // Angular SPA 내부 라우팅으로 /credits 탭에 진입할 때도 자동 감지
    const checkHrefChange = () => {
      const currentHref = window.location.href;
      if (currentHref === lastObservedHref) return;
      lastObservedHref = currentHref;
      if (extractBillingContextFromUrl(currentHref).is_credits_page) {
        startCreditsWatcher();
      } else {
        cleanupWatchers();
      }
    };

    window.addEventListener("popstate", checkHrefChange);
    window.addEventListener("hashchange", checkHrefChange);
    setInterval(checkHrefChange, 1000);

    startCreditsWatcher();

    if (chrome.runtime.onMessage?.addListener) {
      chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
        if (message?.type !== "READ_GCP_CREDITS_NOW") return;
        const href = window.location.href;
        const snapshot = scanDocumentForCredits(document, href);
        if (snapshot) {
          lastSentSignature = _snapshotSignature(snapshot);
          _showSyncToast(document);
        }
        sendResponse({ ok: Boolean(snapshot), snapshot: snapshot || null });
      });
    }
  }

  return {
    extractBillingContextFromUrl,
    parseMoneyText,
    parseCreditDate,
    parseCreditsTableFromRows,
    scanDocumentForCredits,
  };
});
