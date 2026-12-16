"""애플리케이션 설정 관리"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings

from .utils.files import atomic_write_text

logger = logging.getLogger(__name__)


class Settings(BaseSettings):
    """환경변수 기반 설정"""

    # --- AI 실행 안전장치 ---
    # 새 장비에서는 명시적으로 켜기 전까지 AI 파이프라인과 모델 다운로드를 실행하지 않습니다.
    cloud_only: bool = False
    ai_enabled: bool = False

    @property
    def generation_enabled(self) -> bool:
        return self.cloud_only or self.ai_enabled

    ai_model_downloads_enabled: bool = False

    # --- STT 설정 ---
    stt_engine: Literal["local", "mlx", "google_cloud_speech"] = "mlx"
    allow_gcp_free_trial_speech: bool = False
    gcp_speech_auto_fallback_enabled: bool = True
    gcp_speech_min_credit_percent: float = 15.0
    gcp_speech_min_days_remaining: int = 3
    google_cloud_speech_project: str = ""
    google_cloud_speech_credentials: str = ""
    # 로컬 fallback 기본값. large-v3 는 Apple Silicon 에서 실시간 배속(0.9~1.3x)이라
    # 클라우드 quota 로 폴백할 때 오히려 시간이 늘어납니다. large-v3-turbo 는
    # 같은 인코더에 4레이어 디코더만 잘라 RTF 0.04~0.07 이므로 15~25배 빠릅니다.
    # 한국어 파인튜닝 4bit 모델(ko-turbo-4bit)은 읽기 음성 벤치마크CER 는
    # 좋았지만 실제 TV 방송(음악·효과음 혼재)에서 문장이 깨졌습니다 —실측 기준
    # 기본값으로 쓰지 않습니다.
    whisper_model_size: str = "large-v3-turbo"

    # --- 번역 설정 ---
    translation_engine: Literal["ollama", "google_cloud_nmt", "opencode_go"] = "ollama"
    google_cloud_translation_project: str = ""
    google_cloud_translation_credentials: str = ""
    google_cloud_translation_model: Literal["general/translation-llm", "general/nmt"] = (
        "general/translation-llm"
    )
    google_cloud_translation_location: str = "us-central1"
    google_cloud_translation_adaptive_glossary: bool = True
    opencode_go_env_file: str = "~/.config/opencode/opencode_go.env"
    opencode_go_api_key: str = Field(default="", repr=False)
    opencode_go_base_url: str = "https://opencode.ai/inference/go/openai/v1"
    opencode_go_translation_model: str = "gpt-6-luna"
    opencode_go_ko_review_model: str = "gpt-6-luna"
    opencode_go_review_model: str = "gpt-6-luna"
    opencode_go_timeout_seconds: int = 120
    ollama_base_url: str = "http://127.0.0.1:11434"
    ollama_model: str = "gemma4:12b"
    ollama_translation_model: str = "translategemma:12b"
    ollama_review_model: str = "gemma4:12b"
    ollama_timeout_seconds: int = 900
    # API 번역/교정의 동시 배치 수. Flash 계열은 4개 이상 병렬로도 안정적입니다.
    api_batch_concurrency: int = 6

    # --- TurboQuant 설정 ---
    # 참고: 예전의 TurboQuant(Qwen3.6-35B 기반 중국계 모델) 경로는
    # 1.7.56 에서 제거했습니다. 차이가 미미한 자리를 단일 공급처 모델로
    # 채우는 것은 유지보수와 검증 자료 양면에서 불리합니다. 기본 경로는
    # OpenAI Whisper / Meta Demucs / Silero VAD / Google Gemma·Gemini 처럼
    # 널리 쓰이는 모델만 씁니다. 되살리려면 Git 히스토리를 보세요.

    # --- 서버 설정 ---
    host: str = "0.0.0.0"
    port: int = 8000
    allow_remote_writes: bool = False  # LAN 기기는 조회만 허용하고 생성/설정 변경은 로컬로 제한

    # --- 오디오 처리 설정 ---
    audio_chunk_minutes: int = 10  # STT용 오디오 분할 크기 (분)
    stt_max_workers: int = 1  # STT 동시 처리 워커 수
    stt_safe_max_chunk_minutes: int = 10  # 세션 설정이 넘지 못하는 상한 (통합메모리가 작은 기기용 안전장치)
    min_auto_pipeline_seconds: float = 5.0  # 이 길이 미만 녹음은 자동 자막 파이프라인 생략
    recording_recovery_grace_seconds: int = 120  # 최근 청크가 있는 녹음은 서버 재시작 시 중단으로 오판하지 않음
    auto_pipeline_enabled: bool = True  # 녹음 완료 후 자동 자막 생성 여부
    recording_retention_days: int = 0  # 0이면 자동 삭제 안 함
    incomplete_recording_retention_days: int = 3  # 장애로 끊긴 미완성 녹음 보관 기간, 0이면 자동 삭제 안 함
    upload_temp_retention_hours: int = 24
    subtitle_conversion_job_retention_days: int = 7
    maintenance_interval_hours: int = 24

    # --- 번역 처리 설정 ---
    translation_batch_size: int = 50  # 한 배치당 자막 수

    # --- 기존 자막 실시간 번역 (넷플릭스) ---
    live_translation_api_concurrency: int = 4  # API 모드 동시 배치 요청 수. 로컬 모드는 항상 1

    # --- 오디오 전처리 설정 ---
    vad_enabled: bool = False  # VAD (음성 감지) 전처리 ON/OFF
    vad_threshold: float = 0.38  # 낮출수록 작은 목소리도 더 잡음
    vad_min_speech_duration_ms: int = 300
    vad_min_silence_duration_ms: int = 180
    vad_subtitle_overlap_threshold: float = 0.18
    demucs_enabled: bool = True  # Demucs 보컬 분리 ON/OFF
    demucs_model: Literal[
        "htdemucs",
        "htdemucs_ft",
        "htdemucs_6s",
        "hdemucs_mmi",
        "mdx",
        "mdx_extra",
        "mdx_extra_q",
        "mdx_q",
    ] = "htdemucs"  # Demucs 모델명
    demucs_safe_mode: bool = True  # 리소스 안전모드 (긴 파일 자동 스킵 등)
    demucs_device: Literal["auto", "cpu", "mps"] = "auto"
    demucs_chunk_minutes: int = 6
    demucs_max_audio_minutes: int = 95
    demucs_hard_max_audio_minutes: int = 95  # 세션별 safe_mode=false로 우회할 수 없는 상한
    demucs_timeout_seconds: int = 1500

    # --- 통합 메모리 보호 (기기 공통 안전장치) ---
    pipeline_min_available_memory_gb: float = 1.5
    pipeline_max_swap_used_gb: float = 20.0
    pipeline_resource_poll_seconds: float = 15.0
    # 이 대기는 전역 락을 잡은 채로 이뤄집니다. 0 이면 무한정이 되어 메모리
    # 압력이 지속되면 이후 모든 파이프라인이 영구히 행걸립니다.
    pipeline_resource_wait_timeout_seconds: float = 600.0
    pipeline_lock_poll_seconds: float = 2.0
    # 정상적인 장시간 파이프라인을 끊지 않으면서도 락 행걸림을 막는 상한입니다.
    pipeline_lock_max_wait_seconds: float = 28800.0
    mlx_memory_limit_gb: float = 10.0
    mlx_cache_limit_mb: int = 512

    # --- STT 보완 설정 ---
    stt_rescue_initial_gap: bool = False
    stt_rescue_gap_seconds: float = 45.0
    stt_rescue_window_seconds: int = 120
    stt_intro_guard_enabled: bool = True
    stt_intro_guard_seconds: float = 90.0
    stt_intro_isolated_gap_seconds: float = 12.0
    stt_gap_rescue_enabled: bool = True
    stt_gap_rescue_min_gap_seconds: float = 2.0
    stt_gap_rescue_max_gap_seconds: float = 180.0
    stt_gap_rescue_padding_seconds: float = 1.5
    stt_gap_rescue_min_speech_seconds: float = 0.6
    stt_gap_rescue_min_speech_ratio: float = 0.12
    stt_gap_rescue_max_gaps: int = 0  # 0이면 제한 없이 모든 의심 공백 검사
    stt_context_hint_max_chars: int = 140
    stt_auto_retry_enabled: bool = True
    # 분당 자막 수 하한. 실제 정상 회차(20260926_004309_262002)는 17.3개/분이었고,
    # 실패한 회차는 1.2개/분이었습니다. 8.0은 정상치의 절반 미만이라 음악·무언
    # 구간이 많은 회차도 통과시키면서, 인식이 대부분 누락된 경우를 잡아냅니다.
    stt_retry_min_per_minute: float = 8.0
    # 이 길이 이상인 녹음에만 분당 자막 수 기준을 적용합니다. 짧은 클립은
    # 분당 자막 수가 원래 낮으므로 exempt 합니다.
    stt_retry_min_per_minute_applies_after_minutes: float = 5.0
    stt_retry_title_line_threshold: int = 4
    stt_retry_junk_ratio_threshold: float = 0.015
    stt_retry_long_gap_count_threshold: int = 8
    stt_retry_max_gap_seconds_threshold: float = 45.0

    # --- AI 교정 설정 ---
    review_enabled: bool = True  # 번역 후 AI 교정 ON/OFF
    review_engine: Literal["ollama", "opencode_go"] = "ollama"
    review_batch_size: int = 150  # 교정 배치 크기

    # --- Google Drive 동기화 설정 ---
    gdrive_enabled: bool = False  # Google Drive 자막 동기화 ON/OFF
    gdrive_folder_id: str = ""  # Google Drive 공유 폴더 ID
    gdrive_audio_folder_id: str = ""  # 별도 Google 계정의 WAV 백업 폴더 ID

    # --- 경로 설정 ---
    @property
    def base_dir(self) -> Path:
        return Path(__file__).resolve().parent.parent

    @property
    def data_dir(self) -> Path:
        return self.base_dir / "data"

    @property
    def gcp_lifecycle_path(self) -> Path:
        """GCP 무료 크레딧 및 만료일·동기화 상태 저장 경로"""
        return self.data_dir / "gcp_lifecycle.json"

    @property
    def recordings_dir(self) -> Path:
        """기본 녹음 폴더 (하위 폴더 구조로 분리)"""
        return self.data_dir / "recordings"

    @property
    def recordings_chunks_dir(self) -> Path:
        """녹음 중 청크 임시 저장 폴더"""
        return self.recordings_dir / "chunks"

    @property
    def recordings_complete_dir(self) -> Path:
        """완성된 WAV 파일 폴더 (파이프라인 대상)"""
        return self.recordings_dir / "complete"

    @property
    def recordings_incomplete_dir(self) -> Path:
        """중단된 녹음 폴더 (파이프라인 대상 아님)"""
        return self.recordings_dir / "incomplete"

    @property
    def subtitles_ko_dir(self) -> Path:
        return self.data_dir / "subtitles" / "ko"

    @property
    def subtitles_ja_dir(self) -> Path:
        return self.data_dir / "subtitles" / "ja"

    @property
    def stt_diagnostics_dir(self) -> Path:
        return self.data_dir / "stt_diagnostics"

    @property
    def live_translations_dir(self) -> Path:
        return self.data_dir / "live_translations"

    def ensure_dirs(self) -> None:
        """필요한 디렉토리 생성"""
        for d in [
            self.recordings_chunks_dir,
            self.recordings_complete_dir,
            self.recordings_incomplete_dir,
            self.subtitles_ko_dir,
            self.subtitles_ja_dir,
            self.stt_diagnostics_dir,
            self.live_translations_dir,
        ]:
            d.mkdir(parents=True, exist_ok=True)

    model_config = {
        "env_file": ".env",
        "env_file_encoding": "utf-8",
        "extra": "ignore",
    }


settings = Settings()


AI_DISABLED_MESSAGE = (
    "이 장비에서는 AI 자막 생성이 비활성화되어 있습니다. "
    "AI 전용 장비에서만 AI_ENABLED=true를 설정하세요."
)


def enforce_ai_safety() -> None:
    """AI 비활성 장비에서 저장된 런타임 설정이 파이프라인을 다시 켜지 못하게 합니다."""
    if settings.cloud_only:
        settings.ai_enabled = False
        settings.ai_model_downloads_enabled = False
        settings.stt_engine = "google_cloud_speech"
        if settings.translation_engine == "ollama":
            settings.translation_engine = "google_cloud_nmt"
        if settings.review_engine != "opencode_go":
            settings.review_enabled = False
        settings.vad_enabled = False
        settings.demucs_enabled = False
        return
    if settings.ai_enabled:
        return
    settings.auto_pipeline_enabled = False
    settings.review_enabled = False
    settings.vad_enabled = False
    settings.demucs_enabled = False
    settings.stt_rescue_initial_gap = False
    settings.stt_gap_rescue_enabled = False


def require_ai_enabled() -> None:
    """모델 로딩 또는 다운로드 가능성이 있는 작업의 공통 진입 차단점입니다."""
    if not settings.ai_enabled:
        raise RuntimeError(AI_DISABLED_MESSAGE)


def require_generation_enabled() -> None:
    if not settings.generation_enabled:
        raise RuntimeError(AI_DISABLED_MESSAGE)


# --- Google Drive 설정 영속화 ---
# 익스텐션이 전달한 gdrive_folder_id를 파일로 저장하여 서버 재시작 후에도 유지.
# .env 값은 초기 기본값이며, 이 파일이 존재하면 덮어씌움.

_GDRIVE_CONFIG_PATH = settings.data_dir / "gdrive_config.json"
_RUNTIME_CONFIG_PATH = settings.data_dir / "runtime_config.json"
_RUNTIME_CONFIG_FIELDS = (
    "stt_engine",
    "gcp_speech_auto_fallback_enabled",
    "gcp_speech_min_credit_percent",
    "gcp_speech_min_days_remaining",
    "whisper_model_size",
    "audio_chunk_minutes",
    "stt_max_workers",
    "min_auto_pipeline_seconds",
    "auto_pipeline_enabled",
    "translation_batch_size",
    "ollama_base_url",
    "ollama_model",
    "ollama_timeout_seconds",
    "vad_enabled",
    "vad_threshold",
    "vad_subtitle_overlap_threshold",
    "demucs_enabled",
    "demucs_safe_mode",
    "demucs_device",
    "demucs_chunk_minutes",
    "demucs_max_audio_minutes",
    "demucs_timeout_seconds",
    "review_enabled",
    "stt_rescue_initial_gap",
    "stt_rescue_gap_seconds",
    "stt_rescue_window_seconds",
    "stt_intro_guard_enabled",
    "stt_intro_guard_seconds",
    "stt_intro_isolated_gap_seconds",
    "stt_gap_rescue_enabled",
    "stt_gap_rescue_min_gap_seconds",
    "stt_gap_rescue_max_gap_seconds",
    "stt_gap_rescue_padding_seconds",
    "stt_gap_rescue_min_speech_seconds",
    "stt_gap_rescue_min_speech_ratio",
    "stt_gap_rescue_max_gaps",
    "ollama_translation_model",
    "ollama_review_model",
    "api_batch_concurrency",
    "review_batch_size",
    "translation_engine",
    "google_cloud_translation_model",
    "google_cloud_translation_location",
    "google_cloud_translation_adaptive_glossary",
    "opencode_go_translation_model",
    "opencode_go_ko_review_model",
    "opencode_go_review_model",
    "review_engine",
)

# 숫자 설정의 안전한 범위(이상, 이하). API 검증과 저장 파일 로드가 같은 표를 씁니다.
# 0 분할이나 0 배치는 무한 루프와 0 나눗셈이 되므로 하한을 1 로 둡니다.
RUNTIME_NUMERIC_LIMITS: dict[str, tuple[float, float]] = {
    "gcp_speech_min_credit_percent": (0.0, 95.0),
    "gcp_speech_min_days_remaining": (0, 60),
    "audio_chunk_minutes": (1, 60),
    "stt_max_workers": (1, 16),
    "min_auto_pipeline_seconds": (0.0, 600.0),
    "translation_batch_size": (1, 500),
    "ollama_timeout_seconds": (1, 86400),
    "vad_threshold": (0.0, 1.0),
    "vad_subtitle_overlap_threshold": (0.0, 1.0),
    "demucs_chunk_minutes": (1, 60),
    "demucs_max_audio_minutes": (1, 600),
    "demucs_timeout_seconds": (30, 86400),
    "review_batch_size": (1, 1000),
    "api_batch_concurrency": (1, 16),
    "stt_rescue_gap_seconds": (0.0, 3600.0),
    "stt_rescue_window_seconds": (10, 3600),
    "stt_intro_guard_seconds": (0.0, 3600.0),
    "stt_intro_isolated_gap_seconds": (0.0, 3600.0),
    "stt_gap_rescue_min_gap_seconds": (0.0, 3600.0),
    "stt_gap_rescue_max_gap_seconds": (0.0, 3600.0),
    "stt_gap_rescue_padding_seconds": (0.0, 60.0),
    "stt_gap_rescue_min_speech_seconds": (0.0, 60.0),
    "stt_gap_rescue_min_speech_ratio": (0.0, 1.0),
    "stt_gap_rescue_max_gaps": (0, 1000),
}

# 고정된 선택지를 가진 설정. 모르는 값이 저장되면 파이프라인이 조용히 다른 길로 갑니다.
RUNTIME_CHOICES: dict[str, tuple[str, ...]] = {
    "stt_engine": ("local", "mlx", "google_cloud_speech"),
    "whisper_model_size": ("tiny", "base", "small", "medium", "large-v3", "large-v3-turbo"),
    "demucs_device": ("auto", "cpu", "mps"),
}


def _is_valid_runtime_value(key: str, value) -> bool:
    """저장된 런타임 설정 값이 안전한 범위 안인지 확인합니다."""
    if key in RUNTIME_CHOICES:
        return isinstance(value, str) and value in RUNTIME_CHOICES[key]
    if key in RUNTIME_NUMERIC_LIMITS:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return False
        low, high = RUNTIME_NUMERIC_LIMITS[key]
        return low <= value <= high
    return True


def quarantine_corrupt_file(path: Path) -> Path | None:
    """읽을 수 없는 파일을 지우지 않고 옆으로 치웁니다. 사람이 나중에 복구할 수 있게 남깁니다."""
    from datetime import datetime

    target = path.with_name(f"{path.name}.corrupt-{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}")
    try:
        path.replace(target)
    except OSError as exc:
        logger.error("손상된 파일을 옮기지 못했습니다(%s): %s", path, exc)
        return None
    logger.error("손상된 파일을 %s 로 옮겨 보존했습니다.", target.name)
    return target


_SUPPORTED_TRANSLATION_ENGINES = {"ollama", "google_cloud_nmt", "opencode_go"}
_SUPPORTED_REVIEW_ENGINES = {"ollama", "opencode_go"}


def _load_gdrive_config():
    """
    저장된 Google Drive 설정을 로드하여 settings에 반영.

    gdrive_config.json이 있으면 → 그 값을 사용 (.env보다 우선)
    gdrive_config.json이 없지만 .env에 값이 있으면 → json 파일로 저장 (이후 json이 소스)
    """
    if _GDRIVE_CONFIG_PATH.exists():
        try:
            import json
            data = json.loads(_GDRIVE_CONFIG_PATH.read_text(encoding="utf-8"))
            if "gdrive_enabled" in data:
                settings.gdrive_enabled = data["gdrive_enabled"]
            if "gdrive_folder_id" in data:
                settings.gdrive_folder_id = data["gdrive_folder_id"]
            settings.gdrive_audio_folder_id = data.get("gdrive_audio_folder_id") or ""
        except Exception as exc:
            logger.warning("Google Drive 설정 로드 실패: %s", exc)
    elif settings.gdrive_folder_id or settings.gdrive_audio_folder_id:
        # .env에 값이 있지만 config 파일이 아직 없는 경우 → 파일로 마이그레이션
        save_gdrive_config()


def save_gdrive_config(*, gdrive_audio_folder_id: str | None = None):
    """Drive 설정을 저장합니다. 오디오 폴더를 비우려면 빈 문자열을 명시합니다."""
    import json

    if gdrive_audio_folder_id is None:
        # 서버가 실행 중이어도 별도 CLI에서 저장한 오디오 폴더를 유지합니다.
        try:
            previous = json.loads(_GDRIVE_CONFIG_PATH.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            previous = {}
        gdrive_audio_folder_id = settings.gdrive_audio_folder_id
        if isinstance(previous, dict) and isinstance(previous.get("gdrive_audio_folder_id"), str):
            gdrive_audio_folder_id = previous["gdrive_audio_folder_id"]
    atomic_write_text(
        _GDRIVE_CONFIG_PATH,
        json.dumps({
            "gdrive_enabled": settings.gdrive_enabled,
            "gdrive_folder_id": settings.gdrive_folder_id,
            "gdrive_audio_folder_id": gdrive_audio_folder_id,
        }, ensure_ascii=False, indent=2),
    )


def _load_runtime_config():
    """저장된 런타임 파이프라인 설정을 로드합니다."""
    if not _RUNTIME_CONFIG_PATH.exists():
        return

    try:
        import json

        data = json.loads(_RUNTIME_CONFIG_PATH.read_text(encoding="utf-8"))
        normalized = False
        for key in _RUNTIME_CONFIG_FIELDS:
            if key in data:
                value = data[key]
                if key == "translation_engine" and value not in _SUPPORTED_TRANSLATION_ENGINES:
                    logger.warning(
                        "지원하지 않는 저장 번역 엔진 %r — ollama로 정규화",
                        value,
                    )
                    value = "ollama"
                    normalized = True
                if key == "review_engine" and value not in _SUPPORTED_REVIEW_ENGINES:
                    logger.warning(
                        "지원하지 않는 저장 교정 엔진 %r — ollama로 정규화",
                        value,
                    )
                    value = "ollama"
                    normalized = True
                if not _is_valid_runtime_value(key, value):
                    # 범위 밖 값은 적용하지 않고 현재(기본) 값을 지켜 파일도 바로잡습니다.
                    logger.warning(
                        "저장된 설정 %s=%r 이 허용 범위 밖이라 무시합니다.", key, value
                    )
                    normalized = True
                    continue
                setattr(settings, key, value)
        if normalized:
            save_runtime_config()
    except Exception as exc:
        logger.warning("런타임 설정 로드 실패: %s", exc)


def save_runtime_config(fields: set[str] | None = None):
    """런타임 파이프라인 설정을 저장합니다.

    ``fields``가 주어지면 해당 필드만 기존 파일에 병합합니다. AI 비활성
    장비에서 안전장치가 일시적으로 끈 값이 Google Drive 같은 무관한 설정
    저장을 통해 사용자 설정으로 굳어지는 것을 방지합니다.
    """
    import json

    settings.data_dir.mkdir(parents=True, exist_ok=True)
    if fields is None:
        payload = {key: getattr(settings, key) for key in _RUNTIME_CONFIG_FIELDS}
    else:
        selected_fields = set(fields).intersection(_RUNTIME_CONFIG_FIELDS)
        if not selected_fields:
            return

        payload = {}
        if _RUNTIME_CONFIG_PATH.exists():
            try:
                existing = json.loads(_RUNTIME_CONFIG_PATH.read_text(encoding="utf-8"))
                if not isinstance(existing, dict):
                    raise ValueError("런타임 설정은 JSON 객체여야 합니다.")
                payload = {
                    key: value
                    for key, value in existing.items()
                    if key in _RUNTIME_CONFIG_FIELDS
                }
            except Exception as exc:
                # 손상된 파일이 이후 모든 설정 변경을 막지 않게, 옆으로 보존하고 새로 씁니다.
                logger.warning("기존 런타임 설정이 손상되어 보존 후 새로 씁니다: %s", exc)
                quarantine_corrupt_file(_RUNTIME_CONFIG_PATH)
                payload = {}

        for key in selected_fields:
            payload[key] = getattr(settings, key)

    atomic_write_text(
        _RUNTIME_CONFIG_PATH,
        json.dumps(payload, ensure_ascii=False, indent=2),
    )


def _load_opencode_go_env(env_path: Path | None = None) -> None:
    """외부 OpenCode Go env 파일(~/.config/opencode/opencode_go.env)에서 키와 URL을 로드합니다."""
    target = env_path or Path(settings.opencode_go_env_file).expanduser()
    if not target.is_file():
        return
    try:
        parsed: dict[str, str] = {}
        for raw_line in target.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
                value = value[1:-1]
            parsed[key] = value
        if not settings.opencode_go_api_key.strip() and parsed.get("OPENCODE_GO_API_KEY"):
            settings.opencode_go_api_key = parsed["OPENCODE_GO_API_KEY"].strip()
        if parsed.get("OPENCODE_GO_BASE_URL"):
            settings.opencode_go_base_url = parsed["OPENCODE_GO_BASE_URL"].strip()
    except Exception as exc:
        logger.warning("외부 OpenCode Go env 파일 로드 실패(%s): %s", target, exc)


# 서버 시작 시 저장된 설정 로드
_load_opencode_go_env()
_load_gdrive_config()
_load_runtime_config()
enforce_ai_safety()
