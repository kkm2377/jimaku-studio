# Jimaku Studio 3.1 따라 하기 튜토리얼 (한국어)

처음 설치하는 분도 **10분 안에** 첫 자막을 만들고 재생할 수 있도록 단계별로 정리했습니다. Chrome 확장 없이 웹 스튜디오(`/video`)만으로 모든 작업을 할 수 있습니다.

[English](TUTORIAL.md) · [日本語](TUTORIAL.ja.md) · [README](../README.ko.md)

## 1. 내 컴퓨터에 맞는 설정 확인

`Jimaku Studio 3.1`은 `STT_ENGINE=auto`가 기본값이므로 운영체제를 자동으로 감지해 알맞은 음성 인식 엔진을 고릅니다.

| 환경 | 자동 선택되는 STT | 권장 Whisper 모델 (`WHISPER_MODEL_SIZE`) | 번역·교정 (무료 로컬) | 체감 속도 참고 |
|---|---|---|---|---|
| **Mac (Apple Silicon, M1~M4)** | `mlx` (MLX Whisper) | `large-v3-turbo` (기본값) | Ollama `gemma4:12b` | 가장 빠르고 쾌적 |
| **Windows / Linux (NVIDIA GPU)** | `local` (`faster-whisper`) | `large-v3-turbo` (기본값) | Ollama `gemma4:12b` | 빠름 (CUDA 활용) |
| **Windows / Linux (CPU 전용 노트북)** | `local` (`faster-whisper`) | `medium` 또는 `small` 권장 | Ollama `gemma4:12b` | 영상 길이와 비슷하거나 조금 느릴 수 있음 |
| **Intel Mac** | `local` (`faster-whisper`) | `medium` 또는 `small` 권장 | Ollama `gemma4:12b` | CPU 성능에 따라 다름 |

> **모델 1개로 단순화**: 무료 로컬 AI 모드에서는 번역과 교정 모두 `gemma4:12b` 하나만 받으면 됩니다. 기존처럼 번역 전용 모델을 따로 받고 싶다면 `backend/.env`에서 `OLLAMA_TRANSLATION_MODEL=translategemma:12b`로 바꿀 수 있습니다.

## 2. 사전 준비 (공통)

1. **Python 3.11** (또는 `uv`)을 설치합니다.
2. **FFmpeg**가 설치되어 있어야 영상/음성 파일에서 오디오를 추출할 수 있습니다.
   - macOS: `brew install ffmpeg`
   - Windows (PowerShell): `winget install Gyan.FFmpeg`
