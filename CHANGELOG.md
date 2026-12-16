# Changelog

All notable changes to **Jimaku Studio** are documented in this file.
Versioning follows [Semantic Versioning](https://semver.org/) (`MAJOR.MINOR.PATCH`).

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
