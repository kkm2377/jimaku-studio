"""Pydantic 스키마 정의"""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field

from ..config import RUNTIME_NUMERIC_LIMITS


# ─── 상태 Enum ───


class ProcessingStatus(str, Enum):
    """처리 상태"""
    recording = "recording"
    finalizing = "finalizing"
    incomplete = "incomplete"            # 녹음 중단 (미완성)
    ready = "ready"                      # 자막 생성 대기 (자동 자막 비활성화 시)
    processing = "processing"            # 업로드 영상에서 오디오 추출 중
    queued = "queued"                    # 다른 파이프라인 완료 대기
    waiting_stt = "waiting_stt"
    stt_processing = "stt_processing"
    waiting_ko_correction = "waiting_ko_correction"  # 한국어 보정 대기
    reviewing_ko = "reviewing_ko"        # 한국어 STT 보정 중
    waiting_translation = "waiting_translation"
    translating = "translating"
    waiting_review = "waiting_review"    # AI 교정 대기
    analyzing = "analyzing"              # AI 교정: 전체 문맥 분석 중
    reviewing = "reviewing"              # AI 교정: 배치 교정 중
    done_ko_only = "done_ko_only"        # 한국어 자막만 생성 완료 (레거시/부분 완료)
    done = "done"
    error = "error"
    canceled = "canceled"                # 서버 재시작 등으로 중단됨
    unknown = "unknown"


# ─── 녹음 관련 ───


class RecordingStartRequest(BaseModel):
    """녹음 시작 요청"""
    title: str = ""
    url: str = ""
    context_hint: str = ""
    labels: list[str] = Field(default_factory=list)
    selective_language_enabled: bool = False
    selective_source_language: Literal["ko", "ja", "en", "zh"] = "ja"
    selective_output_language: Literal["ko", "ja", "en", "zh"] = "ja"
    turbo_stt_enabled: bool = False
    gemini_api_key: Optional[str] = None


class SessionTitleUpdateRequest(BaseModel):
    """녹음 세션 제목 변경 요청. 문자열이 아닌 값이 세션 저장소에 들어가지 못하게 막습니다."""
    title: str = Field(default="", max_length=1000)


class RecordingStartResponse(BaseModel):
    """녹음 시작 응답"""
    session_id: str
    message: str


class RecordingSyncAnchorRequest(BaseModel):
    """녹음 타임라인과 영상 타임라인을 연결하는 시작 기준점."""
    session_id: str
    video_start_time_seconds: float = Field(ge=0)
    video_duration_seconds: Optional[float] = Field(default=None, gt=0, allow_inf_nan=False)
    subtitle_sync_offset_seconds: float
    recorder_started_at_ms: Optional[int] = None
    video_started_at_ms: Optional[int] = None
    video_was_paused: bool = True
    playback_rate: float = Field(default=1.0, gt=0)
    sync_method: str = "recording_video_handshake"


class RecordingSyncAnchorResponse(BaseModel):
    session_id: str
    subtitle_sync_offset_seconds: float
    message: str


class RecordingFinalizeRequest(BaseModel):
    """녹음 완료 요청"""
    session_id: str
    finalize_reason: str = "unknown"
    trim_trailing_silent_chunks: bool = False


class RecordingFinalizeResponse(BaseModel):
    """녹음 완료 응답"""
    session_id: str
    filename: str
    duration_seconds: Optional[float] = None
    message: str


class RecordingAbortRequest(BaseModel):
    """녹음 중단 요청 (수동 중단 — 파이프라인 미실행)"""
    session_id: str
    # 사용자가 영상 도중 멈춘 녹음은 자막 품질을 보장할 수 없어 보관하지 않고 지웁니다.
    # 장애로 끊긴 녹음은 False로 보내 미완성으로 보관합니다.
    discard: bool = False
    trim_trailing_silent_chunks: bool = False


class RecordingAbortResponse(BaseModel):
    """녹음 중단 응답"""
    session_id: str
    filename: Optional[str] = None
    duration_seconds: Optional[float] = None
    message: str


class RecordingRetryRequest(BaseModel):
    """녹음/자막 파이프라인 재시작 요청"""
    session_id: str


class RecordingRetryResponse(BaseModel):
    """녹음/자막 파이프라인 재시작 응답"""
    ok: bool
    session_id: str
    message: str
    resume_stage: str


class RecordingListItem(BaseModel):
    """녹음 목록 항목"""
    session_id: str
    title: str
    url: str
    status: ProcessingStatus
    chunk_count: int
    filename: Optional[str] = None
    created_at: datetime
    detail: Optional[str] = None        # 상세 진행 메시지 (예: "STT 처리 중 (3/12 청크 완료)")
    progress: Optional[int] = None      # 전체 파이프라인 진행률 (0-100)
    duration_seconds: Optional[float] = None  # 녹음 길이 (초)


# ─── 자막 관련 ───


