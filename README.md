# Jimaku Studio

**Local-first bilingual subtitle studio for Korean video & streaming media — powered by Apple Silicon MLX, Ollama, FastAPI, and a Manifest V3 Chrome Extension.**

[English](README.md) · [한국어](README.ko.md) · [日本語](README.ja.md)

[![CI](https://github.com/kkm2377/jimaku-studio/actions/workflows/ci.yml/badge.svg)](https://github.com/kkm2377/jimaku-studio/actions/workflows/ci.yml)
![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)
![Version](https://img.shields.io/badge/Version-2.1.0-emerald.svg)
![Tests](https://img.shields.io/badge/Tests-1%2C290%2B%20passing-brightgreen.svg)
![Platform](https://img.shields.io/badge/Apple%20Silicon-MLX%20%2B%20Ollama-black.svg)

---

## Preview

| Web Video Studio (`/video`) | Chrome Extension Popup (`Jimaku STUDIO`) |
|---|---|
| ![Web Studio Dark](docs/images/studio-dashboard-dark.png) | ![Extension Popup Dark](docs/images/popup-watch-dark.png) |

<details>
<summary>More screenshots (Light mode, Subtitle Library, Settings)</summary>

| Web Studio (Light) | Subtitle Library & Preview | Settings |
|---|---|---|
| ![Web Studio Light](docs/images/studio-dashboard-light.png) | ![Popup Library](docs/images/popup-library-dark.png) | ![Popup Settings](docs/images/popup-settings-dark.png) |

</details>

---

## Why Jimaku Studio?

Many Korean shows, variety programs, and local videos lack accurate Japanese (or multilingual) subtitles—or lose subtitle timing after ad breaks, recaps, and multi-episode playback.

**Jimaku Studio** combines a local FastAPI pipeline, a web-based Video Studio console (`/video`), and a Chrome Extension into one cohesive workflow:

- **Local-First AI Pipeline (Zero Required Cloud Cost)**
  - **STT:** Apple Silicon `mlx-whisper` (`large-v3-turbo` default) + optional `Cohere Transcribe 2` MLX hybrid & `htdemucs` vocal separation + Silero VAD.
  - **Translation & Review:** Local **Ollama** (`translategemma:12b` for translation, `gemma4:12b` for Korean STT correction & Japanese subtitle review), with optional opt-in cloud backends (Google Cloud Translation / Speech-to-Text V2, OpenCode Go).
- **Subtitle Quality & Sync Engineering**
  - **Hallucination & Intro Ghost Guard:** Filters repetitive STT loops, silence hallucinations, and opening recap artifacts while preserving genuine dialogue repetitions.
  - **Ad-Break & Timeline Sync:** Handles CSAI/SSAI ad-break timeline shifts, live Korean CC anchor alignment, and audio cross-correlation sync offset calibration.
  - **Checkpoint Resume & Non-Destructive Outputs:** Resumes interrupted pipelines from dot-prefixed checkpoints without overwriting existing original media or same-named subtitles.
- **Dual-Mode Chrome Extension**
  - **Instant Track Translation:** Translates native captions/tracks in real time with keyboard sync shortcuts (`Alt+Shift+Left/Right/0/S`) and customizable subtitle overlay styling with live preview.
  - **Long-Session Tab Capture:** Offscreen Document recording with automatic episode boundary splitting, user-confirmed discard vs. crash-recovery separation, and bilingual SRT conversion.
- **Web Video Studio (`/video`)**
  - Local path auto-matching (zero-copy subtitle placement directly next to your video file), multi-candidate path selection, preset sync, live stage timeline, track status chips, and filterable console logs.

---

## Architecture

```text
Chrome Extension (MV3)                   Local FastAPI Backend (:8000)
├─ popup.html / popup.js (Studio UI)     ├─ /video          Web Video Studio
├─ background.js + offscreen.js          ├─ /api/recording  Chunked capture & recovery
├─ content.js + video-state.js           ├─ /api/video      Local path / upload jobs
├─ cc-sync.js + audio-sync.js            ├─ /api/subtitles  Library, presets, SRT convert
└─ gdrive.js (optional sync)             └─ /api/live-translation
                                                │
                                                ▼
                                         Pipeline Engine
                                         Demucs → Whisper MLX / Cloud STT
                                         → KO Review → TranslateGemma / NMT
                                         → JA Review → Quality Gate → KO/JA/Dual SRT
```

---

## Quick Start

### Prerequisites
- **Python 3.11+** (3.10+ supported for cloud/core mode; 3.11+ recommended for local MLX)
- **FFmpeg** (`brew install ffmpeg`)
- **Chrome** (or Chromium-based browser)
- *(For local AI mode)* **Apple Silicon Mac** + [Ollama](https://ollama.com)

### 1. Clone & Install

**Option A — Lightweight Core / Cloud-Only Mode (No local AI models downloaded)**
```bash
git clone https://github.com/kkm2377/jimaku-studio.git
cd jimaku-studio
./setup_no_ai.sh
cp backend/.env.example backend/.env
./start_jimaku.sh
```

**Option B — Local-First AI Mode (Apple Silicon + Ollama)**
```bash
git clone https://github.com/kkm2377/jimaku-studio.git
cd jimaku-studio
cd backend
python3 -m venv venv
source venv/bin/activate
pip install -r requirements-ai.txt
cp .env.ai.example .env

# Pull local Ollama models
ollama pull translategemma:12b
ollama pull gemma4:12b

# Start backend on http://127.0.0.1:8000
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Open **`http://localhost:8000/video`** to launch the Web Video Studio, or **`http://localhost:8000/docs`** for the OpenAPI reference.

### 2. Load the Chrome Extension
1. Open `chrome://extensions`
2. Enable **Developer mode**
3. Click **Load unpacked** and select the `extension/` directory
4. Open the **Jimaku STUDIO** popup and verify server connection in the **Settings** tab

### 3. Optional Google Drive Sync
No personal OAuth secrets or API keys are bundled in this open-source repository.
- To enable Google Drive subtitle sync, create your own **Desktop OAuth Client** in Google Cloud Console and set `GDRIVE_CLIENT_CONFIG_JSON` in `backend/.env`.
- For read-only public folder lookup from the extension, configure a restricted Google Drive API key in `chrome.storage.local` (`gdriveApiKey`).

---

## Running Tests

Jimaku Studio ships with **1,300+ automated unit and browser-harness tests** covering backend concurrency, subtitle quality gates, timeline math, extension state machines, and UI regression checks.

```bash
# Backend tests (870+ tests)
cd backend
python3 -m pytest -q

# Chrome Extension tests (420+ tests, requires Node.js 20+)
cd extension
node --test
```

---

## Safety & Usage Notice

- **Local-First & Cost-Safe Defaults:** Paid cloud engines (`google_cloud_nmt`, `google_cloud_speech`, `opencode_go`) are strictly opt-in and never enabled silently.
- **Network Security:** `ALLOW_REMOTE_WRITES=false` by default—LAN devices can read subtitles (`GET`), while write/mutation routes are restricted to loopback. Do not expose port `8000` directly to the public internet.
- **Accessibility & Legal Compliance:** Jimaku Studio is designed for personal language learning, local media subtitling, and accessibility assistance. It does **not** bypass or decrypt DRM. Users are responsible for complying with copyright laws and the Terms of Service of any media platform they use.

---

## Contributing & License

Contributions, bug reports, and ideas are welcome! See [CONTRIBUTING.md](CONTRIBUTING.md) and [SECURITY.md](SECURITY.md).

Released under the [MIT License](LICENSE).
