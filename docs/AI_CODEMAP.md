# Jimaku Studio v3 code map

- **Launch:** `setup_jimaku.sh` installs the selected dependency set without overwriting settings; `start_jimaku.sh` runs the foreground server with a loopback default.
- **Web:** `backend/app/main.py` serves the `/video` template and scoped studio API. The browser selects files and reads progress and validated file results from the local server. The optional viewer does not call this API.
- **Model layer:** `backend/app/services/stt/` converts speech to timed cues; `translation/` changes cue text; `review/` handles optional Korean→Japanese review separately. Review/translation must never silently fall back to another provider.
- **Checkpoints:** preserve reference cue count/timing, use atomic persistence, and do not overwrite original media or subtitles. A completed stage is a combination of valid artifacts and its checkpoint, not the existence of a filename alone.
- **Extension:** user-opened popup in `extension/`; local UTF-8 SRT text stays in the active tab; no host-level privileges or external I/O.
- **Regressions:** test native dependencies through boundary mocks on unsupported systems. Keep version declarations aligned across `VERSION`, `backend/app/main.py`, and `extension/manifest.json`.
