# API mode configuration

Start with the API setup: `bash setup_jimaku.sh api`. Keep your keys in `backend/.env`, never in the browser extension or the repository. Restart the server after changing settings.

## Translate an existing SRT first

    JIMAKU_MODE=api
    STT_ENGINE=none
    TRANSLATION_ENGINE=openai
    OPENAI_API_BASE_URL=https://api.openai.com/v1
    OPENAI_API_KEY=
    OPENAI_MODEL=
    # Optional: sent only when explicitly set (e.g. low)
    OPENAI_REASONING_EFFORT=

Fill in your provider's API key and an exact model ID supporting text Chat Completions. Use the **base URL only**, not the final `/chat/completions` route. An OpenAI-compatible API is a translation/review connection here, not a timed speech-recognition engine. Remote providers require HTTPS. A local LM Studio listener may use HTTP on loopback and can omit the key when its own server allows unauthenticated requests. Keep LM Studio local as well.

| Service | Example base URL |
|---|---|
| [OpenAI](https://platform.openai.com/docs/api-reference/chat/create) | `https://api.openai.com/v1` |
| [OpenRouter](https://openrouter.ai/support/) | `https://openrouter.ai/api/v1` |
| [Together](https://docs.together.ai/docs/inference/openai-compatibility) | `https://api.together.ai/v1` |
| [Groq](https://console.groq.com/docs/openai) | `https://api.groq.com/openai/v1` |
| [LM Studio](https://lmstudio.ai/docs/developer/openai-compat) | `http://127.0.0.1:1234/v1` |
| [muse-inference (Muse Glimmer 1.5)](https://github.com/meta-models/muse-inference) | `http://127.0.0.1:8088/v1` (set `OPENAI_REASONING_EFFORT=low`) |

Model IDs, billing, limits and JSON-like response quality depend on your account and model. These examples describe the provider interfaces, not live end-to-end certification. Each job that uses a remote provider may incur charges. For optional Korean→Japanese review via the same API, select the OpenAI-compatible translation engine and enable the optional review in the studio after confirming cost. NMT jobs do not use an automatic review fallback.

## Add timed speech recognition or Google Cloud NMT

- **Speech-to-Text V2:** enable the API in your Google Cloud project and configure credentials with the necessary permissions. Set `STT_ENGINE=google_cloud_speech`, `GOOGLE_CLOUD_SPEECH_PROJECT`, and `GOOGLE_CLOUD_SPEECH_CREDENTIALS` (a local credentials file where required). This sends audio for speech recognition. [Google Cloud STT documentation](https://docs.cloud.google.com/speech-to-text/docs/overview).
- **Google Cloud Translation NMT:** set `TRANSLATION_ENGINE=google_cloud_nmt`, `GOOGLE_CLOUD_TRANSLATION_PROJECT`, and `GOOGLE_CLOUD_TRANSLATION_CREDENTIALS`. Enable the Translation API in that project. Audio is not sent to NMT. [Google Cloud Translation documentation](https://cloud.google.com/translate/docs/overview).
- **Hybrid:** install the local AI environment with `bash setup_jimaku.sh local`, keep `JIMAKU_MODE=api` in the existing configuration, and explicitly select `STT_ENGINE=mlx` on Apple Silicon or `STT_ENGINE=local` for faster-whisper. Transcription runs on the machine; translation text still goes to the selected API.

## Troubleshooting

- **Studio does not open:** check the terminal output and whether port 8000 is occupied. The default is `127.0.0.1`; change `PORT` if another program uses it.
- **Ollama not ready:** start Ollama and check `ollama list`; pull the configured translation model. The optional review model is separate.
- **Only SRT translation allowed:** STT is disabled or not configured. Use a valid STT engine or switch to the SRT task rather than using a chat model for audio.
- **Provider error:** verify endpoint, exact model ID, credential, quota and enabled APIs. Do not publish credentials, local paths, customer subtitles or raw provider log bodies.
- **Model download/FFmpeg:** a cold local installation may need internet and disk space for the Whisper model. If media extraction fails, check FFmpeg availability in the runtime environment and whether the input is playable. Demucs and Silero VAD are optional quality paths, not needed to translate an existing SRT.
- **LAN:** the supported default is loopback. An explicit `HOST=0.0.0.0` (or a specific LAN address) makes the server listen beyond loopback. Only consider it on a trusted, firewalled network. Do not expose a development server to the internet or enable remote writes.

## Terminology presets

The studio reads optional terminology presets from `backend/data/presets.json`. Make a UTF-8 JSON object whose keys are preset names and whose values are comma-separated `source=translation` pairs, for example:

    {"기본":"안녕하세요=こんにちは, 감사합니다=ありがとうございます"}

The local file is ignored by Git. Restart or reload the studio after editing it. Names are optional and you can use a one-off glossary in the job instead.
