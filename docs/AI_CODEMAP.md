# Jimaku AI Code Map

이 문서는 AI 코딩 에이전트나 새 개발자가 현재 자막 프로그램을 빠르게 이해하기 위한 지도입니다. 기능 동작의 원천은 코드이며, 여기서는 "어디를 먼저 읽어야 하는지"와 "건드리면 위험한 계약"을 정리합니다.

## Runtime Entry Points

- `backend/app/main.py`: FastAPI 앱 생성, 라우터 등록, lifespan 초기화·정리, 서버 인스턴스 잠금, Watchdog 시작, Google Drive 주기 동기화.
- `backend/app/routers/recording.py`: 녹음 세션 시작, 청크 업로드, finalize/abort, 세션 목록, 백그라운드 작업 조회.
- `backend/app/routers/subtitles.py`: 자막 목록/다운로드, URL 기반 자동 자막 찾기, 처리 상태, 런타임 설정, GDrive/Ollama 상태 API.
- `backend/app/routers/live_translation.py`, `services/live_translation.py`: 넷플릭스·티빙·프라임 기존 자막을 재생 위치부터 번역하는 작업. 언어별 작업 ID, 캐시, 이어 번역, 엔진 전환, 작업별 시작 잠금, 세션 등록을 관리합니다.
- `backend/app/services/pipeline.py`: 핵심 파이프라인 오케스트레이터. STT, KO 보정, 번역, JA 리뷰, 복구, 체크포인트, GDrive 동기화가 연결됩니다. 공통 단계는 `pipeline_stages/`로 분리되어 있습니다.
- `extension/background.js`: 확장 프로그램의 장기 상태, 녹음 시작/중지, API 호출, 자동 자막 로드, OTT 자막 번역 요청과 진행 폴링. 재개 요청은 `_restartLiveTranslation`에서 언어·엔진·힌트를 함께 전달합니다.
- `extension/offscreen.js`: 탭 오디오 녹음과 청크 업로드.
- `extension/content.js`: 영상 위 자막 오버레이, 동기화, 스타일 조절, 넷플릭스·프라임 트랙 수신(`netflix-subtitles.js`, `prime-subtitles.js`), 티빙 textTracks 읽기.
- `extension/popup.js`: 팝업 UI 상태, `지금 보기` 카드(자막 번역·녹음), 자막/설정/GDrive 컨트롤.

## Backend Service Areas

- `backend/app/services/audio.py`: ffmpeg 기반 오디오 병합/분할, Demucs 보컬 분리, VAD 분할 보조.
- `backend/app/services/stt/`: Whisper 계열 STT 엔진, Cloud Speech V2 어댑터(`google_cloud_speech.py`), 음성 누락 검사와 후처리. 로컬 기본값은 검증된 `large-v3-turbo`입니다.
- `backend/app/services/translation/`: Ollama(TranslateGemma) 로컬 번역 엔진, Cloud Translation(`google_cloud_nmt.py`), OpenCode Go 번역.
- `backend/app/services/subtitle_conversion_jobs.py`: 외부 SRT 변환의 영속 작업 상태, 배치 체크포인트, 서버 재시작 복구.
- `docs/MIXED_LANGUAGE_ASR_METHOD.md`: 보류된 혼합 언어 ASR v3 방법론과 일본어 단일 영상 파이프라인의 적용 경계.
- `backend/app/services/review/`: Ollama(Gemma 4) 로컬 AI 교정 엔진과 OpenCode Go 교정.
- `backend/app/services/session_catalog.py`: 프로그램명, 회차, 라벨, 실험 세션 판별.
- `backend/app/services/session_variants.py`: 실험용 변형 세션 복제.
- `backend/app/services/cloud_storage.py`: Google Drive 자막/metadata 업로드와 누락 파일 동기화.
- `backend/app/services/stt/gap_rescue.py`: 음성이 있는 중간 무자막 구간을 Whisper로 재인식하는 로컬 보완 기능.

