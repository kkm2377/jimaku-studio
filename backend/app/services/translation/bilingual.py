"""한·일 동시 자막(SRT/ASS) 생성 도구."""

from __future__ import annotations

import html
import re
import unicodedata
from pathlib import Path

import srt

from ...utils.files import atomic_write_text
from ...utils.srt_metadata import strip_srt_metadata


def read_srt(path: Path) -> list[srt.Subtitle]:
    """BOM·메타데이터가 포함된 SRT도 정규화해 읽습니다."""
    content = path.read_text(encoding="utf-8-sig")
    return list(srt.parse(strip_srt_metadata(content), ignore_errors=False))


def normalize_srt(source_path: Path, output_path: Path) -> Path:
    subtitles = read_srt(source_path)
    normalized = [
        srt.Subtitle(
            index=index,
            start=sub.start,
            end=sub.end,
            content=sub.content.strip(),
        )
        for index, sub in enumerate(subtitles, 1)
    ]
    atomic_write_text(output_path, srt.compose(normalized))
    return output_path


_HTML_TAG_RE = re.compile(r"<[^>]+>")
_KATAKANA_CHAR_RE = re.compile(r"[ァ-ヴー]")
_HIRAGANA_CHAR_RE = re.compile(r"[ぁ-ん]")
_KANJI_CHAR_RE = re.compile(r"[一-龥]")
_ENDING_AUX_RE = re.compile(r"^(すか|ですか|ますか|でした|ました|である|だ|です|ます)")
_UNSAFE_FILENAME_RE = re.compile(r"[\x00-\x1f<>:\"/\\|?*]+")
_SRT_INDEX_RE = re.compile(r"^\s*\d+\s*$")
_SRT_TIMING_RE = re.compile(
    r"^\s*\d{1,3}:\d{2}:\d{2}[,.]\d{3}\s*-->\s*"
    r"\d{1,3}:\d{2}:\d{2}[,.]\d{3}"
)

_PREFERRED_PUNCTS = "、，,。．.!！?？…　 "
_LINE_START_PROHIBITED = frozenset(
    "、。，．・：；？！ー―‐)]｝〕〉》」』】〙〗〟’”｠»"
    "ぁぃぅぇぉっゃゅょゎァィゥェォッャュョヮヵヶ々〻"
)
_LINE_END_PROHIBITED = frozenset("([｛〔〈《「『【〘〖〝‘“｟«")
_JA_PARTICLES: tuple[str, ...] = (
    "から、", "けど、", "ので、", "のに、", "なら、", "して、", "たら、", "れば、",
    "から ", "けど ", "ので ", "のに ", "なら ", "して ", "たら ", "れば ",
    "から", "けど", "ので", "のに", "なら", "して", "たら", "れば",
    "は、", "が、", "を、", "に、", "で、", "と、", "も、",
    "は ", "が ", "を ", "に ", "で ", "と ", "も ",
    "において", "における", "にとって", "について", "として",
    "は", "が", "を", "に", "で", "と", "も", "へ", "て",
)