3. 무료 로컬 AI를 쓸 경우 **[Ollama](https://ollama.com/download)**를 설치하고 실행한 뒤, 터미널에서 아래 한 줄을 입력합니다.

```bash
ollama pull gemma4:12b
```

## 3. 설치 및 실행

### macOS / Linux (터미널)

```bash
bash setup_jimaku.sh local
bash start_jimaku.sh
```

### Windows (PowerShell)

저장소 폴더에서 PowerShell을 열고 아래 두 줄을 차례로 실행하세요.

```powershell
.\setup_jimaku.ps1 local
.\start_jimaku.ps1
```

실행되면 브라우저가 자동으로 `http://127.0.0.1:8000/video`를 엽니다. (브라우저를 자동으로 열지 않으려면 `.\start_jimaku.ps1 -NoBrowser`)

> **API 모드만 쓰고 싶다면**: `local` 대신 `api`를 넣어 설치(`.\setup_jimaku.ps1 api` 또는 `bash setup_jimaku.sh api`)하고 `backend/.env`를 편집하세요. 자세한 내용은 [API 모드 안내](API_MODE.md)를 참고하세요.

## 4. 10초 만에 샘플 SRT로 첫 자막 체험하기

1. 웹 스튜디오 상단의 **`처음 오셨나요? 3단계 시작 가이드`**에서 엔진 상태가 **준비됨**인지 확인합니다.
   - Ollama 모델이 아직 없다면 화면에 표시되는 `ollama pull gemma4:12b` 명령어의 **명령어 복사** 버튼을 눌러 터미널에서 실행하세요.
2. **샘플 SRT로 10초 체험하기** 버튼을 누릅니다. 짧은 한국어 예제(`hello.ko.srt`)와 **한국어 → 일본어** 설정이 자동으로 채워집니다.
3. **SRT 번역 시작** 버튼을 누릅니다.
4. 완료되면 오른쪽 **자막 파일** 카드에서 `KO`, `JA`, `KO + JA` 버튼으로 결과 `.srt`를 내려받습니다.

## 5. 실제 영상(MP4 등)에서 자막 만들기

1. 상단 작업 종류에서 **영상·음성 → 자막**을 선택합니다.
2. 영상 파일(MP4, MKV, MOV 등)이나 음성 파일(MP3, WAV 등)을 끌어놓거나 **파일 선택 / 폴더 선택**으로 고릅니다.
3. 원본 언어와 번역 언어를 확인하고 **자막 만들기 시작**을 누릅니다.
4. **접수 → 음성 인식 → 번역 → 품질 검사 → 내보내기** 5단계가 진행되며, 끝나면 원문·번역·이중언어 SRT를 내려받을 수 있습니다.

## 6. 완성된 자막 재생하는 방법

- **VLC / PotPlayer (로컬 파일)**: 영상 재생 중 내려받은 `.srt` 파일을 플레이어 창에 그대로 끌어다 놓으면 바로 표시됩니다.
- **Chrome 확장 (`Jimaku Studio · SRT`)**: 웹 브라우저의 HTML 동영상 위에 올리고 싶을 때 사용합니다.
  1. Chrome 주소창에 `chrome://extensions` 입력 → 오른쪽 위 **개발자 모드** 켜기.
  2. **압축 해제된 확장 프로그램을 로드합니다** → 이 저장소의 `extension/` 폴더 선택.
  3. 동영상이 있는 탭에서 확장 아이콘을 누르고 내려받은 `.srt` 파일을 선택하세요. 싱크(±0.5초), 글자 크기, 위치를 조절할 수 있습니다.

## 7. 자주 묻는 질문 (FAQ)

### Q1. Windows에서 `이 시스템에서 스크립트를 실행할 수 없으므로...` 오류가 납니다.
PowerShell 기본 실행 정책 때문입니다. 아래 명령으로 **현재 PowerShell 창에만** 허용하거나, 현재 사용자 범위로 한 번 설정하세요.

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\setup_jimaku.ps1 local
```

### Q2. CPU 전용 노트북에서 영상 자막 생성이 너무 느립니다.
`backend/.env`를 열어 `WHISPER_MODEL_SIZE=medium` 또는 `small`로 낮추고 서버를 다시 시작해 보세요. 속도가 크게 빨라집니다.

### Q3. `8000`번 포트가 이미 사용 중이라는 오류가 납니다.
다른 프로그램이 8000번 포트를 쓰고 있습니다. `backend/.env`에서 `PORT=8001`처럼 다른 번호로 바꾸고 다시 실행하세요.

### Q4. 상단에 `Ollama 서버를 먼저 시작하세요`라고 나옵니다.
Ollama 앱이 꺼져 있는 상태입니다. Ollama를 실행하거나 터미널에서 `ollama serve`를 켠 뒤, 웹 스튜디오 오른쪽 위 새로고침 버튼을 누르세요.

### Q5. Demucs 보컬 분리 / Silero VAD 옵션이 비활성화되어 있습니다.
v3.1부터는 기본 설치 용량을 줄이기 위해 무거운 전처리 패키지(`torch`, `torchaudio`, `demucs`)를 선택 설치로 분리했습니다. 필요할 때만 아래 명령으로 추가 설치하세요.

- macOS / Linux: `bash setup_jimaku.sh local --with-preprocess`
- Windows: `.\setup_jimaku.ps1 local -WithPreprocess`
