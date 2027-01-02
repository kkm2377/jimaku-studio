# Changelog

All notable changes to **Jimaku Studio** are documented in this file.
Versioning follows [Semantic Versioning](https://semver.org/) (`MAJOR.MINOR.PATCH`).

## Unreleased

- The optional Chrome viewer can remember five meaningful subtitle watches on this device, with progress and same-tab resume. This is off by default, uses no new permissions and never contacts a server. Disabling it clears the history and pending resumes.

## [3.1.0] - 2026-12-31

### Added & Improved
- Cross-platform `STT_ENGINE=auto` default: selects `mlx` (MLX Whisper) on Apple Silicon (`Darwin` + `arm64`) and `local` (`faster-whisper`) on Windows, Linux, and Intel Macs automatically.
- Simplified default local Ollama setup to a single model (`gemma4:12b` for both translation and optional review). Dedicated `translategemma:12b` remains configurable via `OLLAMA_TRANSLATION_MODEL`.
- Split heavy audio preprocessing packages (`torch`, `torchaudio`, `soundfile`, `demucs`) into optional `backend/requirements-preprocess.txt`; install only when needed via `--with-preprocess` (or `-WithPreprocess` on Windows).
- Added native Windows PowerShell scripts (`setup_jimaku.ps1`, `start_jimaku.ps1`) with safe `.env` parsing and browser auto-open (`-NoBrowser` opt-out).
- Added a two-layer onboarding experience: a collapsible 3-step guide in `/video` (engine check + copyable pull command, 10-second sample SRT trial via `GET /api/studio/example-srt`, playback tips) and full step-by-step tutorials in Korean (`docs/TUTORIAL.ko.md`), English (`docs/TUTORIAL.md`), and Japanese (`docs/TUTORIAL.ja.md`).

## [3.0.1] - 2026-12-20

### Added & Improved
- Optional `OPENAI_REASONING_EFFORT` (omitted from Chat Completions payload unless explicitly set; recommended `low` when connecting local reasoning servers such as Meta Muse Glimmer 1.5 via `muse-inference`).
- Bounded single retry for transient local loopback server errors (`500`/`502`/`503`/`504` on `127.0.0.1`/`localhost`/`::1` only) with a per-engine retry budget (5 retries max). Never retries remote/billable endpoints, never retries `429`/`401`/`403`/`400`/`404`, and never switches providers.
- Pre-flight `GET /v1/models` check for loopback OpenAI-compatible servers so unreachable servers or missing models are reported before starting a job.

## [3.0.0] - 2026-12-17

### Breaking Changes
- The public app is file-first. Browser tab recording, service-specific streaming integrations, billing-console tools and Drive archives are removed.
- The optional v2.1.x Cohere Transcribe 2 hybrid MLX path (`mlx-audio`) is omitted in v3.0.0 to keep local installation lean; local speech recognition uses MLX Whisper (`large-v3-turbo`) or `faster-whisper`.
- Use the explicit local or API configuration mode. API chat translation/review does not supply audio timestamps. Legacy client settings and automation routes are not migrated.
- The extension is an opt-in SRT viewer for the tab the user clicks. No persistent host access or browser-to-backend connection.
- The default web listener is loopback; configure LAN access separately. Legacy login and screen-based launch wrappers are retired.
- Keep [v2.1.1](https://github.com/kkm2377/jimaku-studio/releases/tag/v2.1.1) in its own checkout if legacy behavior is required. Keep existing subtitles and configuration backups.

### Added
- Two-task Web Studio: timed subtitles from media or timed SRT translation, with downloads and advanced controls.
- OpenAI-compatible text translation/review with explicit provider/model settings, and separate Google Cloud speech and NMT selections.

## [2.1.1] - 2026-12-16

### Documentation & Onboarding
- Fixed local AI setup command (`requirements-ai.txt`) and removed duplicate `.env` copy step after `./setup_no_ai.sh` so reinstalls never overwrite existing configurations.
- Rewrote `README.md`, `README.ko.md`, and `README.ja.md` with a clear 2-mode comparison table (Free Local AI vs. Cloud API), 3 step-by-step usage tutorials (including extension-free local video subtitling at `/video`), Linux/Windows `faster-whisper` guidance, and a troubleshooting FAQ.
- Shortened the synthetic Prime Video test job ID in `backend/tests/test_live_translation.py` to prevent secret-scanner false positives.

## [2.1.0] - 2026-12-16

Initial public open-source release of **Jimaku Studio**.

### Highlights
- **Studio UI Redesign (Web & Chrome Extension):**
  - Redesigned the Chrome Extension popup (`Now Watching`, `Subtitle Library`, `Settings`) with light/dark theme support, live subtitle style preview, quick navigation pills, and clear separation between real-time caption translation and high-quality audio recording.
  - Redesigned the Web Video Studio (`/video`) into a split Source/Monitor console with waveform dropzone, multi-candidate local video path selection, 5-stage progress timeline, track status chips, and filterable live console logs.
- **Local-First AI Pipeline & Quality Gate:**
  - Apple Silicon `mlx-whisper` (`large-v3-turbo`) + optional `Cohere Transcribe 2` hybrid STT, `htdemucs` vocal separation, Silero VAD, and local `Ollama` (`translategemma:12b` / `gemma4:12b`) translation & review.
  - Opt-in cloud support (Google Cloud Speech-to-Text V2 / Translation, OpenCode Go) with strict cost-safety defaults and no silent billing.
  - Hallucination & intro ghost guards, CSAI/SSAI ad-break timeline compensation, Korean CC anchor alignment, and audio cross-correlation sync calibration.
- **Reliability & Data Safety:**
  - Recording chunk race protection during finalize/abort, checkpointed resume for interrupted jobs, non-destructive subtitle output handling, and stale-state guards for live translation controls.
  - Removed all embedded personal OAuth/API credentials in favor of explicit environment/storage configuration (`GDRIVE_CLIENT_CONFIG_JSON`, `chrome.storage.local.gdriveApiKey`).
- **Verification:**
  - 877 backend `pytest` checks (plus 32 subtests) and 427 Chrome Extension `node --test` checks passing with GitHub Actions CI configured.
