"""로컬 영상 파일 경로 탐색·검증 및 영상 옆 자막 자동 배치 유틸리티."""

from __future__ import annotations

import logging
import os
import shutil
import unicodedata
from collections import deque
from pathlib import Path
from typing import Any, Mapping, Sequence

from ..utils.srt_metadata import SRT_META_PREFIX

logger = logging.getLogger(__name__)

ALLOWED_VIDEO_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".mp4",
        ".mkv",
        ".mov",
        ".avi",
        ".webm",
        ".m4v",
        ".ts",
        ".m2ts",
        ".flv",
        ".wmv",
        ".mpg",
        ".mpeg",
        ".mp3",
        ".wav",
        ".flac",
        ".m4a",
        ".aac",
        ".ogg",
        ".opus",
    }
)

_SKIP_DIR_NAMES: frozenset[str] = frozenset(
    {
        "Library",
        "Applications",
        "System",
        "node_modules",
        "venv",
        ".venv",
        "__pycache__",
        "site-packages",
        ".Trash",
        ".git",
    }
)

_SKIP_DIR_SUFFIXES: tuple[str, ...] = (
    ".app",
    ".photoslibrary",
    ".framework",
    ".bundle",
    ".xcodeproj",
    ".xcworkspace",
)

_PRIORITY_HOME_SUBDIRS: tuple[str, ...] = (
    "Downloads",
    "Desktop",
    "Movies",
    "Documents",
)


def default_allowed_roots() -> list[Path]:
    """로컬 영상 처리에 허용되는 기본 루트 디렉터리 목록을 반환한다."""
    roots: list[Path] = []
    seen: set[Path] = set()
    for raw in (Path.home(), Path("/Volumes")):
        try:
            resolved = raw.resolve(strict=False)
        except OSError:
            resolved = raw
        if resolved not in seen:
            seen.add(resolved)
            roots.append(resolved)
    return roots


def default_search_roots() -> list[Path]:
    """브라우저 파일 자동 탐색 시 우선 순위로 검색할 로컬 디렉터리 목록을 반환한다."""
    home = Path.home()
    candidates: list[Path] = [home / name for name in _PRIORITY_HOME_SUBDIRS]
    candidates.append(home)

    volumes_dir = Path("/Volumes")
    if volumes_dir.exists() and volumes_dir.is_dir():
        try:
            root_resolved = Path("/").resolve(strict=False)
            for entry in sorted(volumes_dir.iterdir(), key=lambda p: p.name.casefold()):
                if entry.name.startswith("."):
                    continue
                if entry.is_symlink():
                    try:
                        if entry.resolve(strict=False) == root_resolved:
                            continue
                    except OSError:
                        continue
                if entry.is_dir():
                    candidates.append(entry)
        except OSError:
            pass

    roots: list[Path] = []
    seen: set[Path] = set()
    for candidate in candidates:
        try:
            if not candidate.exists() or not candidate.is_dir():
                continue
            resolved = candidate.resolve(strict=False)
        except OSError:
            continue
        if resolved not in seen:
            seen.add(resolved)
            roots.append(resolved)
    return roots


def _normalize_roots(allowed_roots: Sequence[Path] | None) -> list[Path]:
    source = allowed_roots if allowed_roots is not None else default_allowed_roots()
    normalized: list[Path] = []
    seen: set[Path] = set()
    for root in source:
        try:
            resolved = Path(root).expanduser().resolve(strict=False)
        except OSError:
            continue
        if resolved not in seen:
            seen.add(resolved)
            normalized.append(resolved)
    return normalized


def validate_local_video_path(
    raw_path: str,
    allowed_roots: Sequence[Path] | None = None,
) -> Path:
    """사용자 로컬 영상 경로의 보안 경계, 존재 여부, 확장자를 검증한다."""
    text = str(raw_path or "").strip()
    if not text:
        raise ValueError("로컬 영상 경로가 비어 있습니다.")

    if len(text) >= 2 and text[0] == text[-1] and text[0] in ('"', "'"):
        text = text[1:-1].strip()
    if not text:
        raise ValueError("로컬 영상 경로가 비어 있습니다.")

    roots = _normalize_roots(allowed_roots)
    candidate = Path(text).expanduser()
    resolved = candidate.resolve(strict=False)

    if not any(resolved.is_relative_to(root) for root in roots):
        allowed_desc = ", ".join(str(r) for r in roots)
        raise PermissionError(
            f"허용된 로컬 디렉터리({allowed_desc}) 밖의 경로에는 접근할 수 없습니다: {resolved}"
        )

    if not resolved.exists():
        raise FileNotFoundError(f"로컬 영상 파일을 찾을 수 없습니다: {resolved}")

    if not resolved.is_file():
        raise ValueError(f"디렉터리가 아닌 영상 파일 경로가 필요합니다: {resolved}")

    if resolved.suffix.lower() not in ALLOWED_VIDEO_EXTENSIONS:
        raise ValueError(
            f"지원되지 않는 미디어 확장자입니다({resolved.suffix or '없음'}): {resolved.name}"
        )

    return resolved


