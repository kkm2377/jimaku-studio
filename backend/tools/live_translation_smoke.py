"""넷플릭스 자막 바로 번역 경로를 실제 번역 엔진으로 점검하는 스모크 테스트.

서버를 거치지 않고 임시 폴더에서 서비스를 직접 실행하므로 자막 목록·sessions.json·
Google Drive에는 아무것도 남지 않습니다. 현재 설정의 번역 엔진(Cloud Translation,
OpenCode Go, 로컬 Ollama 중 하나)을 실제로 호출하므로 과금될 수 있습니다.

사용 예 (backend 폴더에서):
  venv/bin/python tools/live_translation_smoke.py --lines 48
"""

from __future__ import annotations

import argparse
import asyncio
import fcntl
import json
import re
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import PropertyMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import settings  # noqa: E402
from app.routers import recording  # noqa: E402
from app.services import live_translation  # noqa: E402

VIDEO_ID = "999000111"
GLOSSARY = "하준=ハジュン, 서연=ソヨン"
DIALOGUE = [
    "하준아, 오늘 저녁에 시간 있어?",
    "응, 왜? 무슨 일 있어?",
    "서연이가 너한테 할 말이 있대.",
    "나한테? 갑자기 왜?",
    "모르겠어. 직접 물어봐.",
    "알았어. 끝나고 연락할게.",
    "너 요즘 좀 이상한 거 알아?",
    "내가 뭘? 난 똑같은데.",
    "거짓말하지 마. 표정에 다 쓰여 있어.",
    "그냥 좀 피곤해서 그래.",
    "오빠, 이거 먹어 봐. 진짜 맛있어.",
    "고마워. 근데 이거 네가 만든 거야?",
    "아니, 엄마가 싸 주셨어.",
    "어머님 요리 솜씨 여전하시네.",
    "우리 내일 몇 시에 만나?",
    "열 시쯤 어때? 너무 이른가?",
    "괜찮아. 늦지만 마.",
    "OK, 그럼 역 앞에서 봐.",
    "하준 씨, 잠깐 얘기 좀 할 수 있을까요?",
    "네, 서연 씨. 말씀하세요.",
    "사실 저 다음 달에 회사 그만둬요.",
    "네? 정말요? 왜요?",
    "하고 싶은 일이 생겼어요.",
    "축하해요. 근데 좀 아쉽네요.",
    "저도요. 그동안 정말 고마웠어요.",
    "무슨 소리예요. 제가 더 고마웠죠.",
    "이따가 다 같이 밥이라도 먹어요.",
    "좋아요. 제가 쏠게요.",
    "진짜? 그럼 비싼 거 먹어야지.",
    "야, 적당히 해.",
]


def _stamp(seconds: float) -> str:
    whole = int(seconds)
    return f"{whole // 3600:02d}:{whole % 3600 // 60:02d}:{whole % 60:02d}.{int(seconds * 1000) % 1000:03d}"


def build_webvtt(line_count: int, seconds_per_cue: float = 4.0) -> str:
    """넷플릭스 webvtt-lssdh-ios8 형태(스타일 태그·효과음·노래 표기 포함)의 샘플 자막."""
    blocks = ["WEBVTT", ""]
    for index in range(line_count):
        if index % 15 == 7:
            text = "[문이 닫히는 소리]"
        elif index % 15 == 12:
            text = "♪ 너를 기다린 밤 ♪"
        else:
            text = DIALOGUE[index % len(DIALOGUE)]
        start = index * seconds_per_cue
        blocks.append(
            f"{index + 1}\n{_stamp(start)} --> {_stamp(start + seconds_per_cue - 0.8)} "
            "position:50.00%,middle align:middle size:80.00% line:84.67%\n"
            f"<c.korean><c.bg_transparent>&lrm;{text}</c.bg_transparent></c.korean>\n"
        )
    return "\n".join(blocks)


def _uses_local_ollama() -> bool:
    """현재 설정이 로컬 Ollama 번역을 쓰는지 알려 줍니다. 클라우드 엔진이면 모델을 올리지 않습니다."""
    return settings.translation_engine not in ("google_cloud_nmt", "opencode_go")


def _active_translation_model() -> str:
    if settings.translation_engine == "google_cloud_nmt":
        return settings.google_cloud_translation_model
    if settings.translation_engine == "opencode_go":
        return settings.opencode_go_translation_model
    return settings.ollama_translation_model


def _acquire_real_pipeline_lock():
    """로컬 모드가 실행 중인 녹음 파이프라인과 동시에 모델을 올리지 않게 실제 잠금을 잡습니다."""
    lock_path = settings.data_dir / "runtime" / "pipeline.global.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = lock_path.open("a+", encoding="utf-8")
    announced = False
    while True:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return handle
        except BlockingIOError:
            if not announced:
                print("다른 자막 작업이 실행 중입니다. 끝날 때까지 기다립니다…", flush=True)
                announced = True
            time.sleep(2)