class SubtitleListItem(BaseModel):
    """자막 목록 항목"""
    filename: str
    language: str
    size_bytes: int
    created_at: datetime
    updated_at: datetime
    # 세션 메타데이터 (sessions.json에서 조인)
    title: Optional[str] = None
    url: Optional[str] = None
    duration_seconds: Optional[float] = None
    session_id: Optional[str] = None
    context_hint: str = ""
    program_name: Optional[str] = None
    episode_label: Optional[str] = None
    labels: list[str] = Field(default_factory=list)
    subtitle_sync_offset_seconds: Optional[float] = None


class SubtitleListResponse(BaseModel):
    """자막 목록 응답"""
    subtitles: list[SubtitleListItem]


class ContextPresetRecord(BaseModel):
    """기기 사이에서 병합되는 컨텍스트 힌트 프리셋 한 건."""

    id: str = Field(min_length=1, max_length=200)
    name: str = Field(min_length=1, max_length=200)
    contextHint: str = Field(default="", max_length=20000)
    labels: str = Field(default="", max_length=5000)
    updatedAt: int = Field(ge=0)
    deletedAt: Optional[int] = Field(default=None, ge=0)


class ContextPresetSyncRequest(BaseModel):
    """Google Drive 프리셋 양방향 병합 요청."""

    folder_id: str = Field(min_length=10, max_length=300, pattern=r"^[A-Za-z0-9_-]+$")
    records: list[ContextPresetRecord] = Field(default_factory=list, max_length=2000)


# ─── 상태 조회 ───


class StatusResponse(BaseModel):
    """처리 상태 응답"""
    session_id: str
    status: ProcessingStatus
    detail: str = ""
    korean_subtitle: Optional[str] = None
    japanese_subtitle: Optional[str] = None


# ─── 설정 관련 ───


class ConfigResponse(BaseModel):
    """현재 설정 응답"""
    cloud_only: bool = False
    ai_enabled: bool = False
    ai_model_downloads_enabled: bool = False
    stt_engine: str
    cohere_mlx_available: bool = False
    whisper_model_size: str
    translation_engine: str
    google_cloud_translation_project: str = ""
    google_cloud_translation_available: bool = False
    google_cloud_translation_model: str = "general/translation-llm"
    google_cloud_translation_location: str = "us-central1"
    google_cloud_translation_adaptive_glossary: bool = True
    opencode_go_available: bool = False
    opencode_go_base_url: str = "https://opencode.ai/inference/go/openai/v1"
    opencode_go_translation_model: str = "gpt-6-luna"
    opencode_go_ko_review_model: str = "gpt-6-luna"
    opencode_go_review_model: str = "gpt-6-luna"
    allow_gcp_free_trial_speech: bool = False
    gcp_speech_auto_fallback_enabled: bool = True
    gcp_speech_min_credit_percent: float = 15.0
    gcp_speech_min_days_remaining: int = 3
    gcp_speech_credit_guard_active: bool = False
    gcp_speech_credit_guard_reason: str = ""
    gcp_speech_guard_action: str = "stop"  # "switch_local" 또는 "stop"
    ollama_base_url: str = "http://127.0.0.1:11434"
    ollama_model: str = "gemma4:12b"
    ollama_translation_model: str = "translategemma:12b"
    ollama_review_model: str = "gemma4:12b"
    ollama_ready: bool = False
    ollama_translation_ready: bool = False
    ollama_review_ready: bool = False
    ollama_status_message: str = ""
    audio_chunk_minutes: int
    stt_max_workers: int
    min_auto_pipeline_seconds: float = 5.0
    auto_pipeline_enabled: bool = True
    translation_batch_size: int
    # 전처리 설정
    vad_enabled: bool = False
    vad_threshold: float = 0.38
    vad_subtitle_overlap_threshold: float = 0.18
    demucs_enabled: bool = True
    demucs_safe_mode: bool = True
    demucs_device: str = "auto"
    demucs_chunk_minutes: int = 6
    demucs_max_audio_minutes: int = 95
    demucs_timeout_seconds: int = 1500
    # AI 교정 설정
    review_enabled: bool = True
    review_engine: str = ""
    review_mode: str = "ollama"
    # STT 보완 설정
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
    stt_gap_rescue_max_gaps: int = 0
    # Google Drive 동기화 설정
    gdrive_enabled: bool = False
    gdrive_folder_id: str = ""


def _limited(name: str):
    """config.RUNTIME_NUMERIC_LIMITS 의 범위를 요청 검증에 그대로 씁니다."""
    low, high = RUNTIME_NUMERIC_LIMITS[name]
    return Field(default=None, ge=low, le=high)