def _single_line(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def decode_srt_bytes(raw_bytes: bytes) -> str:
    """Decode common Korean subtitle encodings without accepting NUL-corrupted text."""
    if not raw_bytes:
        raise ValueError("업로드된 파일이 비어 있습니다.")

    if raw_bytes.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw_bytes.decode("utf-16")

    # BOM 없는 UTF-16은 ASCII 타임코드의 NUL 배치로 먼저 판별합니다.
    sample = raw_bytes[:200]
    if sample:
        even_nuls = sample[0::2].count(0)
        odd_nuls = sample[1::2].count(0)
        if max(even_nuls, odd_nuls) >= max(2, len(sample) // 8):
            encoding = "utf-16-be" if even_nuls > odd_nuls else "utf-16-le"
            return raw_bytes.decode(encoding)

    for encoding in ("utf-8-sig", "cp949", "euc-kr"):
        try:
            decoded = raw_bytes.decode(encoding)
        except UnicodeDecodeError:
            continue
        if "\x00" not in decoded:
            return decoded
    raise ValueError("지원되는 문자 인코딩(UTF-8, UTF-16, CP949, EUC-KR)이 아닙니다.")


def strip_srt_preamble(content: str) -> str:
    """Remove comments or metadata before the first valid numbered SRT cue."""
    lines = (content or "").lstrip("\ufeff").splitlines()
    for index in range(len(lines) - 1):
        if _SRT_INDEX_RE.fullmatch(lines[index]) and _SRT_TIMING_RE.match(lines[index + 1]):
            return "\n".join(lines[index:]).lstrip("\n")
    return "\n".join(lines).lstrip("\n")


def parse_external_srt(raw_bytes: bytes) -> list[srt.Subtitle]:
    """Decode, sanitize, and reindex an uploaded SRT while preserving its timeline."""
    decoded = strip_srt_preamble(decode_srt_bytes(raw_bytes))
    try:
        source_subtitles = list(srt.parse(decoded, ignore_errors=False))
    except Exception as exc:
        raise ValueError(f"SRT 자막 형식을 파싱할 수 없습니다: {exc}") from exc

    cleaned: list[srt.Subtitle] = []
    for source in source_subtitles:
        content = _single_line(_HTML_TAG_RE.sub("", html.unescape(source.content)))
        if not content:
            continue
        cleaned.append(srt.Subtitle(
            index=len(cleaned) + 1,
            start=source.start,
            end=source.end,
            content=content,
        ))
    if not cleaned:
        raise ValueError("자막 데이터가 비어 있습니다.")
    return cleaned


def compose_clean_srt(subtitles: list[srt.Subtitle]) -> str:
    """Compose a player-compatible SRT that starts directly with cue index 1."""
    normalized = [
        srt.Subtitle(
            index=index,
            start=subtitle.start,
            end=subtitle.end,
            content=(subtitle.content or "").strip(),
        )
        for index, subtitle in enumerate(subtitles, 1)
        if (subtitle.content or "").strip()
    ]
    if not normalized:
        raise ValueError("출력할 자막 데이터가 비어 있습니다.")
    content = srt.compose(normalized, reindex=False).lstrip("\ufeff\r\n ")
    if not content.startswith("1\n"):
        raise ValueError("SRT 출력이 첫 번째 cue로 시작하지 않습니다.")
    return content


def safe_subtitle_stem(filename: str | None) -> str:
    """Return a portable output stem derived only from the uploaded basename."""
    basename = (filename or "subtitle").replace("\\", "/").rsplit("/", 1)[-1]
    stem = Path(basename).stem
    stem = re.sub(r"\.(ko|ja|en|zh|dual|orig)$", "", stem, flags=re.IGNORECASE)
    stem = _UNSAFE_FILENAME_RE.sub("_", unicodedata.normalize("NFC", stem)).strip(" ._")
    return (stem or "subtitle")[:120]


def _display_units(char: str) -> int:
    return 2 if unicodedata.east_asian_width(char) in {"W", "F", "A"} else 1


def _prefix_units(text: str) -> list[int]:
    totals = [0]
    for char in text:
        totals.append(totals[-1] + _display_units(char))
    return totals


def _is_safe_break(text: str, position: int) -> bool:
    if position <= 0 or position >= len(text):
        return False
    before = text[position - 1]
    after = text[position]
    if before in _LINE_END_PROHIBITED or after in _LINE_START_PROHIBITED:
        return False
    if _KATAKANA_CHAR_RE.fullmatch(before) and _KATAKANA_CHAR_RE.fullmatch(after):
        return False
    if before.isascii() and after.isascii() and before.isalnum() and after.isalnum():
        return False
    # 한자 어간과 히라가나 활용 어미 사이(大|きな, 考え|る 등)는 피합니다.
    if _KANJI_CHAR_RE.fullmatch(before) and _HIRAGANA_CHAR_RE.fullmatch(after):
        return False
    return True


def _best_split(
    text: str,
    positions: set[int],
    prefix_units: list[int],
    target_units: int,
    max_units: int,
) -> int:
    valid = [
        position for position in positions
        if _is_safe_break(text, position)
        and prefix_units[position] >= 6
        and prefix_units[-1] - prefix_units[position] >= 6
    ]
    if not valid:
        return 0

    fitting = [
        position for position in valid
        if prefix_units[position] <= max_units
        and prefix_units[-1] - prefix_units[position] <= max_units
    ]
    candidates = fitting or valid
    return min(candidates, key=lambda position: abs(prefix_units[position] - target_units))


def wrap_japanese(text: str, max_fullwidth_chars: int = 26) -> str:
    """일본어를 TV 화면 가독성에 맞춰 최대 2줄로 지능적으로 분할합니다."""
    flattened = _single_line(_HTML_TAG_RE.sub("", html.unescape(text or "")))
    max_units = max(1, int(max_fullwidth_chars)) * 2
    prefix_units = _prefix_units(flattened)
    total_units = prefix_units[-1]
    if total_units <= max_units:
        return flattened

    target_units = total_units // 2
    punctuation_positions = {
        position for position, char in enumerate(flattened, 1)
        if char in _PREFERRED_PUNCTS
    }
    split_at = _best_split(
        flattened, punctuation_positions, prefix_units, target_units, max_units
    )

    if not split_at:
        particle_positions = {
            match.end()
            for particle in _JA_PARTICLES
            for match in re.finditer(re.escape(particle), flattened)
            if not _ENDING_AUX_RE.match(flattened[match.end():])
        }
        split_at = _best_split(
            flattened, particle_positions, prefix_units, target_units, max_units
        )

    if not split_at:
        split_at = _best_split(
            flattened,
            set(range(1, len(flattened))),
            prefix_units,
            target_units,
            max_units,
        )

    if not split_at:
        split_at = min(
            range(1, len(flattened)),
            key=lambda position: abs(prefix_units[position] - target_units),
        )
    return flattened[:split_at].rstrip() + "\n" + flattened[split_at:].lstrip()


def _subtitle_maps(
    ko_path: Path,
    ja_path: Path,
) -> tuple[list[srt.Subtitle], dict[int, srt.Subtitle]]:
    ko_subtitles = read_srt(ko_path)
    ja_subtitles = read_srt(ja_path)
    ja_by_index = {sub.index: sub for sub in ja_subtitles}
    if len(ko_subtitles) != len(ja_subtitles):
        raise ValueError(
            f"한국어·일본어 자막 수 불일치: {len(ko_subtitles)} != {len(ja_subtitles)}"
        )
    for ko_sub in ko_subtitles:
        ja_sub = ja_by_index.get(ko_sub.index)
        if ja_sub is None or ko_sub.start != ja_sub.start or ko_sub.end != ja_sub.end:
            raise ValueError(f"한국어·일본어 타임라인 불일치: index={ko_sub.index}")
    return ko_subtitles, ja_by_index


def create_bilingual_srt(ko_path: Path, ja_path: Path, output_path: Path) -> Path:
    """일본어를 위, 한국어를 아래에 둔 호환용 SRT를 생성합니다."""
    ko_subtitles, ja_by_index = _subtitle_maps(ko_path, ja_path)
    merged: list[srt.Subtitle] = []
    for output_index, ko_sub in enumerate(ko_subtitles, 1):
        ja_sub = ja_by_index[ko_sub.index]
        merged.append(srt.Subtitle(
            index=output_index,
            start=ko_sub.start,
            end=ko_sub.end,
            content=f"{wrap_japanese(ja_sub.content)}\n{_single_line(ko_sub.content)}",
        ))
    atomic_write_text(output_path, srt.compose(merged, reindex=False))
    return output_path


def _ass_time(value) -> str:
    total_centiseconds = max(0, round(value.total_seconds() * 100))
    hours, remainder = divmod(total_centiseconds, 360000)
    minutes, remainder = divmod(remainder, 6000)
    seconds, centiseconds = divmod(remainder, 100)
    return f"{hours}:{minutes:02d}:{seconds:02d}.{centiseconds:02d}"


def _ass_text(text: str, *, japanese: bool) -> str:
    plain = html.unescape(re.sub(r"<[^>]+>", "", text or ""))
    plain = wrap_japanese(plain) if japanese else _single_line(plain)
    plain = plain.replace("\\", "\\\\").replace("{", "［").replace("}", "］")
    return plain.replace("\n", r"\N")


def create_bilingual_ass(ko_path: Path, ja_path: Path, output_path: Path) -> Path:
    """1080p용 언어별 스타일과 동적 간격을 적용한 ASS를 생성합니다."""
    ko_subtitles, ja_by_index = _subtitle_maps(ko_path, ja_path)
    lines = [
        "[Script Info]",
        "Title: Korean-Japanese Bilingual Subtitles",
        "ScriptType: v4.00+",
        "PlayResX: 1920",
        "PlayResY: 1080",
        "ScaledBorderAndShadow: yes",
        "WrapStyle: 0",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        "Style: Japanese,Hiragino Sans,48,&H00FFFFFF,&H00FFFFFF,&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,3,1,2,110,110,54,1",
        "Style: Korean,Apple SD Gothic Neo,36,&H10FFE8BF,&H10FFE8BF,&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,2.4,0.8,2,130,130,122,1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]

    for ko_sub in ko_subtitles:
        ja_sub = ja_by_index[ko_sub.index]
        ja_text = _ass_text(ja_sub.content, japanese=True)
        ko_text = _ass_text(ko_sub.content, japanese=False)
        ko_margin = 176 if r"\N" in ja_text else 118
        start = _ass_time(ko_sub.start)
        end = _ass_time(ko_sub.end)
        lines.append(f"Dialogue: 0,{start},{end},Korean,,0,0,{ko_margin},,{ko_text}")
        lines.append(f"Dialogue: 1,{start},{end},Japanese,,0,0,54,,{ja_text}")

    atomic_write_text(output_path, "\n".join(lines) + "\n")
    return output_path
