"""Publish a validated comparison as a distinct edition; never overwrite its source.

Run only after audio/translation review. The backend must be idle; restart it
afterwards to refresh its in-memory session catalog.
"""
import argparse
import asyncio
import copy
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import srt

from app.config import settings
from app.routers import recording
from app.services import cloud_storage
from app.services.audio import get_audio_duration
from app.services.pipeline import _inject_srt_metadata
from app.utils.files import atomic_write_text
from app.utils.srt_metadata import strip_srt_metadata


def _valid_timestamps(subtitles: list[srt.Subtitle], duration: float) -> tuple[list[srt.Subtitle], list[srt.Subtitle]]:
    valid: list[srt.Subtitle] = []
    invalid: list[srt.Subtitle] = []
    limit = float(duration) + 1.0 if duration and duration > 0 else None
    for sub in subtitles:
        start = sub.start.total_seconds()
        end = sub.end.total_seconds()
        if start < 0 or end <= start or (limit is not None and end > limit):
            invalid.append(sub)
        else:
            valid.append(sub)
    return valid, invalid


def validate_pair(contents, duration):
    parsed = {lang: list(srt.parse(text)) for lang, text in contents.items()}
    ko, ja = parsed["ko"], parsed["ja"]
    if not ko or len(ko) != len(ja):
        raise ValueError("KO/JA cue counts do not match")
    for subtitles in parsed.values():
        if _valid_timestamps(subtitles, duration)[1] or any(not s.content.strip() for s in subtitles):
            raise ValueError("Invalid subtitle timing/content")
    if any(a.start != b.start or a.end != b.end for a, b in zip(ko, ja)):
        raise ValueError("KO/JA timestamps do not match")
    return len(ko)


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source_session_id")
    parser.add_argument("comparison_dir", type=Path)
    args = parser.parse_args()
    root = args.comparison_dir.resolve()
    report = json.loads((root / "complete.json").read_text())
    if report.get("quality_status") != "audited" or report.get("critical_speech_windows"):
        raise ValueError("Comparison is not ready for publication")
    recording._load_sessions()
    sessions = recording.get_sessions()
    if any(info.get("status") not in {"done", "done_ko_only", "error", "incomplete"}
           for info in sessions.values()):
        raise RuntimeError("Backend must be idle before publishing an isolated edition")
    original = copy.deepcopy(sessions[args.source_session_id])
    folder = original.get("gdrive_target_folder") or settings.gdrive_folder_id
    before_remote = cloud_storage._fetch_existing_metadata(folder)
    contents = {lang: (root / f"candidate.{lang}.srt").read_text(encoding="utf-8") for lang in ("ko", "ja")}
    duration = await get_audio_duration(settings.recordings_complete_dir / f"{args.source_session_id}.wav")
    count = validate_pair(contents, duration)
    if count != report.get("after"):
        raise ValueError("Subtitle files do not match the completed audit")
    digest = hashlib.sha256((contents["ko"] + contents["ja"]).encode()).hexdigest()[:10]
    edition_id = f"{args.source_session_id}_improved_{digest}"
    remote_name = f"{args.source_session_id}_개선판_{digest}.srt"
    staging = {}
    for lang, text in contents.items():
        staging[lang] = root / "publication" / lang / remote_name
        staging[lang].parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(staging[lang], text)
    urls = cloud_storage.upload_language_subtitles(edition_id, staging, target_folder_id=folder)
    if set(urls) != {"ko", "ja"}:
        raise RuntimeError("Both language uploads must succeed")
    for lang, url in urls.items():
        file_id = parse_qs(urlparse(url).query)["id"][0]
        remote = cloud_storage._drive_api_call(lambda service: service.files().get_media(fileId=file_id).execute())
        if remote.decode("utf-8") != strip_srt_metadata(contents[lang]):
            raise RuntimeError(f"Drive readback mismatch: {lang}")
    now = datetime.now(timezone.utc).isoformat()
    edition = copy.deepcopy(original)
    edition.update(session_id=edition_id, title=original["title"] + " [개선판]",
        filename=f"{edition_id}.wav", status="done", created_at=now, updated_at=now,
        source_session_id=args.source_session_id,
        detail="음성 누락 복구·다국어 교차 검사 완료",
        gdrive_files=urls, gdrive_target_folder=folder)
    if edition_id in sessions:
        edition["created_at"] = sessions[edition_id].get("created_at", now)
    for lang, text in contents.items():
        path = settings.data_dir / "subtitles" / lang / f"{edition_id}.srt"
        if path.exists() and path.read_text(encoding="utf-8") != text:
            raise RuntimeError("Refusing to overwrite different local edition contents")
        atomic_write_text(path, text)
    sessions[edition_id] = edition
    recording._save_sessions()
    for lang in contents:
        _inject_srt_metadata(settings.data_dir / "subtitles" / lang / f"{edition_id}.srt", edition_id)
    cloud_storage.upload_metadata(folder, include_session_id=edition_id, only_session_id=edition_id)
    after_remote = cloud_storage._fetch_existing_metadata(folder)
    if after_remote.get(edition_id, {}).get("files") != urls:
        raise RuntimeError("Drive metadata readback did not contain the edition")
    for sid, info in before_remote.items():
        if sid not in {edition_id, "_jimaku"} and after_remote.get(sid) != info:
            raise RuntimeError("An existing remote catalog entry changed unexpectedly")
    result = {"session_id": edition_id, "title": edition["title"], "cue_count": count,
        "urls": urls, "metadata_url": cloud_storage.get_metadata_url(folder), "published_at": now,
        "sha256": {lang: hashlib.sha256(text.encode()).hexdigest() for lang, text in contents.items()}}
    atomic_write_text(root / "publication.json", json.dumps(result, ensure_ascii=False, indent=2))
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