async def _run(args: argparse.Namespace) -> dict:
    content = build_webvtt(args.lines)
    started_at = time.monotonic()
    first_batch: dict = {}
    translate_batch = live_translation.translate_text_batch_with_recovery

    async def timed_batch(engine, originals, **kwargs):
        result = await translate_batch(engine, originals, **kwargs)
        first_batch.setdefault("line", kwargs.get("global_offset", 0))
        first_batch.setdefault("seconds", round(time.monotonic() - started_at, 2))
        return result

    with patch.object(live_translation, "translate_text_batch_with_recovery", timed_batch):
        return await _translate(args, content, started_at, first_batch)


async def _translate(args: argparse.Namespace, content: str, started_at: float, first_batch: dict) -> dict:
    started = await live_translation.start_live_translation(
        video_id=VIDEO_ID,
        title="[스모크] 넷플릭스 자막 번역",
        source_language="ko",
        target_language="ja",
        subtitle_format="webvtt",
        subtitle_content=content,
        engine=args.engine,
        context_hint=GLOSSARY,
        position_seconds=args.position,
    )
    job = live_translation._JOBS[started["job_id"]]
    task = live_translation._TASKS.get(job.job_id)

    last_reported = -1
    while task is not None and not task.done():
        if len(job.translations) != last_reported:
            last_reported = len(job.translations)
            print(f"  진행 {last_reported}/{len(job.source)}줄 ({job.status}: {job.detail})", flush=True)
        await asyncio.sleep(0.2)
    if task is not None:
        await asyncio.gather(task, return_exceptions=True)
    total_seconds = round(time.monotonic() - started_at, 2)
    payload = live_translation.get_live_translation(job.job_id)

    position_line = next(
        (i for i, sub in enumerate(job.source) if sub.end.total_seconds() >= args.position),
        len(job.source) - 1,
    )
    translated = [job.translations.get(i, "") for i in range(len(job.source))]
    hangul_left = [text for text in translated if re.search(r"[가-힣]", text)]
    glossary_misses = [
        (sub.content, text)
        for sub, text in zip(job.source, translated)
        if ("하준" in sub.content and "ハジュン" not in text)
        or ("서연" in sub.content and "ソヨン" not in text)
    ]

    cache_started = time.monotonic()
    live_translation._JOBS.clear()
    cached = await live_translation.start_live_translation(
        video_id=VIDEO_ID,
        title="[스모크] 넷플릭스 자막 번역",
        source_language="ko",
        target_language="ja",
        subtitle_format="webvtt",
        subtitle_content=content,
        engine=args.engine,
        position_seconds=0,
    )

    sample_start = max(0, position_line - 2)
    return {
        "engine": args.engine,
        "model": _active_translation_model(),
        "status": payload["status"],
        "error": payload["error"],
        "source_cues_after_cleanup": len(job.source),
        "translated": payload["translated"],
        "position_seconds": args.position,
        "position_line_index": position_line,
        "first_translated_line_index": first_batch.get("line"),
        "seconds_to_first_batch": first_batch.get("seconds"),
        "seconds_total": total_seconds,
        "usage": payload["usage"],
        "hangul_left_lines": len(hangul_left),
        "empty_lines": sum(not text.strip() for text in translated),
        "glossary_misses": glossary_misses[:5],
        "cache_status": cached["status"],
        "cache_seconds": round(time.monotonic() - cache_started, 3),
        "cache_usage_unchanged": cached["usage"] == payload["usage"],
        "samples": [
            {"ko": job.source[i].content, "ja": translated[i]}
            for i in range(sample_start, min(len(job.source), sample_start + 10))
        ],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    # 실시간 번역은 서버 설정(translation_engine)이 고르는 엔진을 씁니다. 지원 값은 local 뿐입니다.
    parser.add_argument("--engine", choices=("local",), default="local")
    parser.add_argument("--lines", type=int, default=120, help="샘플 대사 수 (기본 120, 약 8분 분량)")
    parser.add_argument("--position", type=float, default=240.0, help="재생 위치(초). 이 구간부터 번역되는지 확인")
    args = parser.parse_args()

    lock_handle = _acquire_real_pipeline_lock() if _uses_local_ollama() else None
    try:
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(type(settings), "data_dir", new_callable=PropertyMock, return_value=Path(tmp)),
            patch.object(settings, "gdrive_enabled", False),
            patch.object(recording, "_sessions_file", Path(tmp) / "sessions.json"),
            patch.object(recording, "_sessions", {}),
            patch.object(recording, "_last_loaded_mtime_ns", None),
        ):
            report = asyncio.run(_run(args))
    except (ValueError, live_translation.LiveTranslationUnavailable) as exc:
        print(f"\n===== LIVE TRANSLATION SMOKE REPORT =====\n시작 실패: {exc}")
        return 2
    finally:
        if lock_handle is not None:
            lock_handle.close()

    print("\n===== LIVE TRANSLATION SMOKE REPORT =====")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["status"] == "done" else 1


if __name__ == "__main__":
    raise SystemExit(main())
