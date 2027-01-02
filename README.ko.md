# Jimaku Studio 3.1

**내 영상·음성에서 타임스탬프가 있는 자막을 만들거나, 기존 자막의 시간을 그대로 두고 번역하세요.** 한국어 → 일본어를 중심으로 설계했고, Chrome 확장 없이 웹 스튜디오만으로 작업할 수 있습니다.

[튜토리얼 (처음 시작하기)](docs/TUTORIAL.ko.md) · [English](README.md) · [日本語](README.ja.md) · [변경 이력](CHANGELOG.md)

![Jimaku Studio 3.0 웹 스튜디오](docs/images/studio-dark.png)

<details>
<summary>더 많은 화면 보기 (라이트 모드 · 기존 SRT 번역 · 초경량 Chrome SRT 뷰어)</summary>

| 라이트 모드 | 기존 SRT 번역 | 선택형 Chrome 뷰어 (`activeTab`) |
|---|---|---|
| ![라이트 모드](docs/images/studio-light.png) | ![SRT 번역](docs/images/studio-srt-dark.png) | ![Chrome SRT 뷰어](docs/images/extension-popup-dark.png) |

</details>

## 두 모드 중 고르기

| | 무료 로컬 AI (기본값) | API 모드 (직접 선택) |
|---|---|---|
| 음성 인식 | `STT_ENGINE=auto`: Apple Silicon은 MLX Whisper, Windows/Linux/Intel Mac은 `faster-whisper` 자동 선택 | Google Cloud Speech-to-Text V2 또는 설치한 로컬 Whisper. SRT 전용이면 STT 없음 |
| 번역·교정 | Ollama `gemma4:12b` 1개로 번역·선택적 교정 통합 (원하면 `translategemma:12b` 지정 가능) | OpenAI 호환 채팅 또는 Google Cloud NMT 번역 + 선택적 호환 채팅 교정(한국어→일본어) |
| 데이터·비용 | 처리 중 원본과 자막은 기기 안에 남고 API 요금은 없습니다. 최초 모델 다운로드는 별도입니다. | 설정에 따라 음성 또는 자막 텍스트가 선택한 사업자에게 전송되며 과금될 수 있습니다. 로컬 실패로 몰래 전환하지 않습니다. |

## 설치

Python 3.11 또는 uv를 준비하세요. 처리할 권한이 있는 파일만 사용하세요.

**무료 로컬 (macOS / Linux / Windows)**

1. [Ollama](https://ollama.com/download)를 설치한 뒤 켭니다. 터미널에서 `ollama pull gemma4:12b` 한 번만 실행하면 번역과 교정을 모두 쓸 수 있습니다.
2. 저장소 루트에서 실행합니다. (선택형 Demucs/VAD 전처리가 필요할 때만 `--with-preprocess` / `-WithPreprocess`를 붙이세요.)
   - macOS / Linux: `bash setup_jimaku.sh local` → `bash start_jimaku.sh`
   - Windows (PowerShell): `.\setup_jimaku.ps1 local` → `.\start_jimaku.ps1`
3. [웹 스튜디오](http://127.0.0.1:8000/video)의 **3단계 시작 가이드**에서 **샘플 SRT로 10초 체험하기**를 눌러 보세요. 자세한 단계별 안내는 [한국어 튜토리얼](docs/TUTORIAL.ko.md)에 있습니다.

**API 모드**

1. `bash setup_jimaku.sh api`를 실행한 뒤 `backend/.env`에서 `JIMAKU_MODE=api`와 사용할 엔진을 확인하세요. 두 설치 스크립트 모두 기존 설정을 덮어쓰지 않습니다.
2. OpenAI 호환 번역은 `TRANSLATION_ENGINE=openai`, `OPENAI_API_BASE_URL`, `OPENAI_API_KEY`, `OPENAI_MODEL`을 설정하세요. SRT부터 해볼 때는 `STT_ENGINE=none`으로 충분합니다.
3. 영상·음성은 Google Cloud STT V2 또는 설치한 로컬 Whisper가 별도로 필요합니다. **채팅 API만으로는 타임스탬프 자막을 추출할 수 없어요.**
4. `bash start_jimaku.sh` 실행 후 [웹 스튜디오](http://127.0.0.1:8000/video)를 엽니다. [공급자 설정/Google Cloud/문제 해결](docs/API_MODE.md)

## 첫 자막 만들기

1. **기존 SRT 번역:** [짧은 한국어 예제](examples/hello.ko.srt)나 본인의 UTF-8 SRT를 선택 → 원문·대상 언어 선택 → 시작 → 결과 다운로드. 큐의 시간은 유지됩니다.
2. **영상·음성에서 자막 만들기:** 파일 또는 폴더를 선택하고 언어를 정합니다. 폴더의 파일이 차례로 접수되는 동안 탭을 열어 두세요. 접수부터 음성 인식·번역·내보내기 진행을 보고, 작업 카드에서 원문 / 번역 / 이중언어 자막을 받습니다. 원본은 덮어쓰지 않습니다.
3. **선택형 Chrome 뷰어:** `chrome://extensions` → 개발자 모드 → 압축 해제된 확장 로드 → `extension/` 선택. 표준 HTML 영상이 있는 탭에서 확장 아이콘을 누르고 내려받은 SRT를 고릅니다. 표시, 싱크 ±0.5초/초기화, 글자 크기·위치를 조절할 수 있습니다. 확장은 서버와 연결하지 않으며, iframe의 영상이나 브라우저 내부 화면은 지원하지 않습니다.

   **최근 본 영상:** `이 기기에 기록`을 켜면 실제 자막 시청 약 30초가 지난 영상 5개의 파일명·페이지 주소·재생 위치·길이·작은 SRT가 이 기기에만 저장됩니다. 단순 클릭이나 탐색은 순위를 바꾸지 않습니다. 회차를 누르면 **현재 탭에서** 열리며 미완료 영상만 이전 위치로 이동합니다. 직접 재생을 시작하지 않습니다. 다른 사이트로 넘어간 경우 확장 아이콘을 다시 눌러 접근을 허용하세요. 영상이 여러 개이거나 URL·길이를 확인할 수 없으면 자동 복원하지 않습니다. 큰 자막은 다시 선택해야 할 수 있습니다. 끄면 기록이 삭제됩니다.

## 업그레이드

기존 설정과 결과물을 백업하고 가급적 새 폴더에서 v3를 시작하세요. 예전 모드 플래그로는 v3 엔진을 지정할 수 없습니다. 탭 녹음, OTT 전용 처리, 업체별 크레딧 도구, Drive 연동은 빠졌습니다. 해당 워크플로가 필요하면 [v2.1.1 태그](https://github.com/kkm2377/jimaku-studio/releases/tag/v2.1.1)를 별도 폴더에서 유지하세요. LAN 접속이 필요하면 신뢰하는 네트워크에서만 명시적으로 바인딩하세요.

검증: `cd backend && python -m pytest -q`, 별도 터미널에서 `cd extension && node --test`. 테스트는 모의 엔진을 사용합니다. Apple Silicon 실제 모델 실행과 유료 공급자 쿼터는 설치 환경에서 확인하세요.
