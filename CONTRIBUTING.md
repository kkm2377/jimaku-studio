# Contributing to Jimaku Studio

Thank you for your interest in contributing to **Jimaku Studio**!

## Development Setup

1. Fork the repository and create a feature branch from `main`.
2. Install backend core dependencies (or full AI dependencies on Apple Silicon):
   ```bash
   cd backend
   python3 -m venv .venv
   source .venv/bin/activate
   pip install -r requirements-core.txt pytest pytest-asyncio
   ```
3. Ensure **Node.js 20+** is installed for Chrome Extension tests.

## Running Tests

Always run both test suites before opening a Pull Request:

```bash
# Backend unit & API tests
cd backend && python3 -m pytest -q

# Chrome Extension unit & UI harness tests
cd extension && node --test
```

## Core Invariants to Preserve

- **Subtitle count & timeline alignment:** Source (KO) and translated (JA) subtitle counts must stay aligned; translation and review stages must preserve original timestamps.
- **No silent cloud billing:** Cloud engines (`google_cloud_nmt`, `google_cloud_speech`, OpenAI-compatible translation/review) must require explicit API mode.
- **Non-destructive file handling:** Never delete or silently overwrite users' original video, audio, or existing subtitle files.
- **Version consistency:** Whenever bumping the version, keep `VERSION`, `backend/app/main.py` (`app.version`), and `extension/manifest.json` (`version`) identical (`test_version_consistency.py` enforces this).
- **Regression tests first:** Bug fixes should include a regression test locking in the failure condition.
