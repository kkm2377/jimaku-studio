"""Jimaku 전용 SRT 메타데이터 헤더 처리."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .files import atomic_write_text

SRT_META_PREFIX = ";; JIMAKU_META: "


def srt_metadata_sidecar_path(srt_path: Path) -> Path:
    return srt_path.with_suffix(srt_path.suffix + ".meta.json")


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


def parse_srt_metadata_file(srt_path: Path) -> dict[str, Any] | None:
    """Read a clean SRT sidecar first, then support legacy first-line metadata."""
    sidecar_path = srt_metadata_sidecar_path(srt_path)
    try:
        payload = json.loads(sidecar_path.read_text(encoding="utf-8"))
        if isinstance(payload, dict):
            return payload
    except (OSError, UnicodeError, json.JSONDecodeError):
        pass

    try:
        with srt_path.open("r", encoding="utf-8") as file:
            first_line = file.readline().strip()
        if not first_line.startswith(SRT_META_PREFIX):
            return None
        payload = json.loads(first_line[len(SRT_META_PREFIX) :])
        return payload if isinstance(payload, dict) else None
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None


def migrate_legacy_srt_metadata(root: Path) -> int:
    """Move legacy first-line metadata into sidecars and leave standard SRT bodies."""
    if not root.exists():
        return 0
    migrated = 0
    for srt_path in root.rglob("*.srt"):
        try:
            content = srt_path.read_text(encoding="utf-8")
            metadata_lines = extract_srt_metadata_lines(content)
            if not metadata_lines:
                continue
            first = metadata_lines[0]
            try:
                payload = json.loads(first[len(SRT_META_PREFIX):])
            except json.JSONDecodeError:
                payload = None
            sidecar_path = srt_metadata_sidecar_path(srt_path)
            if isinstance(payload, dict) and not sidecar_path.exists():
                atomic_write_text(
                    sidecar_path,
                    json.dumps(payload, ensure_ascii=False, indent=2),
                )
            atomic_write_text(srt_path, strip_srt_metadata(content))
            migrated += 1
        except (OSError, UnicodeError):
            continue
    return migrated