class ConfigUpdateRequest(BaseModel):
    """설정 업데이트 요청"""
    stt_engine: Optional[Literal["local", "mlx", "google_cloud_speech", "api"]] = None
    gcp_speech_auto_fallback_enabled: Optional[bool] = None
    gcp_speech_min_credit_percent: Optional[float] = _limited("gcp_speech_min_credit_percent")
    gcp_speech_min_days_remaining: Optional[int] = _limited("gcp_speech_min_days_remaining")
    whisper_model_size: Optional[Literal["tiny", "base", "small", "medium", "large-v3", "large-v3-turbo"]] = None
    ollama_base_url: Optional[str] = None
    ollama_model: Optional[str] = None
    ollama_timeout_seconds: Optional[int] = _limited("ollama_timeout_seconds")
    ollama_translation_model: Optional[str] = None
    ollama_review_model: Optional[str] = None
    translation_engine: Optional[Literal["ollama", "google_cloud_nmt", "opencode_go"]] = None
    google_cloud_translation_model: Optional[Literal["general/translation-llm", "general/nmt"]] = None
    google_cloud_translation_adaptive_glossary: Optional[bool] = None
    opencode_go_translation_model: Optional[str] = None
    opencode_go_ko_review_model: Optional[str] = None
    opencode_go_review_model: Optional[str] = None
    audio_chunk_minutes: Optional[int] = _limited("audio_chunk_minutes")
    stt_max_workers: Optional[int] = _limited("stt_max_workers")
    min_auto_pipeline_seconds: Optional[float] = _limited("min_auto_pipeline_seconds")
    auto_pipeline_enabled: Optional[bool] = None
    translation_batch_size: Optional[int] = _limited("translation_batch_size")
    # 전처리 설정
    vad_enabled: Optional[bool] = None
    vad_threshold: Optional[float] = _limited("vad_threshold")
    vad_subtitle_overlap_threshold: Optional[float] = _limited("vad_subtitle_overlap_threshold")
    demucs_enabled: Optional[bool] = None
    demucs_safe_mode: Optional[bool] = None
    demucs_device: Optional[Literal["auto", "cpu", "mps"]] = None
    demucs_chunk_minutes: Optional[int] = _limited("demucs_chunk_minutes")
    demucs_max_audio_minutes: Optional[int] = _limited("demucs_max_audio_minutes")
    demucs_timeout_seconds: Optional[int] = _limited("demucs_timeout_seconds")
    # AI 교정 설정
    review_enabled: Optional[bool] = None
    review_mode: Optional[Literal["ollama", "opencode_go"]] = None
    review_batch_size: Optional[int] = _limited("review_batch_size")
    # API 번역 동시 배치 수
    api_batch_concurrency: Optional[int] = _limited("api_batch_concurrency")
    # STT 보완 설정
    stt_rescue_initial_gap: Optional[bool] = None
    stt_rescue_gap_seconds: Optional[float] = _limited("stt_rescue_gap_seconds")
    stt_rescue_window_seconds: Optional[int] = _limited("stt_rescue_window_seconds")
    stt_intro_guard_enabled: Optional[bool] = None
    stt_intro_guard_seconds: Optional[float] = _limited("stt_intro_guard_seconds")
    stt_intro_isolated_gap_seconds: Optional[float] = _limited("stt_intro_isolated_gap_seconds")
    stt_gap_rescue_enabled: Optional[bool] = None
    stt_gap_rescue_min_gap_seconds: Optional[float] = _limited("stt_gap_rescue_min_gap_seconds")
    stt_gap_rescue_max_gap_seconds: Optional[float] = _limited("stt_gap_rescue_max_gap_seconds")
    stt_gap_rescue_padding_seconds: Optional[float] = _limited("stt_gap_rescue_padding_seconds")
    stt_gap_rescue_min_speech_seconds: Optional[float] = _limited("stt_gap_rescue_min_speech_seconds")
    stt_gap_rescue_min_speech_ratio: Optional[float] = _limited("stt_gap_rescue_min_speech_ratio")
    stt_gap_rescue_max_gaps: Optional[int] = _limited("stt_gap_rescue_max_gaps")
    # Google Drive 동기화 설정
    gdrive_enabled: Optional[bool] = None
    gdrive_folder_id: Optional[str] = None


class GcpLifecycleUpdateRequest(BaseModel):
    """GCP 무료 체험 기간·예산·실시간 동기화 스냅샷 갱신 요청."""

    project_label: Optional[str] = None
    trial_start_date: Optional[str] = None
    trial_end_date: Optional[str] = None
    credit_budget_usd: Optional[float] = Field(default=None, ge=0.0)
    manual_spent_offset_usd: Optional[float] = Field(default=None, ge=0.0)
    billing_console_url: Optional[str] = None
    billing_account_id: Optional[str] = None
    currency_code: Optional[str] = None
    currency_symbol: Optional[str] = None
    synced_credit_name: Optional[str] = None
    synced_status_text: Optional[str] = None
    synced_original_amount: Optional[float] = Field(default=None, ge=0.0)
    synced_remaining_amount: Optional[float] = Field(default=None, ge=0.0)
    synced_percent_remaining: Optional[float] = Field(default=None, ge=0.0, le=100.0)
    last_synced_at: Optional[str] = None
    cancel_checklist_done: Optional[list[str]] = None


class GcpStatusResponse(BaseModel):
    """GCP 크레딧·수명 상태 및 Cloud Translation ADC 요약 응답."""

    lifecycle: dict[str, Any]
    credentials: dict[str, Any]