def _should_skip_dir(name: str) -> bool:
    if not name or name.startswith("."):
        return True
    if name in _SKIP_DIR_NAMES:
        return True
    lowered = name.lower()
    return any(lowered.endswith(suffix) for suffix in _SKIP_DIR_SUFFIXES)


def locate_local_video(
    filename: str,
    size: int | None = None,
    search_roots: Sequence[Path] | None = None,
    *,
    max_depth: int = 5,
    max_entries: int = 15000,
) -> dict[str, Any]:
    """파일명(NFC/NFD 무관)과 선택적 바이트 크기로 로컬 영상 파일을 찾는다."""
    raw_name = Path(str(filename or "").strip()).name
    target_norm = unicodedata.normalize("NFC", raw_name).casefold()
    if not target_norm:
        return {
            "found": False,
            "path": None,
            "candidates": [],
            "reason": "empty_filename",
            "truncated": False,
            "scanned": 0,
        }

    roots = _normalize_roots(search_roots if search_roots is not None else default_search_roots())
    if not roots:
        return {
            "found": False,
            "path": None,
            "candidates": [],
            "reason": "no_search_roots",
            "truncated": False,
            "scanned": 0,
        }

    queue: deque[tuple[Path, int]] = deque()
    enqueued_dirs: set[Path] = set()
    for root in roots:
        if root.exists() and root.is_dir() and root not in enqueued_dirs:
            enqueued_dirs.add(root)
            queue.append((root, 0))

    visited_dirs: set[Path] = set()
    candidates: list[Path] = []
    seen_candidates: set[Path] = set()
    entries_scanned = 0

    while queue and entries_scanned < max_entries:
        current_dir, depth = queue.popleft()
        if current_dir in visited_dirs:
            continue
        visited_dirs.add(current_dir)

        try:
            with os.scandir(current_dir) as it:
                subdirs: list[Path] = []
                for entry in it:
                    entries_scanned += 1
                    try:
                        is_dir = entry.is_dir(follow_symlinks=False)
                    except OSError:
                        continue

                    if is_dir:
                        if depth < max_depth and not _should_skip_dir(entry.name):
                            try:
                                resolved_sub = Path(entry.path).resolve(strict=False)
                            except OSError:
                                resolved_sub = Path(entry.path)
                            if resolved_sub not in visited_dirs and resolved_sub not in enqueued_dirs:
                                enqueued_dirs.add(resolved_sub)
                                subdirs.append(resolved_sub)
                    else:
                        try:
                            if not entry.is_file(follow_symlinks=False):
                                continue
                        except OSError:
                            continue

                        entry_norm = unicodedata.normalize("NFC", entry.name).casefold()
                        if entry_norm != target_norm:
                            continue

                        if size is not None:
                            try:
                                st = entry.stat(follow_symlinks=False)
                            except OSError:
                                continue
                            if st.st_size != size:
                                continue

                        candidate_path = Path(entry.path)
                        resolved_key = candidate_path.resolve(strict=False)
                        if resolved_key not in seen_candidates:
                            seen_candidates.add(resolved_key)
                            candidates.append(candidate_path)

                    if entries_scanned >= max_entries:
                        break

                for subdir in subdirs:
                    queue.append((subdir, depth + 1))
        except OSError:
            continue

    # 항목 수 한도에서 멈췄고 아직 탐색하지 않은 폴더가 남았으면 결과가 불완전합니다.
    truncated = bool(queue) and entries_scanned >= max_entries

    if len(candidates) == 1 and truncated:
        # 잘린 탐색에서 하나뿐인 후보를 원본으로 단정하지 않습니다.
        return {
            "found": False,
            "path": None,
            "candidates": [str(candidates[0])],
            "reason": "unverified",
            "truncated": True,
            "scanned": entries_scanned,
        }

    if len(candidates) == 1:
        matched_path = candidates[0]
        return {
            "found": True,
            "path": str(matched_path),
            "candidates": [str(matched_path)],
            "reason": "matched",
            "truncated": False,
            "scanned": entries_scanned,
        }

    if len(candidates) > 1:
        return {
            "found": False,
            "path": None,
            "candidates": [str(c) for c in candidates],
            "reason": "ambiguous",
            "truncated": truncated,
            "scanned": entries_scanned,
        }

    return {
        "found": False,
        "path": None,
        "candidates": [],
        "reason": "not_found",
        "truncated": truncated,
        "scanned": entries_scanned,
    }


