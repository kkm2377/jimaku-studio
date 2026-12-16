# Jimaku Studio

**Local-first bilingual subtitle studio for Korean videos & media you have rights to use — powered by Apple Silicon MLX, Ollama, FastAPI, and an optional Chrome Extension.**

*No Chrome extension required to start: generate your first Japanese or Korean–Japanese bilingual `.srt` directly from a local video file at `/video`.*

[English](README.md) · [한국어](README.ko.md) · [日本語](README.ja.md)

[![CI](https://github.com/kkm2377/jimaku-studio/actions/workflows/ci.yml/badge.svg)](https://github.com/kkm2377/jimaku-studio/actions/workflows/ci.yml)
![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)
![Version](https://img.shields.io/badge/Version-2.1.1-emerald.svg)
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

## Choose Your Mode

Jimaku Studio supports two ways to generate subtitles. **Local mode never silently falls back to a paid API.**

| Mode | Best For | Supported OS | Local Model Downloads | API Cost |
|---|---|---|---|---|
| **1. Free Local AI Mode** | Zero API billing, full privacy on your own machine | Apple Silicon macOS (`mlx-whisper` + `Ollama`); Linux/Windows (`faster-whisper` via `STT_ENGINE=local` + `Ollama`) | Yes (~10–20 GB for Whisper + Ollama models) | **\$0 (No API key needed)** |
| **2. Cloud API Mode** | Lightweight setup without heavy local PyTorch/Whisper/Ollama models | macOS / Linux / Windows (Python 3.10+) | No | Depends on your Google Cloud project/free-tier quota |

---

## Quick Start

### Prerequisites
- **Python 3.11+** (3.10+ supported for Cloud API mode; 3.11+ recommended for Apple Silicon MLX)
- **FFmpeg** (`brew install ffmpeg` on macOS, `apt install ffmpeg` on Ubuntu)
- *(For Free Local AI Mode)* **[Ollama](https://ollama.com)** running locally (`ollama serve`)
- *(Optional)* **Chrome** (only needed if you want live browser overlay / recording features)

### Option 1 — Free Local AI Mode (Apple Silicon / Local Machine)

```bash
git clone https://github.com/kkm2377/jimaku-studio.git
cd jimaku-studio/backend
python3 -m venv venv
source venv/bin/activate
pip install -r requirements-ai.txt
cp .env.ai.example .env

# Pull local translation & review models in Ollama
ollama pull translategemma:12b
ollama pull gemma4:12b

# Start the local backend (loopback-only by default)
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

> **Linux / Windows users:** Edit `backend/.env` and set `STT_ENGINE=local` to use `faster-whisper` instead of Apple Silicon `mlx-whisper`.

### Option 2 — Lightweight Cloud API Mode (No Local AI Models)

```bash
git clone https://github.com/kkm2377/jimaku-studio.git
cd jimaku-studio
./setup_no_ai.sh
```

`setup_no_ai.sh` creates `backend/.env` from `backend/.env.example` only if `.env` does not already exist (your existing configuration is preserved). Open `backend/.env` and configure your Google Cloud Translation / Speech-to-Text V2 credentials (`GOOGLE_CLOUD_TRANSLATION_PROJECT`, `GOOGLE_CLOUD_TRANSLATION_CREDENTIALS`, and optionally `ALLOW_GCP_FREE_TRIAL_SPEECH=true`), then run:

```bash
./start_jimaku.sh
```

**Success check:** Open **`http://127.0.0.1:8000/video`** in your browser and confirm the top-right badge shows **서버 연결됨 (Connected)** and your active engine under **처리 설정 (Processing Settings)**. OpenAPI docs are available at `http://127.0.0.1:8000/docs`.

---

## Step-by-Step Usage Tutorials

### Tutorial 1: Video File → Japanese / Bilingual SRT (No Extension Needed)
1. Open **`http://127.0.0.1:8000/video`**.
2. Drag and drop a local video (`MP4`, `MKV`, `WebM`, `MOV`, `M4V`) into the **영상 가져오기 (Source)** dropzone, or paste its full local path.
   - If Jimaku finds the exact file locally, it skips uploading and places the finished `.srt` right next to your video (without overwriting existing same-named files).
3. Select **Source Language** (`한국어`) and **Target Language** (`일본어`), and toggle **동시 자막 (Dual Subtitles)** if you want Korean + Japanese stacked lines.
4. Click **자막 만들기 시작 (Start)**. Track progress across the 5-stage monitor (`접수 → 소리 추출 → 음성 인식 → 번역 → 내보내기`).
5. Download `ko.srt`, `ja.srt`, or `dual.srt` directly from the monitor card (outputs are also stored under `backend/data/subtitles/`).

### Tutorial 2: Existing Korean `.srt` → Japanese / Bilingual `.srt` (Exact Timestamps Preserved)
1. Load the Chrome Extension (see Tutorial 3) or call `POST /api/subtitles/convert-bilingual`.
2. Open the **자막 보관함 (Subtitle Library)** tab → expand **SRT 변환 (SRT Converter)**.
3. Drop your `.srt` file. Jimaku translates dialogue batches while preserving every original cue number and timecode.
4. Download the finished `ja.srt` / `dual.srt` directly from the popup. Existing same-named files in shared folders are never overwritten.

### Tutorial 3: Optional Chrome Extension (Overlay, Sync Shortcuts & Live Captions)
1. Download `jimaku-studio-extension-v2.1.1.zip` from [GitHub Releases](https://github.com/kkm2377/jimaku-studio/releases) and unzip it (or use the `extension/` folder from your clone).
2. Open `chrome://extensions`, enable **Developer mode**, click **Load unpacked**, and select the extracted folder.
3. Click the **Jimaku STUDIO** icon → **설정 (Settings)** → verify server URL (`http://127.0.0.1:8000` or `http://localhost:8000`) and click **연결 테스트 (Test Connection)**.
4. Load any generated subtitle from **자막 보관함 (Subtitle Library)** onto your active video tab, or adjust sync live with keyboard shortcuts:
   - `Alt+Shift+Right`: advance subtitles `+0.5s`
   - `Alt+Shift+Left`: delay subtitles `-0.5s`
   - `Alt+Shift+0`: reset sync offset
   - `Alt+Shift+S`: toggle subtitle visibility

---

## Troubleshooting FAQ

| Symptom / Error | First Check | Next Step |
|---|---|---|
| Browser shows **서버 연결 끊김 (Disconnected)** or port `8000` fails to bind | Check whether another process uses port `8000` (`lsof -i :8000`) | Stop the conflicting process or start with `--port 8010` and update the Server URL in Extension Settings |
| Audio extraction fails (`ffmpeg not found`) | Run `ffmpeg -version` in your terminal | Install FFmpeg (`brew install ffmpeg` / `apt install ffmpeg`) and restart the server |
| `Ollama` unreachable or model missing | Run `ollama list` and verify `ollama serve` is running | Pull required models: `ollama pull translategemma:12b` and `ollama pull gemma4:12b` |
| `ModuleNotFoundError: No module named 'mlx_whisper'` or `'demucs'` | Verify you installed `requirements-ai.txt` inside the active virtualenv | Run `pip install -r backend/requirements-ai.txt` (not `requirements.txt`, which is core/cloud-only) |
| Cloud API mode refuses to start video transcription | Check `ALLOW_GCP_FREE_TRIAL_SPEECH` and credentials paths in `backend/.env` | Cloud STT is disabled by default for cost safety; enable explicitly only after verifying your GCP project/quota |
| Subtitles drift slightly out of sync | Check whether you have an ad-supported plan or trimmed intro | Use `Alt+Shift+Left/Right` (`±0.5s`) or the **싱크 조정 (Sync)** controls in the popup |

---

## Architecture

```text
Chrome Extension (MV3, Optional)         Local FastAPI Backend (:8000)
├─ popup.html / popup.js (Studio UI)     ├─ /video          Web Video Studio
├─ background.js + offscreen.js          ├─ /api/video      Local path / upload jobs
├─ content.js + video-state.js           ├─ /api/subtitles  Library, presets, SRT convert
├─ cc-sync.js + audio-sync.js            ├─ /api/recording  Chunked capture & recovery
└─ gdrive.js (optional sync)             └─ /api/live-translation
                                                │
                                                ▼
                                         Pipeline Engine
                                         Demucs → Whisper MLX / faster-whisper / Cloud STT
                                         → KO Review → TranslateGemma / Cloud NMT
                                         → JA Review → Quality Gate → KO/JA/Dual SRT
```

### Optional Google Drive Sync
No personal OAuth secrets or API keys are bundled in this repository.
- To enable Google Drive subtitle sync, create your own **Desktop OAuth Client** in Google Cloud Console and set `GDRIVE_CLIENT_CONFIG_JSON` in `backend/.env`.
- For read-only public folder lookup from the extension, configure a restricted Google Drive API key in `chrome.storage.local` (`gdriveApiKey`).

---

## Running Tests

Jimaku Studio ships with **1,290+ automated unit and browser-harness tests** verified on GitHub Actions CI.

```bash
# Backend tests (865+ tests)
cd backend
python3 -m pytest -q

# Chrome Extension tests (427+ tests, requires Node.js 20+)
cd extension
node --test
```

---

## Safety & Usage Notice

- **Local-First & Cost-Safe Defaults:** Paid cloud engines (`google_cloud_nmt`, `google_cloud_speech`, `opencode_go`) are strictly opt-in and never enabled silently.
- **Network Security:** Bind to `127.0.0.1` for local-only use; `ALLOW_REMOTE_WRITES=false` blocks remote write routes by default. Never expose port `8000` directly to the public internet.
- **Accessibility & Legal Compliance:** Jimaku Studio is designed for personal language learning, local media subtitling, and accessibility assistance on media you have rights to use. It does **not** bypass or decrypt DRM. Users are responsible for complying with copyright laws and the Terms of Service of any platform they use.

---

## Contributing & License

Contributions, bug reports, and ideas are welcome! See [CONTRIBUTING.md](CONTRIBUTING.md) and [SECURITY.md](SECURITY.md).

Released under the [MIT License](LICENSE).
