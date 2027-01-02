// Only save a user-selected document, never a media URL or arbitrary query tokens.
export function pageKey(raw) {
  try {
    const u = new URL(raw);
    if (u.href.length > 2048 || !["http:", "https:"].includes(u.protocol) ||
        u.username || u.password || u.hash) return "";
    for (const [k, v] of u.searchParams) {
      if (!["v", "id", "ep", "episode"].includes(k) || u.searchParams.getAll(k).length !== 1 ||
          !/^[\w-]{1,80}$/.test(v)) return "";
    }
    return u.href;
  } catch { return ""; }
}

export const blank = () => ({version: 1, enabled: false, epoch: "", rows: []});
const sane = n => Number.isFinite(n) && n >= 0;
export function cachedCues(cues) {
  if (!Array.isArray(cues) || !cues.length || cues.length > 6000) return null;
  let chars = 0;
  for (const c of cues) {
    if (!c || !sane(c.start) || !sane(c.end) || c.start >= c.end || typeof c.text !== "string") return null;
    chars += c.text.length;
    if (chars > 145000) return null;
  }
  // Bounded byte size keeps all five entries below even Chrome's old 5 MiB quota.
  return new TextEncoder().encode(JSON.stringify(cues)).length <= 550000 ? cues : null;
}
export function record(store, sample, now = Date.now()) {
  const url = pageKey(sample.url);
  if (!store.enabled || store.epoch !== sample.epoch || !url ||
      typeof sample.name !== "string" || !sample.name.trim() ||
      !sane(sample.duration) || sample.duration <= 0 ||
      !sane(sample.position) || sample.position > sample.duration + 2) return store;
  const name = sample.name.slice(0, 255);
  const rows = store.rows.filter(r => r.url !== url || r.name !== name);
  const previous = store.rows.find(r => r.url === url && r.name === name);
  const position = Math.min(sample.position, sample.duration);
  const row = {url, name, position, duration:sample.duration, updatedAt:now,
    completed: sample.ended === true || (position / sample.duration >= .97 && sample.duration - position <= 30),
    offsetMs: Number.isSafeInteger(sample.offsetMs) ? sample.offsetMs : 0,
    cues: Object.hasOwn(sample, "cues") ? cachedCues(sample.cues) : previous?.cues ?? null};
  return {...store, rows:[row,...rows].slice(0,5)};
}
export function stamp(sec) {
  const s = Math.max(0,Math.floor(sec || 0));
  return (s >= 3600 ? Math.floor(s / 3600) + ":" : "") +
    String(Math.floor(s / 60) % 60).padStart(s >= 3600 ? 2 : 1,"0") + ":" + String(s % 60).padStart(2,"0");
}
