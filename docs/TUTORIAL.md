# Jimaku Studio 3.1 Step-by-Step Tutorial (English)

This guide helps first-time users create and play their first subtitle file in **under 10 minutes**. Everything works in the Web Studio (`/video`) without needing a browser extension.

[한국어](TUTORIAL.ko.md) · [日本語](TUTORIAL.ja.md) · [README](../README.md)

## 1. Choose the Right Setup for Your PC

Starting in `Jimaku Studio 3.1`, `STT_ENGINE=auto` detects your operating system and selects the appropriate speech-recognition engine automatically.

| Environment | Auto-selected STT | Recommended Whisper model (`WHISPER_MODEL_SIZE`) | Local Translation & Review | Speed Note |
|---|---|---|---|---|
| **Mac (Apple Silicon, M1–M4)** | `mlx` (MLX Whisper) | `large-v3-turbo` (default) | Ollama `gemma4:12b` | Fastest and smoothest |
| **Windows / Linux (NVIDIA GPU)** | `local` (`faster-whisper`) | `large-v3-turbo` (default) | Ollama `gemma4:12b` | Fast (CUDA) |
| **Windows / Linux (CPU-only laptop)** | `local` (`faster-whisper`) | `medium` or `small` | Ollama `gemma4:12b` | Near real-time or slower |
| **Intel Mac** | `local` (`faster-whisper`) | `medium` or `small` | Ollama `gemma4:12b` | Depends on CPU |

> **Single local LLM by default**: Free local mode now uses `gemma4:12b` for both translation and optional review. If you prefer the dedicated translation model, set `OLLAMA_TRANSLATION_MODEL=translategemma:12b` in `backend/.env`.

## 2. Prerequisites

1. Install **Python 3.11** (or `uv`).
2. Install **FFmpeg** to extract audio from media files:
   - macOS: `brew install ffmpeg`
   - Windows (PowerShell): `winget install Gyan.FFmpeg`
3. For free local AI, install and start **[Ollama](https://ollama.com/download)**, then pull the default model once:

```bash
ollama pull gemma4:12b
```

## 3. Install and Start

### macOS / Linux

```bash
bash setup_jimaku.sh local
bash start_jimaku.sh
```

### Windows (PowerShell)

Open PowerShell in the repository folder and run:

```powershell
.\setup_jimaku.ps1 local
.\start_jimaku.ps1
```

Your browser will open `http://127.0.0.1:8000/video` automatically. Use `.\start_jimaku.ps1 -NoBrowser` if you prefer not to auto-open the browser.

> **API-only mode**: Pass `api` instead of `local` (`.\setup_jimaku.ps1 api` or `bash setup_jimaku.sh api`) and configure `backend/.env`. See [API Mode Guide](API_MODE.md).

## 4. Try a 10-Second Sample SRT

1. Open the collapsible **3-step onboarding guide** at the top of `/video` and check that your engines show **ready**.
   - If the Ollama model is missing, click **Copy command** next to `ollama pull gemma4:12b` and run it in your terminal.
2. Click the sample button to auto-load `hello.ko.srt` with **Korean → Japanese** selected.
3. Click **Start** to run the translation.
4. Download the generated `KO`, `JA`, or bilingual `KO + JA` `.srt` files from the output card.

## 5. Subtitle Your Own Video (MP4, MKV, etc.)

1. Switch the task to **Media → Subtitles**.
2. Drag and drop a video/audio file (or click **Choose File / Folder**).
3. Confirm the source and target languages, then click **Start**.
4. Track the 5 stages (**Receipt → STT → Translation → Quality Check → Export**) and download your SRT files when finished.

## 6. Play Your Subtitles

- **VLC / PotPlayer**: Drag the downloaded `.srt` file onto the playing video window.
- **Optional Chrome Viewer (`Jimaku Studio · SRT`)**:
  1. Open `chrome://extensions` and enable **Developer mode**.
  2. Click **Load unpacked** and select this repository's `extension/` folder.
  3. On a tab with a standard HTML video, click the extension icon and pick your `.srt` file to adjust sync (±0.5s), font size, and position.

## 7. Troubleshooting FAQ

### Q1. PowerShell says scripts are disabled (`ExecutionPolicy`).
Allow script execution for the current terminal session only:

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\setup_jimaku.ps1 local
```

### Q2. Transcription is slow on a CPU-only laptop.
Edit `backend/.env`, set `WHISPER_MODEL_SIZE=medium` (or `small`), and restart the server.

### Q3. Port `8000` is already in use.
Set `PORT=8001` (or another free port) in `backend/.env` and restart.

### Q4. The studio says Ollama is not running.
Launch the Ollama app (or run `ollama serve`), then click the refresh icon in the top-right corner of the Web Studio.

### Q5. Demucs vocal separation / Silero VAD checkboxes are disabled.
To keep default installs lightweight, heavy preprocessing libraries (`torch`, `torchaudio`, `demucs`) are optional starting in v3.1:

- macOS / Linux: `bash setup_jimaku.sh local --with-preprocess`
- Windows: `.\setup_jimaku.ps1 local -WithPreprocess`
