# Jimaku Studio 3.1

**Turn a video or audio file into timed subtitles, or translate an existing SRT without changing its timing.** Korean → Japanese is the main workflow. The web studio works without a browser extension.

[Step-by-step Tutorial](docs/TUTORIAL.md) · [한국어](README.ko.md) · [日本語](README.ja.md) · [Changes](CHANGELOG.md)

![Jimaku Studio 3.0 Web Studio](docs/images/studio-dark.png)

<details>
<summary>More screenshots (Light mode · SRT translation · Minimal Chrome SRT viewer)</summary>

| Light Mode | Existing SRT Translation | Optional Chrome Viewer (`activeTab`) |
|---|---|---|
| ![Light mode](docs/images/studio-light.png) | ![SRT translation](docs/images/studio-srt-dark.png) | ![Chrome SRT viewer](docs/images/extension-popup-dark.png) |

</details>

## Choose one mode

| | Free local AI (default) | API mode (explicit opt-in) |
|---|---|---|
| Speech to subtitles | `STT_ENGINE=auto`: MLX Whisper on Apple Silicon, `faster-whisper` on Windows/Linux/Intel Mac | Google Cloud Speech-to-Text V2, a deliberately enabled local Whisper engine, or no speech engine for SRT-only work |
| Translation | Single Ollama model `gemma4:12b` for translation and optional review (`translategemma:12b` optional) | OpenAI-compatible chat API or Google Cloud Translation NMT; optional compatible chat review for Korean → Japanese |
| Data and costs | Source and text stay on your machine; no API charges. First model downloads need time, space and internet. | Chosen services receive speech audio and/or subtitle text as required and may charge. No fallback from local processing. |

## Quick start

Use Python 3.11 (or install uv) and a media pipeline with FFmpeg support. Use files you have permission to process.

**Local (macOS / Linux / Windows)**

1. Install [Ollama](https://ollama.com/download), open it (or run `ollama serve`), and run `ollama pull gemma4:12b`.
2. From the repository root (add `--with-preprocess` / `-WithPreprocess` only if you need optional Demucs/VAD):
   - macOS / Linux: `bash setup_jimaku.sh local` then `bash start_jimaku.sh`
   - Windows (PowerShell): `.\setup_jimaku.ps1 local` then `.\start_jimaku.ps1`
3. Open [the web studio](http://127.0.0.1:8000/video) and try the built-in **3-step guide** with the 10-second sample SRT. Full walkthrough: [English Tutorial](docs/TUTORIAL.md).

**API mode**

1. Run `bash setup_jimaku.sh api`. Open `backend/.env` in a local editor and explicitly set the mode before starting. Setup never overwrites an existing file.
2. For text translation/review set `JIMAKU_MODE=api`, `TRANSLATION_ENGINE=openai`, `OPENAI_API_BASE_URL`, `OPENAI_API_KEY` and `OPENAI_MODEL`. Start with `STT_ENGINE=none` for SRT-only work.
3. To generate subtitles from media, enable Google Cloud V2 speech or an installed local Whisper engine. A chat model cannot create timed subtitles from audio in this app.
4. Start with `bash start_jimaku.sh`, then open [the web studio](http://127.0.0.1:8000/video).

[Provider settings, Google Cloud and troubleshooting](docs/API_MODE.md)

## Your first subtitle

1. **Existing SRT → translation:** use [the short example](examples/hello.ko.srt) or your own UTF-8 SRT. Select source/target languages, start, then download the original-language, translated or bilingual result. The cue timestamps stay the same.
2. **Media → subtitles:** choose a video/audio file or select a folder for its supported files. Keep the tab open while folder files are being submitted. Choose languages and start. Watch the progress from receipt through speech recognition, translation and export. Download the available results from the job card. Input files are not overwritten.
3. **Optional viewer:** open `chrome://extensions`, enable Developer mode, and load the `extension/` folder. Click its icon on a tab with a standard top-level HTML video and select your SRT, including one downloaded from Jimaku Studio. Use visibility, ±0.5-second sync, reset, font size and position controls. The viewer needs no backend connection. Embedded players in separate frames and protected/browser-internal surfaces are outside its support scope. [Chrome activeTab permission](https://developer.chrome.com/docs/extensions/develop/concepts/activeTab)

   **Recent watches (off by default):** Turn on `이 기기에 기록` to keep the last five SRT-assisted watches on this device. About 30 seconds of actual foreground viewing qualifies a video; merely opening, seeking or recording a file does not. The filename, page address, elapsed/total time and small subtitle files are saved locally in the extension. Click a row to reopen it in the **same tab**; an unfinished video is sought to the saved position without requesting playback. For a different site you may need to click the extension again on arrival (Chrome’s temporary tab permission). Shared pages with multiple videos, ambiguous or sensitive URLs, and videos whose length has changed cannot be automatically restored. Reselect a large SRT if it was not cached. Turn the switch off to delete the history.

## Upgrading from 2.1.1

Use a fresh checkout when possible. Back up your local settings and existing SRT files. Create a v3 settings file from the matching example or update your own values; the old mode flags no longer select an engine. Browser recording, service-specific extraction/translation, vendor credit tooling and Drive integration are gone. To use the previous workflows, keep [v2.1.1](https://github.com/kkm2377/jimaku-studio/releases/tag/v2.1.1) in a **separate checkout**. No legacy account credentials or archive are imported by v3.

## Test

    cd backend && python -m pytest -q
    cd ../extension && node --test

Tests use synthetic inputs and provider mocks. Native Apple Silicon model accuracy/performance and actual paid-provider quotas require local testing. MIT licensed.
