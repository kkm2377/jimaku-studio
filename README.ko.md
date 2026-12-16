# Jimaku Studio (字幕 스튜디오)

**한국어 영상과 보유 미디어를 위한 로컬 우선 한·일 다국어 자막 스튜디오 — Apple Silicon MLX · Ollama · FastAPI · 선택형 Chrome 확장**

*Chrome 확장 없이도 바로 시작할 수 있습니다. 웹 스튜디오(`/video`)에 로컬 영상 파일을 끌어다 놓으면 첫 일본어/한·일 동시 `.srt` 자막을 바로 만들 수 있습니다.*

[English](README.md) · [한국어](README.ko.md) · [日本語](README.ja.md)

[![CI](https://github.com/kkm2377/jimaku-studio/actions/workflows/ci.yml/badge.svg)](https://github.com/kkm2377/jimaku-studio/actions/workflows/ci.yml)
![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)
![Version](https://img.shields.io/badge/Version-2.1.1-emerald.svg)

---

## 화면 미리보기

| 웹 영상 자막 스튜디오 (`/video`) | Chrome 확장 팝업 (`Jimaku STUDIO`) |
|---|---|
| ![웹 스튜디오 다크](docs/images/studio-dashboard-dark.png) | ![확장 팝업 다크](docs/images/popup-watch-dark.png) |

---

## 내 모드 고르기 (2가지 실행 방식)

Jimaku Studio는 목적에 따라 두 가지 모드를 지원합니다. **로컬 모드가 실패해도 유료 API로 자동 전환되지 않습니다.**

| 모드 | 추천 대상 | 지원 OS | 로컬 모델 다운로드 | API 과금 |
|---|---|---|---|---|
| **1. 무료 로컬 AI 모드** | API 과금 없이 내 컴퓨터에서 무료·비공개로 자막 생성 | Apple Silicon Mac (`mlx-whisper` + `Ollama`), Linux/Windows (`STT_ENGINE=local` `faster-whisper` + `Ollama`) | 필요 (Whisper + Ollama 모델 약 10~20GB) | **0원 (API 키 불필요)** |
| **2. 클라우드 API 모드** | 무거운 로컬 AI 모델 설치 없이 가볍게 실행 | macOS / Linux / Windows (Python 3.10+) | 불필요 | 본인의 Google Cloud 프로젝트·무료 한도 정책 적용 |

---

## 빠른 시작

### 사전 준비
- **Python 3.11+** (클라우드 모드는 3.10+ 지원, Apple Silicon MLX는 3.11+ 권장)
- **FFmpeg** (macOS: `brew install ffmpeg` / Ubuntu: `apt install ffmpeg`)
- *(무료 로컬 AI 모드)* **[Ollama](https://ollama.com)** 실행 중 (`ollama serve`)
- *(선택)* **Chrome** (웹 플레이어 자막 오버레이·실시간 번역을 쓸 때만 필요)

### 방법 1 — 무료 로컬 AI 모드 (API 과금 0원)

```bash
git clone https://github.com/kkm2377/jimaku-studio.git
cd jimaku-studio/backend
python3 -m venv venv
source venv/bin/activate
pip install -r requirements-ai.txt
cp .env.ai.example .env

# 로컬 번역·교정 모델 다운로드
ollama pull translategemma:12b
ollama pull gemma4:12b

# 로컬 전용(127.0.0.1) 백엔드 실행
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

> **Linux / Windows 사용자**: `backend/.env`에서 `STT_ENGINE=local`로 바꾸면 Apple Silicon 전용 `mlx-whisper` 대신 `faster-whisper`로 실행됩니다.

### 방법 2 — 경량 클라우드 API 모드 (로컬 AI 모델 미다운로드)

```bash
git clone https://github.com/kkm2377/jimaku-studio.git
cd jimaku-studio
./setup_no_ai.sh
```

`setup_no_ai.sh`는 `backend/.env`가 없을 때만 `.env.example`을 복사하므로 기존 설정을 덮어쓰지 않습니다. `backend/.env`에 본인의 Google Cloud Translation / Speech-to-Text V2 인증 정보를 설정한 뒤 실행하세요:

```bash
./start_jimaku.sh
```

**설치 완료 확인**: 브라우저에서 **`http://127.0.0.1:8000/video`** 를 열었을 때 우측 상단에 **서버 연결됨**이 표시되고 **처리 설정**에 선택한 엔진이 보이면 준비 완료입니다.

---

## 단계별 사용법 (3가지 핵심 워크플로)

### 1. 로컬 영상 파일 → 일본어 / 한·일 동시 SRT 만들기 (확장 불필요)
1. **`http://127.0.0.1:8000/video`** 접속
2. **영상 가져오기** 영역에 영상 파일(`MP4`, `MKV`, `WebM`, `MOV`, `M4V`)을 끌어다 놓거나 로컬 경로를 입력합니다.
   - 같은 PC의 로컬 경로가 매칭되면 대용량 업로드를 생략하고 원본 영상 폴더 옆에 자막을 바로 배치합니다(기존 동명 파일은 덮어쓰지 않음).
3. 영상 언어(`한국어`), 번역할 언어(`일본어`), 필요 시 **동시 자막** 토글을 선택합니다.
4. **자막 만들기 시작** 클릭 → 우측 5단계 모니터(`접수 → 소리 추출 → 음성 인식 → 번역 → 내보내기`)에서 실시간 진행률을 확인하고 완성된 `.srt`를 내려받습니다.

### 2. 기존 한국어 `.srt` → 타임코드 그대로 일본어 / 동시 `.srt` 변환
1. Chrome 확장 팝업 → **자막 보관함** 탭 → **SRT 변환** 섹션 열기
2. 한국어 `.srt` 파일을 올리면 기존 번호와 타임코드를 그대로 유지한 채 일본어/동시 자막을 생성해 바로 다운로드할 수 있습니다.

### 3. 선택형 Chrome 확장 (자막 오버레이 & 단축키 싱크 조절)
1. [GitHub Releases](https://github.com/kkm2377/jimaku-studio/releases)에서 `jimaku-studio-extension-v2.1.1.zip`을 내려받아 압축을 풉니다(또는 클론한 `extension/` 폴더 사용).
2. `chrome://extensions` → **개발자 모드** ON → **압축해제된 확장 프로그램을 로드합니다** → 폴더 선택.
3. 팝업 **설정** 탭에서 서버 URL(`http://127.0.0.1:8000`)을 확인하고 **연결 테스트**를 누릅니다.
4. 자막 표시 중 단축키로 즉시 싱크를 맞출 수 있습니다:
   - `Alt+Shift+Right` / `Left`: 자막 `±0.5초` 이동
   - `Alt+Shift+0`: 싱크 초기화 / `Alt+Shift+S`: 자막 숨기기·보이기

---

## 자주 막히는 문제 해결 (FAQ)

| 증상 / 오류 | 먼저 확인할 것 | 해결 방법 |
|---|---|---|
| **서버 연결 끊김** 또는 `8000` 포트 충돌 | `lsof -i :8000`으로 기존 프로세스 확인 | 충돌 프로세스 종료 또는 `--port 8010`으로 실행 후 확장 설정의 서버 URL 변경 |
| `ffmpeg not found` 오류 | 터미널에서 `ffmpeg -version` 실행 | `brew install ffmpeg` (또는 `apt install ffmpeg`) 설치 후 서버 재시작 |
| `Ollama` 연결 실패 또는 모델 없음 | `ollama list` 및 `ollama serve` 실행 여부 확인 | `ollama pull translategemma:12b`, `ollama pull gemma4:12b` 실행 |
| `No module named 'mlx_whisper'` / `'demucs'` | `requirements.txt`가 아닌 `requirements-ai.txt` 설치 여부 확인 | 가상환경 안에서 `pip install -r backend/requirements-ai.txt` 재실행 |
| 클라우드 모드에서 영상 음성 인식 거부 | `backend/.env`의 `ALLOW_GCP_FREE_TRIAL_SPEECH` 확인 | 무단 과금 방지를 위해 기본값 `false`입니다. 본인 GCP 한도를 확인한 뒤 켜세요 |
| 자막 싱크가 약간 어긋남 | 광고·인트로 길이 차이 확인 | 단축키 `Alt+Shift+Left/Right` 또는 팝업의 **싱크 조정** 사용 |

---

## 테스트 실행 및 라이선스

```bash
# 백엔드 테스트 (865+건)
cd backend && python3 -m pytest -q

# 확장 프로그램 테스트 (427+건, Node.js 20+)
cd extension && node --test
```

- 이 저장소에는 개인 API 키나 OAuth 자격 증명이 포함되어 있지 않습니다. Google Drive 동기화가 필요하면 본인의 Desktop OAuth JSON을 `backend/.env`의 `GDRIVE_CLIENT_CONFIG_JSON`에 설정하세요.
- 본 도구는 사용자가 사용 권한을 가진 영상·자막의 개인 학습 및 접근성 보조를 목적으로 하며, DRM 우회를 지원하지 않습니다.
- 라이선스: [MIT License](LICENSE)
