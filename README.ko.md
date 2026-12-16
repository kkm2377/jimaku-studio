# Jimaku Studio (字幕 스튜디오)

**한국어 영상과 스트리밍을 위한 로컬 우선 한·일 다국어 자막 스튜디오 — Apple Silicon MLX · Ollama · FastAPI · Chrome 확장(MV3)**

[English](README.md) · [한국어](README.ko.md) · [日本語](README.ja.md)

[![CI](https://github.com/kkm2377/jimaku-studio/actions/workflows/ci.yml/badge.svg)](https://github.com/kkm2377/jimaku-studio/actions/workflows/ci.yml)
![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)
![Version](https://img.shields.io/badge/Version-2.1.0-emerald.svg)

---

## 화면 미리보기

| 웹 영상 자막 스튜디오 (`/video`) | Chrome 확장 팝업 (`Jimaku STUDIO`) |
|---|---|
| ![웹 스튜디오 다크](docs/images/studio-dashboard-dark.png) | ![확장 팝업 다크](docs/images/popup-watch-dark.png) |

---

## 주요 기능

- **로컬 우선 무료 AI 파이프라인**: Apple Silicon에서 `mlx-whisper`(`large-v3-turbo`) · `htdemucs` 보컬 분리 · `Ollama`(`translategemma:12b`, `gemma4:12b`)로 클라우드 과금 없이 고품질 한·일 자막과 동시 자막을 생성합니다. 필요 시 Google Cloud Translation / Speech-to-Text V2, OpenCode Go를 선택적으로 연동할 수 있습니다.
- **자막 품질 게이트 & 정밀 싱크 보정**: 반복 환각·초반 유령 자막을 차단하고, 광고 구간(CSAI/SSAI)·한국어 CC 기준점·오디오 교차상관 싱크 보정으로 타임라인 틀어짐을 자동으로 맞춥니다.
- **웹 자막 스튜디오 (`/video`)**: 로컬 영상 경로 자동 탐색(업로드 없이 영상 폴더 옆에 자막 배치), 동명 파일 후보 선택, 작품 프리셋, 실시간 5단계 모니터, 트랙별 상태 칩, 필터링 가능한 실시간 로그 콘솔을 제공합니다.
- **Chrome 확장 프로그램 (`extension/`)**: 내장 자막 실시간 번역, 장시간 안정 탭 오디오 녹음(자동 회차 분리·중단 복구), 단축키 싱크 조절(`Alt+Shift+Left/Right/0/S`), 자막 표시 미리보기, 외부 SRT 한·일 동시 자막 변환을 지원합니다.
- **안전 설계**: 유료 엔진 자동 전환·무단 과금 금지, 기존 원본 영상/동명 자막 덮어쓰기 방지, 기본 원격 쓰기 차단(`ALLOW_REMOTE_WRITES=false`).

---

## 빠른 시작

### 1. 경량 / 클라우드 전용 설치 (로컬 AI 모델 미다운로드)
```bash
git clone https://github.com/kkm2377/jimaku-studio.git
cd jimaku-studio
./setup_no_ai.sh
cp backend/.env.example backend/.env
./start_jimaku.sh
```

### 2. Apple Silicon 로컬 AI 설치 (Whisper MLX + Ollama)
```bash
git clone https://github.com/kkm2377/jimaku-studio.git
cd jimaku-studio/backend
python3 -m venv venv && source venv/bin/activate
pip install -r requirements-ai.txt
cp .env.ai.example .env

ollama pull translategemma:12b
ollama pull gemma4:12b

uvicorn app.main:app --host 127.0.0.1 --port 8000
```

서버 실행 후 **`http://localhost:8000/video`** 에서 웹 스튜디오를 열 수 있습니다.

### 3. Chrome 확장 로드
1. Chrome에서 `chrome://extensions` 접속 → **개발자 모드** 활성화
2. **압축해제된 확장 프로그램을 로드합니다** 클릭 → `extension/` 폴더 선택

### 4. 테스트 실행
```bash
# 백엔드 테스트
cd backend && python3 -m pytest -q

# 확장 프로그램 테스트 (Node.js 20+)
cd extension && node --test
```

---

## 안내 및 라이선스

- 이 저장소에는 개인 API 키나 OAuth 자격 증명이 포함되어 있지 않습니다. Google Drive 동기화가 필요하면 본인의 Google Cloud OAuth Desktop JSON을 `backend/.env`의 `GDRIVE_CLIENT_CONFIG_JSON`에 설정하세요.
- 본 도구는 개인 학습·로컬 미디어 자막화·접근성 보조를 목적으로 하며 DRM 우회나 저작물 무단 재배포를 지원하지 않습니다. 각 플랫폼의 이용약관 준수는 사용자 책임입니다.
- 라이선스: [MIT License](LICENSE)
