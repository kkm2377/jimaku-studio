"""Jimaku 전용 SRT 메타데이터 헤더 처리."""

from __future__ import annotations

SRT_META_PREFIX = ";; JIMAKU_META: "


def strip_srt_metadata(content: str) -> str:
    """SRT 파서에 전달하기 전에 Jimaku 메타데이터 라인을 제거한다."""
    lines = [line for line in content.splitlines() if not line.startswith(SRT_META_PREFIX)]
    return "\n".join(lines).lstrip("\n")


def extract_srt_metadata_lines(content: str) -> list[str]:
    """본문에 포함된 Jimaku 메타데이터 원문 라인을 반환한다."""
    return [line for line in content.splitlines() if line.startswith(SRT_META_PREFIX)]


def preserve_srt_metadata(original: str, body: str) -> str:
    """기존 헤더가 있으면 새 SRT 본문 앞에 그대로 보존합니다."""
    lines = extract_srt_metadata_lines(original)
    return "\n".join(lines) + "\n\n" + body if lines else body
