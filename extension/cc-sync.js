(function initJimakuCcSync(root, factory) {
  const api = factory();
  root.JimakuCcSync = api;
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function createCcSyncApi() {
  "use strict";

  // 한국어 CC 자막과 녹음 STT 자막을 비교해 실시간 싱크 오프셋을 추정한다.
  // 부호 규칙: 화면 표시 시각 = effectiveTime + subtitleBaseOffset + subtitleOffset.
  // 따라서 제안 오프셋 = (rec.start - 기준 시각) - subtitleBaseOffset 이다.

  const TAG_RE = /<[^>]+>/g;
  const BRACKET_RE = /\[[^\]]*\]|\([^)]*\)|（[^）]*）|［[^］]*］/g;
  const SPEAKER_DASH_RE = /(?:^|\s)[-–—]+\s*/g;
  const NON_WORD_RE = /[^\p{L}\p{N}]+/gu;

  const LOCAL_CLUSTER_TOLERANCE_SECONDS = 1.2;
  const LIVE_CLUSTER_TOLERANCE_SECONDS = 1.5;
  const LIVE_SECOND_BEST_EXCLUSION_SECONDS = 2.0;
  const LOCAL_MIN_WINDOW_CUES = 6;
  const LOCAL_WIDE_WINDOW_SECONDS = 240;
  const COMBO_MAX_GAP_SECONDS = 3.0;
  const LIVE_NEAR_BEST_MARGIN = 0.15;

  const NAMED_ENTITIES = {
    amp: "&",
    lt: "<",
    gt: ">",
    quot: "\"",
    apos: "'",
    nbsp: " ",
  };

  function roundOffset1(value) {
    const num = Number(value);
    if (!Number.isFinite(num)) return 0;
    const rounded = Math.round(num * 10) / 10;
    // -0 이 화면이나 비교에 섞이지 않도록 0 으로 고정한다.
    return rounded === 0 ? 0 : rounded;
  }

  function roundMillis(value) {
    const rounded = Math.round(Number(value) * 1000) / 1000;
    return rounded === 0 ? 0 : rounded;
  }

  function decodeHtmlEntities(text) {
    return String(text == null ? "" : text).replace(
      /&(#x[0-9a-fA-F]+|#\d+|[a-zA-Z]+);/g,
      (whole, body) => {
        if (body[0] === "#") {
          const code = body[1] === "x" || body[1] === "X"
            ? parseInt(body.slice(2), 16)
            : parseInt(body.slice(1), 10);
          if (!Number.isFinite(code) || code <= 0 || code > 0x10ffff) return whole;
          const ch = String.fromCodePoint(code);
          return ch === "\u00a0" ? " " : ch;
        }
        const named = NAMED_ENTITIES[body.toLowerCase()];
        return named === undefined ? whole : named;
      },
    );
  }

  function normalizeKoreanForSync(text) {
    let value = String(text == null ? "" : text);
    if (typeof value.normalize === "function") value = value.normalize("NFKC");
    value = value.replace(TAG_RE, " ");
    value = decodeHtmlEntities(value);
    // 엔티티로 감싼 태그(&lt;i&gt;)가 풀린 뒤 다시 나타날 수 있어 한 번 더 지운다.
    value = value.replace(TAG_RE, " ");
    value = value.replace(BRACKET_RE, " ");
    value = value.replace(SPEAKER_DASH_RE, " ");
    value = value.replace(NON_WORD_RE, "");
    return value.toLowerCase();
  }

  function isPureSoundEffectCue(text) {
    return normalizeKoreanForSync(text).length === 0;
  }

  function bigramDice(a, b) {
    if (a.length < 2 || b.length < 2) return 0;
    const counts = new Map();
    for (let i = 0; i < a.length - 1; i += 1) {
      const gram = a.slice(i, i + 2);
      counts.set(gram, (counts.get(gram) || 0) + 1);
    }
    let overlap = 0;
    for (let i = 0; i < b.length - 1; i += 1) {
      const gram = b.slice(i, i + 2);
      const left = counts.get(gram) || 0;
      if (left > 0) {
        overlap += 1;
        counts.set(gram, left - 1);
      }
    }
    return (2 * overlap) / ((a.length - 1) + (b.length - 1));
  }

  function lcsRatio(a, b) {
    const prev = new Array(b.length + 1).fill(0);
    const curr = new Array(b.length + 1).fill(0);
    for (let i = 1; i <= a.length; i += 1) {
      for (let j = 1; j <= b.length; j += 1) {
        curr[j] = a[i - 1] === b[j - 1]
          ? prev[j - 1] + 1
          : Math.max(prev[j], curr[j - 1]);
      }
      for (let j = 0; j <= b.length; j += 1) prev[j] = curr[j];
    }
    return (2 * prev[b.length]) / (a.length + b.length);
  }

  function similarityOfNormalized(a, b) {
    if (!a || !b) return 0;
    if (a === b) return 1;
    const shorter = a.length <= b.length ? a : b;
    const longer = a.length <= b.length ? b : a;
    const dice = shorter.length < 4
      ? Math.max(bigramDice(a, b), lcsRatio(a, b))
      : bigramDice(a, b);
    if (shorter.length >= 5 && longer.includes(shorter)) {
      // Netflix 2줄 CC 가 STT 의 짧은 큐 하나를 포함하는 경우를 살린다.
      const bonus = Math.min(0.95, 0.72 + 0.23 * (shorter.length / longer.length));
      return Math.max(dice, bonus);
    }
    return dice;
  }

  function textSimilarity(a, b) {
    return similarityOfNormalized(normalizeKoreanForSync(a), normalizeKoreanForSync(b));
  }

  // ---------------------------------------------------------------- 파싱

  function stripCueMarkup(text) {
    const lines = String(text)
      .replace(/<br\s*\/?>/gi, "\n")
      .replace(TAG_RE, "")
      .split(/\r?\n/);
    return lines
      .map((line) => decodeHtmlEntities(line).replace(/[ \t\u00a0]+/g, " ").trim())
      .filter(Boolean)
      .join("\n");
  }

  // SRT·WebVTT 시각: HH:MM:SS,mmm / HH:MM:SS.mmm / MM:SS.mmm
  function parseClockTimestamp(raw) {
    const match = /^\s*(?:(\d+):)?(\d{1,2}):(\d{1,2})(?:[,.](\d{1,3}))?\s*$/.exec(raw || "");
    if (!match) return NaN;
    const hours = match[1] ? Number(match[1]) : 0;
    const minutes = Number(match[2]);
    const seconds = Number(match[3]);
    const millis = match[4] ? Number(match[4].padEnd(3, "0")) : 0;
    return hours * 3600 + minutes * 60 + seconds + millis / 1000;
  }

  function parseSrtOrVtt(rawText) {
    const text = String(rawText).replace(/^\uFEFF/, "").replace(/\r\n?/g, "\n");
    const blocks = text.split(/\n[ \t]*\n+/);
    const cues = [];
    for (const block of blocks) {
      const lines = block.split("\n").filter((line, idx, arr) => !(idx === 0 && line.trim() === "" && arr.length > 1));
      if (!lines.length) continue;
      const head = lines[0].trim();
      if (/^(NOTE|STYLE|REGION)(\s|$)/.test(head)) continue;
      const timingIdx = lines.findIndex((line) => line.includes("-->"));
      if (timingIdx < 0) continue;
      const [left, rightWithSettings] = lines[timingIdx].split("-->");
      // WebVTT 는 종료 시각 뒤에 cue 설정(align:start 등)이 붙을 수 있다.
      const right = String(rightWithSettings || "").trim().split(/\s+/)[0];
      const start = parseClockTimestamp(left);
      const end = parseClockTimestamp(right);
      if (!Number.isFinite(start) || !Number.isFinite(end)) continue;
      const body = stripCueMarkup(lines.slice(timingIdx + 1).join("\n"));
      if (!body) continue;
      cues.push({ start, end: Math.max(start, end), text: body });
    }
    return cues;
  }

  function readXmlAttribute(attrs, name) {
    const re = new RegExp(`(?:^|\\s)${name.replace(/[:]/g, "\\:")}\\s*=\\s*("([^"]*)"|'([^']*)')`, "i");
    const match = re.exec(attrs || "");
    if (!match) return null;
    return match[2] !== undefined ? match[2] : match[3];
  }

  // TTML 시각 표현: 12345t, 12.5s, 12500ms, 1.5m, 0.1h, 30f, HH:MM:SS.mmm, HH:MM:SS:ff
  function parseTtmlTime(raw, timing) {
    const value = String(raw == null ? "" : raw).trim();
    if (!value) return NaN;
    const offset = /^(\d+(?:\.\d+)?)(ms|h|m|s|f|t)$/.exec(value);
    if (offset) {
      const num = Number(offset[1]);
      switch (offset[2]) {
        case "h": return num * 3600;
        case "m": return num * 60;
        case "s": return num;
        case "ms": return num / 1000;
        case "f": return num / timing.frameRate;
        case "t": return num / timing.tickRate;
        default: return NaN;
      }
    }
    const frames = /^(\d+):(\d{1,2}):(\d{1,2}):(\d+(?:\.\d+)?)$/.exec(value);
    if (frames) {
      return Number(frames[1]) * 3600 + Number(frames[2]) * 60 + Number(frames[3])
        + Number(frames[4]) / timing.frameRate;
    }
    const clock = /^(\d+):(\d{1,2}):(\d{1,2}(?:\.\d+)?)$/.exec(value);
    if (clock) {
      return Number(clock[1]) * 3600 + Number(clock[2]) * 60 + Number(clock[3]);
    }
    return NaN;
  }

  function parseTtml(rawText) {
    const xml = String(rawText).replace(/^\uFEFF/, "");
    const ttMatch = /<tt\b([^>]*)>/i.exec(xml);
    const ttAttrs = ttMatch ? ttMatch[1] : "";
    const tickRateRaw = Number(readXmlAttribute(ttAttrs, "ttp:tickRate"));
    const frameRateRaw = Number(readXmlAttribute(ttAttrs, "ttp:frameRate"));
    const multiplierRaw = String(readXmlAttribute(ttAttrs, "ttp:frameRateMultiplier") || "").trim();
    let frameRate = Number.isFinite(frameRateRaw) && frameRateRaw > 0 ? frameRateRaw : 30;
    const multiplier = /^(\d+)\s+(\d+)$/.exec(multiplierRaw);
    if (multiplier && Number(multiplier[2]) > 0) {
      frameRate = frameRate * (Number(multiplier[1]) / Number(multiplier[2]));
    }
    const timing = {
      tickRate: Number.isFinite(tickRateRaw) && tickRateRaw > 0 ? tickRateRaw : 10000000,
      frameRate,
    };

    const cues = [];
    const pRe = /<p\b([^>]*?)(?:\/>|>([\s\S]*?)<\/p\s*>)/gi;
    let match;
    while ((match = pRe.exec(xml)) !== null) {
      const attrs = match[1] || "";
      const inner = match[2];
      if (inner === undefined) continue;
      const start = parseTtmlTime(readXmlAttribute(attrs, "begin"), timing);
      if (!Number.isFinite(start)) continue;
      let end = parseTtmlTime(readXmlAttribute(attrs, "end"), timing);
      if (!Number.isFinite(end)) {
        const dur = parseTtmlTime(readXmlAttribute(attrs, "dur"), timing);
        end = Number.isFinite(dur) ? start + dur : start;
      }
      const body = stripCueMarkup(inner.replace(/\s*\r?\n\s*/g, " "));
      if (!body) continue;
      cues.push({ start, end: Math.max(start, end), text: body });
    }
    return cues;
  }

  function detectFormat(rawText) {
    const head = String(rawText).replace(/^\uFEFF/, "").trimStart();
    if (/^WEBVTT(\s|$)/.test(head)) return "vtt";
    if (/^<\?xml/i.test(head) || /<tt[\s>]/i.test(head) || /<p\s/i.test(head)) return "ttml";
    return "srt";
  }

  function parseReferenceCcDocument(rawText, format = "") {
    if (rawText == null) return [];
    const text = String(rawText);
    if (!text.trim()) return [];
    const hint = String(format || "").trim().toLowerCase();
    let kind;
    if (hint === "srt") kind = "srt";
    else if (hint === "vtt" || hint === "webvtt") kind = "vtt";
    else if (["dfxp", "ttml", "ttml2", "imsc", "imsc1", "xml", "tt"].includes(hint)) kind = "ttml";
    else kind = detectFormat(text);

    const cues = kind === "ttml" ? parseTtml(text) : parseSrtOrVtt(text);
    return cues
      .filter((cue) => Number.isFinite(cue.start) && Number.isFinite(cue.end) && cue.text)
      .sort((a, b) => (a.start - b.start) || (a.end - b.end));
  }

  // ---------------------------------------------------------------- 매칭 공통

  // 녹음 큐(단일 + 연속 2개 결합)를 정규화한 후보 목록으로 만든다.
  function buildRecordedCandidates(recordedKoCues, includeCombos) {
    const singles = [];
    for (const cue of Array.isArray(recordedKoCues) ? recordedKoCues : []) {
      if (!cue) continue;
      const start = Number(cue.start);
      if (!Number.isFinite(start)) continue;
      const endRaw = Number(cue.end);
      const norm = normalizeKoreanForSync(cue.text);
      if (!norm) continue;
      singles.push({ start, end: Number.isFinite(endRaw) ? endRaw : start, norm, ids: [] });
    }
    singles.sort((a, b) => a.start - b.start);
    singles.forEach((cue, idx) => { cue.ids = [idx]; });
    if (!includeCombos) return singles;
    const combos = [];
    for (let i = 0; i + 1 < singles.length; i += 1) {
      const first = singles[i];
      const second = singles[i + 1];
      if (second.start - first.end > COMBO_MAX_GAP_SECONDS) continue;
      combos.push({ start: first.start, end: second.end, norm: first.norm + second.norm, ids: [i, i + 1] });
    }
    return singles.concat(combos);
  }

  function median(values) {
    const sorted = values.slice().sort((a, b) => a - b);
    const mid = Math.floor(sorted.length / 2);
    return sorted.length % 2 ? sorted[mid] : (sorted[mid - 1] + sorted[mid]) / 2;
  }

  // ---------------------------------------------------------------- 전체 CC 트랙 기준

  function computeLocalCcSyncOffset(options = {}) {
    const {
      recordedKoCues,
      referenceCcCues,
      currentVideoTime,
      subtitleBaseOffset = 0,
      windowRadiusSeconds = 90,
      maxOffsetDeltaSeconds = 180,
      minAnchorChars = 5,
      minSimilarity = 0.72,
    } = options;
    const baseOffset = Number.isFinite(Number(subtitleBaseOffset)) ? Number(subtitleBaseOffset) : 0;

    const recCandidates = buildRecordedCandidates(recordedKoCues, true);
    if (!recCandidates.length) return { ok: false, reason: "no_recorded_cues", anchorCount: 0 };

    const ccPrepared = [];
    for (const cue of Array.isArray(referenceCcCues) ? referenceCcCues : []) {
      if (!cue) continue;
      const start = Number(cue.start);
      if (!Number.isFinite(start)) continue;
      const norm = normalizeKoreanForSync(cue.text);
      // 효과음만 있는 큐와 너무 짧은 큐는 앵커로 쓰지 않는다.
      if (!norm || norm.length < minAnchorChars) continue;
      ccPrepared.push({ start, norm });
    }
    if (!ccPrepared.length) return { ok: false, reason: "no_reference_cues", anchorCount: 0 };

    // 현재 재생 위치 주변부터 보고, 큐가 모자라면 넓힌다.
    let windowCues = ccPrepared;
    const center = Number(currentVideoTime);
    if (Number.isFinite(center)) {
      const radii = [Number(windowRadiusSeconds)];
      if (!(radii[0] >= LOCAL_WIDE_WINDOW_SECONDS)) radii.push(LOCAL_WIDE_WINDOW_SECONDS);
      windowCues = null;
      for (const radius of radii) {
        if (!Number.isFinite(radius)) continue;
        const picked = ccPrepared.filter((cue) => Math.abs(cue.start - center) <= radius);
        if (picked.length >= LOCAL_MIN_WINDOW_CUES) {
          windowCues = picked;
          break;
        }
      }
      if (!windowCues) windowCues = ccPrepared;
    }

    const anchors = [];
    for (const cc of windowCues) {
      let best = null;
      for (const rec of recCandidates) {
        const delta = rec.start - cc.start;
        if (Math.abs(delta) > maxOffsetDeltaSeconds) continue;
        const sim = similarityOfNormalized(cc.norm, rec.norm);
        if (sim < minSimilarity) continue;
        if (!best || sim > best.similarity
          || (sim === best.similarity && Math.abs(delta) < Math.abs(best.delta))) {
          best = { delta, similarity: sim, ccStart: cc.start, recStart: rec.start };
        }
      }
      if (best) anchors.push(best);
    }

    if (anchors.length < 3) {
      return { ok: false, reason: "insufficient_anchors", anchorCount: anchors.length };
    }

    let winner = null;
    for (const anchor of anchors) {
      const members = anchors.filter(
        (other) => Math.abs(other.delta - anchor.delta) <= LOCAL_CLUSTER_TOLERANCE_SECONDS,
      );
      const avgSim = members.reduce((sum, m) => sum + m.similarity, 0) / members.length;
      const candidate = { members, avgSim, center: anchor.delta };
      if (!winner
        || members.length > winner.members.length
        || (members.length === winner.members.length && avgSim > winner.avgSim + 1e-9)
        || (members.length === winner.members.length && Math.abs(avgSim - winner.avgSim) <= 1e-9
          && Math.abs(anchor.delta) < Math.abs(winner.center))) {
        winner = candidate;
      }
    }

    const clusterSize = winner.members.length;
    const enoughShare = clusterSize / anchors.length >= 0.4 || clusterSize >= 5;
    if (clusterSize < 3 || !enoughShare) {
      return { ok: false, reason: "no_consensus", anchorCount: anchors.length, clusterSize };
    }

    const medianDelta = median(winner.members.map((m) => m.delta));
    return {
      ok: true,
      suggestedOffset: roundOffset1(medianDelta - baseOffset),
      rawDeltaSeconds: roundMillis(medianDelta),
      anchorCount: anchors.length,
      clusterSize,
      confidence: clusterSize >= 5 ? "high" : "medium",
      method: "manifest_cc",
    };
  }

  // ---------------------------------------------------------------- 화면 CC 관찰 기준

  function scoreObservation(obs, recCandidates, maxSearchSeconds, minSimilarity, restrictWindow) {
    const scored = [];
    for (const rec of recCandidates) {
      const delta = rec.start - obs.effectiveTime;
      if (restrictWindow && Math.abs(delta) > maxSearchSeconds) continue;
      const sim = similarityOfNormalized(obs.norm, rec.norm);
      if (sim <= 0) continue;
      scored.push({ delta, similarity: sim, recStart: rec.start, ids: rec.ids });
    }
    let best = null;
    for (const item of scored) {
      if (!best || item.similarity > best.similarity
        || (item.similarity === best.similarity && Math.abs(item.delta) < Math.abs(best.delta))) {
        best = item;
      }
    }
    if (!best || best.similarity < minSimilarity) return null;
    let secondBest = 0;
    for (const item of scored) {
      // 같은 대사의 단일/결합 후보처럼 best 근처(±2초)에 있거나 같은 녹음 큐를 공유하면 경쟁자로 보지 않는다.
      if (Math.abs(item.recStart - best.recStart) <= LIVE_SECOND_BEST_EXCLUSION_SECONDS) continue;
      if (item.ids.some((id) => best.ids.includes(id))) continue;
      if (item.similarity > secondBest) secondBest = item.similarity;
    }
    const candidates = scored.filter(
      (item) => item.similarity >= minSimilarity && item.similarity >= best.similarity - LIVE_NEAR_BEST_MARGIN,
    );
    return { best, secondBest, candidates };
  }

  function computeLiveDomCcSyncOffset(options = {}) {
    const {
      observations,
      recordedKoCues,
      subtitleBaseOffset = 0,
      maxSearchSeconds = 240,
      minChars = 5,
      minSimilarity = 0.72,
      allowSingleStrongMatch = true,
    } = options;
    const baseOffset = Number.isFinite(Number(subtitleBaseOffset)) ? Number(subtitleBaseOffset) : 0;

    const recCandidates = buildRecordedCandidates(recordedKoCues, true);
    if (!recCandidates.length) return { ok: false, reason: "no_recorded_cues", matchCount: 0 };
    if (!Array.isArray(observations) || !observations.length) {
      return { ok: false, reason: "no_observations", matchCount: 0 };
    }

    // 같은 자막을 여러 번 폴링한 결과는 처음 나타난 시각 하나만 남긴다.
    const usable = [];
    let lastNorm = null;
    for (const raw of observations) {
      if (!raw) continue;
      const effectiveTime = Number(raw.effectiveTime);
      const norm = normalizeKoreanForSync(raw.text);
      if (norm && norm === lastNorm) continue;
      lastNorm = norm || lastNorm;
      if (!Number.isFinite(effectiveTime)) continue;
      if (!norm || norm.length < minChars) continue;
      usable.push({ norm, effectiveTime });
    }
    if (!usable.length) return { ok: false, reason: "no_usable_observations", matchCount: 0 };

    const matched = [];
    for (let idx = 0; idx < usable.length; idx += 1) {
      const obs = usable[idx];
      let result = scoreObservation(obs, recCandidates, maxSearchSeconds, minSimilarity, true);
      if (!result) {
        // 광고 등으로 오프셋이 아주 큰 경우에 대비해 전체 녹음에서 한 번 더 찾는다.
        result = scoreObservation(obs, recCandidates, maxSearchSeconds, minSimilarity, false);
      }
      if (result) matched.push({ obsIndex: idx, norm: obs.norm, ...result });
    }
    if (!matched.length) return { ok: false, reason: "no_matches", matchCount: 0 };

    // 후보 델타마다 ±1.5초 안에 들어오는 서로 다른 관찰 수를 센다.
    const allCandidates = [];
    for (const entry of matched) {
      for (const cand of entry.candidates) {
        // 같은 문구를 다시 본 관찰은 한 번으로 센다(깜박임으로 생긴 중복 방지).
        allCandidates.push({ obsKey: entry.norm, delta: cand.delta, similarity: cand.similarity });
      }
    }
    let winner = null;
    for (const pivot of allCandidates) {
      const perObs = new Map();
      for (const cand of allCandidates) {
        if (Math.abs(cand.delta - pivot.delta) > LIVE_CLUSTER_TOLERANCE_SECONDS) continue;
        const prev = perObs.get(cand.obsKey);
        if (!prev || cand.similarity > prev.similarity
          || (cand.similarity === prev.similarity
            && Math.abs(cand.delta - pivot.delta) < Math.abs(prev.delta - pivot.delta))) {
          perObs.set(cand.obsKey, cand);
        }
      }
      const members = Array.from(perObs.values());
      const avgSim = members.reduce((sum, m) => sum + m.similarity, 0) / members.length;
      if (!winner
        || members.length > winner.members.length
        || (members.length === winner.members.length && avgSim > winner.avgSim + 1e-9)
        || (members.length === winner.members.length && Math.abs(avgSim - winner.avgSim) <= 1e-9
          && Math.abs(pivot.delta) < Math.abs(winner.center))) {
        winner = { members, avgSim, center: pivot.delta };
      }
    }

    if (winner && winner.members.length >= 2) {
      const medianDelta = median(winner.members.map((m) => m.delta));
      return {
        ok: true,
        suggestedOffset: roundOffset1(medianDelta - baseOffset),
        rawDeltaSeconds: roundMillis(medianDelta),
        matchCount: winner.members.length,
        confidence: "high",
        method: "live_dom_cc",
      };
    }

    // 관찰이 하나뿐이면, 길고 유일하게 강한 일치일 때만 수동 요청에 한해 받아들인다.
    const strongByNorm = new Map();
    for (const entry of matched) {
      if (entry.norm.length >= 8
        && entry.best.similarity >= 0.85
        && (entry.best.similarity - entry.secondBest) >= 0.12
        && !strongByNorm.has(entry.norm)) {
        strongByNorm.set(entry.norm, entry);
      }
    }
    const strong = Array.from(strongByNorm.values());
    if (!allowSingleStrongMatch) {
      return { ok: false, reason: "insufficient_matches", matchCount: matched.length };
    }
    if (strong.length === 1) {
      const delta = strong[0].best.delta;
      return {
        ok: true,
        suggestedOffset: roundOffset1(delta - baseOffset),
        rawDeltaSeconds: roundMillis(delta),
        matchCount: 1,
        confidence: "single_high",
        method: "live_dom_cc",
      };
    }
    return {
      ok: false,
      reason: strong.length > 1 ? "conflicting_matches" : "ambiguous_match",
      matchCount: matched.length,
    };
  }

  return {
    computeLiveDomCcSyncOffset,
    computeLocalCcSyncOffset,
    decodeHtmlEntities,
    isPureSoundEffectCue,
    normalizeKoreanForSync,
    parseReferenceCcDocument,
    parseTtmlTime,
    roundOffset1,
    textSimilarity,
  };
});
