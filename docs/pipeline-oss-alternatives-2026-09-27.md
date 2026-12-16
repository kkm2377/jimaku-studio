# Jimaku — 파이프라인 오픈소스 대안 실측 평가 (2026-09-27)

> 2026-12-07 기준: 이 문서는 1.7.5x 시점의 기록입니다. 표의 Gemini Flash 경로는 1.7.97 에서 제거되었고, `turboquant` 엔진은 1.7.56 에서 제거되어 지금은 선택할 수 없습니다.

MacBook Pro M5 24GB 로 옮긴 뒤, 현재 파이프라인 각 구성요소에 대해
"더 좋거나 최신인 오픈 소스가 있는가"를 조사하고 **실제 녹음 오디오로
측정**했습니다. 결론부터: **두 후보 모두 도입하지 않았습니다.** 근거를
함께 남깁니다.

## 현재 구성

| 단계 | 사용 중 | 상태 |
|---|---|---|
| STT | MLX Whisper `large-v3-turbo` | 유지 (bench: `stt-model-benchmark-m5-24gb.md`) |
| 음원 분리 | Demucs `htdemucs` | 유지 |
| VAD | Silero VAD | 이미 상급. 대안 검토 대상 아님 |
| 번역 | Gemini Flash / Ollama `translategemma:12b` | 유지 |
| 교정 | Gemini Flash / Ollama `gemma4:12b` | 유지 |

---

## 1. Demucs `htdemucs` → `htdemucs_ft` : 도입하지 않음

### impetus

`htdemucs_ft` 는 공개 벤치마드에서 보컬 분리 1위입니다
(`stem-separation-benchmark-2026`, MUSDB18-HQ vocals SDR **9.19 dB** vs
`htdemucs` **8.53 dB**). 우리 용도가 "음악 위에서 음성만 뽑아내 STT"
라서 후보로 올렸습니다. `config.py` 허용 목록에 이미 들어 있어
설정 한 줄이면 켜집니다.

### 측정

두 모델 모두 **프로덕션과 같은 `separate_vocals()` 경로**, MPS 디바이스,
같은 오디오(라스트 스테이지 2화)로 돌렸습니다.

| 지표 | htdemucs | htdemucs_ft |
|---|---|---|
| 60초 오디오 처리 시간 | 5.0s (12.0x 실시간) | 15.0s (**4.0x 실시간**) |
| 대화 구간 무음 잔류음 (VAD 기준) | −15.5 dB | **−20.4 dB** |
| 음악 전용 구간 잔류음 | −4.1 dB | −4.7 dB |
| 분리 후 STT 자막 수 / 연속 중복 | 23 / 0 | 22 / 0 |
| 분리 후 STT CER (참조 대비) | 31.5% | 33.7% |

### 판정: 보류

- 대화 구간 잔류음은 확실히 −5.5 dB 좋아집니다. 그러나 **끝까지 붙인
  STT 결과에는 차이가 없었습니다** (CER 31.5% vs 33.7%, 중복 둘 다 0).
- 음악 전용 구간에서는 −0.7 dB뿐입니다. 벤치마크가 유향한 차이는
  스튜디오 음악(MUSDB) 기준이고, TV 방송 스피치에서는 나타나지 않았습니다.
- 비용은 3배입니다. 게다가 `demucs_timeout_seconds` 가 1500초,
  `demucs_max_audio_minutes` 가 95라서, 95분 오디오면 4.0x 실시간 기준
  1425초로 타임아웃에 거의 붙습니다. 타임아웃되면 원본 오디오로
  되돌아가므로 **이득은 없는데 실패 위험만 올라갑니다.**
- "1위" 라는 등수만으로 임계 경로 구성을 바꾸지는 않았습니다.

재검토 조건: 분리 출력이 STT CER 을 실제로 낮추는 구간이 확인될 때.

---

## 2. STT `large-v3-turbo` → Qwen3-ASR-1.7B (MLX) : 도입하지 않음

### impetus

한국어 실사용 데이터 1만 건 비교에서 Qwen3-ASR-1.7B CER **22.72%** vs
faster-whisper-large-v3-turbo **27.70%** 이었고, 원문은 Whisper 의
문제점을 정확히 짚습니다: "무음 구간이나 배경 잡음이 심한 구간에서
음성 내용과 관계없는 특정 단어를 반복해서 출력하는 현상이 다수 발생".
**이건 저희가 1.7.55 벤치마크에서 실제로 잰 결함과 같은 것**입니다
(연속 중복 자막 6·2건). `moona3k/mlx-qwen3-asr` 로 Apple Silicon
네이티브 MLX 구현이 있어 PyTorch 없이 동작합니다.

### 측정

MLX 네이티브 구현, 라스트 스테이지 2화 270–570초, 참조는
MLX 와 무관한 Gemini 3.5 Transcribe + 교정 출력.

| 지표 | whisper-large-v3-turbo | Qwen3-ASR-1.7B |
|---|---|---|
| 300초 처리 시간 | 8.5s (**35.5x 실시간**) | 46.3s (6.5x 실시간) |
| 출력 단위 | 자막 문장 (평균 10.8자) | **단어** (평균 2.0자) |
| 자막 수 (300초) | 130 | **644** |
| 길이 0인 자막 | 0 | **52 (8.1%)** |
| 자막당 반복 비율 | 8.5% | **2.5%** |
| peak 메모리 | 1.9GB | ~3.4GB |

### 판정: 보류