def _is_jimaku_srt(path: Path) -> bool:
    """지마쿠가 만든 SRT 인지 머리말 표식으로 확인한다."""
    try:
        with path.open("r", encoding="utf-8", errors="replace") as file:
            head = file.read(2048)
    except OSError:
        return False
    return any(line.startswith(SRT_META_PREFIX) for line in head.splitlines())


def _same_content(a: Path, b: Path) -> bool:
    try:
        return a.stat().st_size == b.stat().st_size and a.read_bytes() == b.read_bytes()
    except OSError:
        return False


def _backup_target(dst_file: Path) -> Path | None:
    """.bak 보존 위치를 정한다. 같은 내용의 백업이 이미 있으면 None."""
    candidate = dst_file.with_name(dst_file.name + ".bak")
    number = 0
    while candidate.exists():
        if _same_content(candidate, dst_file):
            return None
        number += 1
        candidate = dst_file.with_name(f"{dst_file.name}.bak.{number}")
    return candidate


def _copy_subtitle_file(src_file: Path, dst_file: Path, previously_placed: frozenset[str] = frozenset()) -> str:
    """자막을 복사한다. 사용자의 기존 파일은 덮어쓰기 전에 .bak 로 보존한다. 이미 있으면 .bak.1, .bak.2 순으로 둔다."""
    if dst_file.is_symlink():
        # 링크를 따라 쓰면 엉뚱한 파일이 바뀐다.
        logger.warning("Subtitle destination is a symlink; skipped: %s", dst_file)
        return ""
    if src_file.resolve(strict=False) != dst_file.resolve(strict=False):
        if dst_file.exists() and not _same_content(src_file, dst_file):
            ours = str(dst_file) in previously_placed or _is_jimaku_srt(dst_file)
            backup = None if ours else _backup_target(dst_file)
            if backup is not None:
                shutil.copy2(dst_file, backup)
                logger.info("Existing subtitle preserved as %s", backup)
        shutil.copyfile(src_file, dst_file)
    try:
        os.chmod(dst_file, 0o644)
    except OSError:
        pass
    return str(dst_file)


def place_subtitles_alongside_video(
    video_path: Path | str,
    artifacts: Mapping[str, str | Path],
    *,
    primary_lang: str | None = None,
    dual_key: str = "dual",
    previously_placed: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """생성된 자막(.srt) 파일을 원본 영상 파일 옆에 동일한 파일명 stem으로 복사한다.

    previously_placed 는 지마쿠가 이전에 배치한 파일 경로(세션의 placed_subtitles)다.
    이 파일과 지마쿠 머리말이 있는 파일은 백업 없이 덮어쓴다.
    그 밖의 기존 파일은 .bak 로 한 번 보존한 뒤 덮어쓴다.
    """
    prior = frozenset(str(v) for v in (previously_placed or {}).values() if v)
    video_file = Path(video_path)
    if not video_file.exists() or not video_file.is_file():
        raise FileNotFoundError(f"자막을 배치할 원본 영상을 찾을 수 없습니다: {video_file}")

    dest_dir = video_file.parent
    if not dest_dir.exists() or not dest_dir.is_dir():
        raise FileNotFoundError(f"자막을 배치할 대상 폴더가 없습니다: {dest_dir}")

    stem = video_file.stem

    existing_artifacts: dict[str, Path] = {}
    for raw_key, raw_src in artifacts.items():
        key = str(raw_key or "").strip().lower()
        if not key or not raw_src:
            continue
        src_path = Path(raw_src)
        if src_path.exists() and src_path.is_file():
            existing_artifacts[key] = src_path

    if not existing_artifacts:
        return {}

    placed: dict[str, str] = {}

    dual_norm = dual_key.strip().lower()
    primary_norm = (primary_lang or "").strip().lower()
    default_src: Path | None = None
    if dual_norm and dual_norm in existing_artifacts:
        default_src = existing_artifacts[dual_norm]
    elif primary_norm and primary_norm in existing_artifacts:
        default_src = existing_artifacts[primary_norm]
    elif "ko" in existing_artifacts:
        default_src = existing_artifacts["ko"]
    else:
        default_src = next(iter(existing_artifacts.values()))

    if default_src is not None:
        default_dst = _copy_subtitle_file(default_src, dest_dir / f"{stem}.srt", prior)
        if default_dst:
            placed["default"] = default_dst

    for key, src_path in existing_artifacts.items():
        dst_path = dest_dir / f"{stem}.{key}.srt"
        copied = _copy_subtitle_file(src_path, dst_path, prior)
        if copied:
            placed[key] = copied

    logger.info(
        "Placed %d subtitle file(s) alongside video: dir=%s stem=%s",
        len(placed),
        dest_dir,
        stem,
    )
    return placed
