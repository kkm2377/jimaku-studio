// Parse the entire file before replacing any subtitles already on screen.
const time = String.raw`(\d{1,4}):([0-5]\d):([0-5]\d)[,.](\d{3})`;
const timing = new RegExp(`^${time}\\s*-->\\s*${time}(?:\\s+.*)?$`);

function milliseconds(match, offset) {
  const [h, m, s, ms] = match.slice(offset, offset + 4).map(Number);
  return ((h * 60 + m) * 60 + s) * 1000 + ms;
}

export function parseSrt(source) {
  const data = source.replace(/^\uFEFF/, "").replace(/\r\n?/g, "\n").trim();
  if (!data) throw new Error("자막 파일이 비어 있습니다.");
  const cues = data.split(/\n(?:[ \t]*\n)+/).map((block, i) => {
    const lines = block.trim().split("\n");
    if (/^\d+$/.test(lines[0].trim())) lines.shift();
    const match = timing.exec(lines.shift()?.trim());
    const text = lines.join("\n").replace(/<\/?(?:b|i|u|font)(?:\s[^>]*)?>/gi, "").trim();
    const start = match && milliseconds(match, 1);
    const end = match && milliseconds(match, 5);
    if (!match || end <= start || !text || lines.some(line => timing.test(line.trim()))) {
      throw new Error(`${i + 1}번째 자막의 시간과 본문을 확인하세요.`);
    }
    return { start, end, text };
  });
  return cues.sort((a, b) => a.start - b.start);
}

export async function readSrt(file) {
  if (!/\.srt$/i.test(file.name)) throw new Error(".srt 파일을 선택하세요.");
  if (file.size > 5 * 1024 * 1024) throw new Error("5 MB 이하의 SRT를 선택하세요.");
  const data = await file.arrayBuffer();
  let source;
  try {
    source = new TextDecoder("utf-8", { fatal: true }).decode(data);
  } catch {
    throw new Error("UTF-8로 저장한 SRT를 선택하세요.");
  }
  return parseSrt(source);
}