- **반복률은 Qwen3-ASR 가 3.4배 낮습니다.** 외부 근거와 일치하며,
  저희가 가장 신경 쓰는 결함이라 확인할 가치가 큰 결과입니다.
- 그러나 **출력 단위가 단어**입니다. 300초에 644개, 평균 2.0자,
  길이 0인 자막 52개. forced aligner(`Qwen3-ForcedAligner-0.6B`)를
  켜도 30초에 61자막 중 길이 0이 8개 남았습니다.
  Whisper 계열은 문장 단위 세그먼트를 주므로 그대로 자막이 되지만,
  Qwen3-ASR 는 자막으로 쓰려면 **단어 → 자막 집계 계층을 새로 만들어야
  합니다.** 그 계층이 또 새로운 실패 모드이며, 이번 주에 자막 품질 문제로
  3일을 쓴 컴포넌트에 새 계층을 얹는 것은 위험합니다.
- 속도도 5.5배 느립니다.
- WER 은 지금 측정이 유의미하지 않습니다. Qwen 출력은 공백 기준
  토큰이 644개로 참조 586개보다 많아, 어절 경계가 달라 비교가
  왜곡됩니다. 집계 계층 없이 숫자를 믿으면 안 됩니다.
- 의존성도 늘어납니다: `mlx-qwen3-asr` + `soynlp` + `nagisa` +
  forced aligner 모델.

### 다시 볼 조건

단어 → 자막 집계 계층(한국어어절 단위, 최소 표출 시간, 길이 0 구간
제거)을 먼저 만들고, 그 위에서 CER 과 반복률을 함께 재측정했을 때
turbo 를 확실히 이겼을 때 도입합니다. 그때까지 5.1GB 모델은
캐시에 두지 않습니다.

### 설치 시 주의 (재시도용)

Qwen3-ASR 저장소는 Xet 스토리지를 씁니다. Xet 가 활성화된 환경에서는
`snapshot_download` 가 **"100% complete" 를 출력하면서 safetensors 가
0바이트**로 기록됩니다. 아래처럼 내려받아야 합니다.

```bash
HF_HUB_DISABLE_XET=1 python -c "
from huggingface_hub import snapshot_download
snapshot_download('Qwen/Qwen3-ASR-1.7B', max_workers=4)"
```

한국어 타임스탬프에는 `soynlp` 가 필요합니다
(`mlx-qwen3-asr[aligner]`). `transcribe()` 의 반환은
`{"text","start","end"}` 딕셔너리 리스트이며, `return_timestamps=True`
가 있어야 채워집니다.

---

## 3. 모델 선택 원칙 (2026-09-27 추가)

**차이가 미미하면 널리 쓰이는 글로벌 표준 모델을 고른다.**

한국 방송 STT 라서 지역 특화 모델이 강할 것 같지만, 실제로는
어느 모델을 쓰든 반복률은 2~3% 대로 비슷했습니다. 차이 없는 자리를
단일 공급처 모델로 채우는 것은 유지보수와 검증 자료 양면에서 불리합니다.
검증된 벤치마크·커뮤니티 대응·이식성 자료는 글로벌 모델에 압도적으로
많고, 나중에 되돌리기도 쉽습니다.

현 저장소의 기본 경로는 이미 이 원칙을 만족합니다.

| 단계 | 모델 | 출처 |
|---|---|---|
| STT | Whisper `large-v3-turbo` | OpenAI |
| 음원 분리 | Demucs `htdemucs` | Meta FAIR |
| VAD | Silero VAD | Snakers4 |
| 번역·교정 | Gemini Flash / `gemma4:12b` / `translategemma:12b` | Google |

중국계 모델은 기본값이 아닌 선택지에 두 개만 있습니다.

- `turboquant` 엔진 (`Qwen3.6-35B-A3B` 기반) — `translation_engine` /
  `review_engine` 값으로 선택 가능하나 기본값 아님. `config.py` 에
  이유를 남겼습니다.
- Qwen3-ASR — 1.7.56 평가에서 도입 보류. 위 원칙에 해당하지 않으므로
  애초에 후보에서 제외합니다.

이 원칙은 성능 차이가 **실측으로 무시할 수 있을 때만** 적용합니다.
Qwen3-ASR 의 반복 우위(2.5% vs 8.5%) 가 무시할 수 있는 수준이 아니었다면
그때는 예외가 될 수 있습니다. 다만 실사용 경로(Gemini STT, 2.3%)를
기준으로는 이미 동등했습니다.

## 4. 유지하기로 한 것

- **Silero VAD** — 이미 공개 VAD 중 상급이며, 현재 torch.hub 로
  캐시되어 있습니다. 대안 검토 대상이 아니었습니다.
- **`large-v3-turbo`** — 1.7.55 벤치마크에서 확정. 위 두 후보가
  그 결론을 뒤집지 못했습니다.

## 정리된 자산

같은 작업에서 지운 것:

- `large-v3` 및 ghost613 MLX 가중치. HF 캐시 4.9GB → 1.6GB.
  (정리 방식 주의는 `stt-model-benchmark-m5-24gb.md` 참고)
- 루트 수동 스모크 스크립트 2개 → `scripts/`로 이동. 처음으로
  백엔드 테스트 450개 전부 통과.
- 서버 로그 백업 8개, `__pycache__`, `.pytest_cache`.

지우지 않은 것: `translategemma:12b`(8.1GB), `gemma4:12b`(7.6GB).
설정된 로컬 번역/교정 fallback 이므로 함수입니다. Ollama 합계 15GB.