## Persistent Data Contracts

- `backend/data/sessions.json`: 녹음/처리 상태의 사실상 DB입니다. 필드 삭제나 이름 변경은 확장 UI와 복구 로직에 영향을 줍니다.
- `backend/data/subtitles/ko/*.srt`, `backend/data/subtitles/ja/*.srt`: 백엔드 API와 확장 UI가 직접 읽습니다.
- `*.srt.meta.json`: 플레이어 호환 SRT 본문과 분리된 내부 메타데이터 sidecar입니다. 레거시 `;; JIMAKU_META:` 첫 줄은 서버 시작 시 sidecar로 이전됩니다.
- `backend/data/gdrive_config.json`: 로컬 Google Drive 연결 설정이며 `.gitignore`로 제외됩니다. 자막 동기화와 프리셋 동기화의 설정·산출물은 각각의 경로를 확인해야 합니다.
- `backend/data/runtime_config.json`: UI에서 바꾼 런타임 파이프라인 설정입니다. 개인 실행 상태이므로 git에는 올리지 않습니다.

## Generated Or Local-Only Paths

다음은 실행 산출물 또는 로컬 모델/실험 데이터입니다. 코드 이해에는 참고만 하고, 일반 리팩토링 PR에는 포함하지 않습니다.

- `backend/data/recordings/`
- `backend/data/subtitles/`
- `backend/data/runtime/subtitle_conversions/`
- `backend/data/live_translations/`
- `backend/data/ocr_*` (1.7.51에서 제거한 OCR 기능의 과거 데이터. 코드에서 더 이상 쓰지 않음)
- `backend/data/cohere_runs*/`
- `backend/data/qwen3_asr_compare*/`
- `backend/data/voxtral_compare/`
- `backend/models/`
- `backend/*.log`, `backend/server.log.bak.*`

## Refactor Safety Rules

- API 경로, 응답 header, Chrome message type, `chrome.storage` key는 먼저 검색하고 양쪽 호출부를 같이 바꿔야 합니다.
- `ProcessingStatus` 값과 `sessions.json` status 문자열은 UI 진행률, 복구, 목록 표시가 함께 의존합니다.
- `pipeline.py`를 쪼갤 때는 stage 단위로 이동하고, 파일명/체크포인트/marker 규칙은 그대로 유지합니다.
- URL 정규화와 SRT 메타데이터는 `backend/app/utils/urls.py`, `srt_metadata.py`를 사용합니다. 안전한 텍스트 저장은 `utils/files.py`를 사용합니다.
- 공식 자막 번역이 만든 KO 파일은 수동 자막 입력이 아닙니다. `source_kind`로 폴더 감시기의 재처리를 막아 원문·번역 결과를 보존합니다.
- 번역 체크포인트는 배치 크기를 바꿔도 이어 쓸 수 있어야 합니다. 동시 요청 실패 시 남은 작업을 종료한 뒤 엔진을 닫습니다.
- 실험 스크립트는 실제 운용 복구에 쓰일 수 있으므로 삭제보다 `backend/tools/` 이동과 compatibility wrapper를 우선 고려합니다.

## Recommended Next Cleanup

1. `pipeline.py`에 남은 체크포인트·복구 오케스트레이션을 기존 계약 테스트와 함께 분리합니다.
2. 확장 JS의 녹음·번역·자막 선택을 독립 모듈로 옮깁니다. 메시지 타입과 chrome.storage 키는 유지합니다.
3. 운영·실험 스크립트는 호출자를 확인한 뒤 이동하고 호환 진입점을 둡니다.
4. 구조 변경 전 `backend/venv/bin/python -m pytest -q`와 `cd extension && node --test`를 기준선으로 사용합니다. 실제 OTT·Cloud 연결 검증은 모의 엔진 테스트와 별개입니다.
