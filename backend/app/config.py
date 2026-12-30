"""Server-only configuration: clients may select tasks, not endpoints or credentials."""
from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=BACKEND / ".env", env_file_encoding="utf-8", extra="ignore")
    host: str = "127.0.0.1"
    port: int = Field(default=8000, ge=1, le=65535)
    allow_remote_writes: bool = False
    data_dir: Path = BACKEND / "data"
    jimaku_mode: Literal["local", "api"] = "local"
    stt_engine: Literal["auto", "mlx", "local", "google_cloud_speech", "none"] = "auto"
    translation_engine: Literal["ollama", "openai", "google_cloud_nmt"] = "ollama"
    whisper_model_size: str = "large-v3-turbo"
    ai_model_downloads_enabled: bool = True
    mlx_memory_limit_gb: float = 10.0
    mlx_cache_limit_mb: int = 512

    ollama_base_url: str = "http://127.0.0.1:11434"
    ollama_translation_model: str = "gemma4:12b"
    ollama_review_model: str = "gemma4:12b"
    ollama_timeout_seconds: int = 900
    openai_api_base_url: str = ""
    openai_api_key: str = Field(default="", repr=False)
    openai_model: str = ""
    openai_reasoning_effort: str = ""
    openai_timeout_seconds: int = 120
    google_cloud_speech_project: str = ""
    google_cloud_speech_credentials: str = ""
    google_cloud_translation_project: str = ""
    google_cloud_translation_credentials: str = ""
    translation_batch_size: int = Field(default=30, ge=1, le=100)
    api_batch_concurrency: int = Field(default=2, ge=1, le=4)

    stt_auto_retry_enabled: bool = True
    stt_retry_min_per_minute: float = 8.0
    stt_retry_min_per_minute_applies_after_minutes: float = 5.0
    stt_retry_title_line_threshold: int = 4
    stt_retry_junk_ratio_threshold: float = 0.015
    stt_retry_long_gap_count_threshold: int = 8
    stt_retry_max_gap_seconds_threshold: float = 45.0


settings = Settings()
