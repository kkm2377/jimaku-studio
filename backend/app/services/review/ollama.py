"""Ollama 기반 로컬 AI 교정 엔진 (완전 독립 구현)

2-Phase 자막 교정 엔진:
  Phase 1: 한국어 자막 전체 + 컨텍스트 힌트 → 컨텍스트 가이드 생성
  Phase 2: 컨텍스트 가이드 기반으로 배치 단위 교정

Ollama REST API(/api/chat)를 httpx로 직접 호출합니다.
외부 AI 서비스 의존 없음.
"""

from __future__ import annotations

import asyncio
import logging
import re
from difflib import SequenceMatcher
from pathlib import Path

import httpx
import srt

from ...utils.srt_metadata import strip_srt_metadata
from ...utils.files import atomic_write_text
from ...utils.aio import gather_or_cancel
from ..glossary import format_review_glossary, parse_glossary

logger = logging.getLogger(__name__)


def _strip_echoed_review_fields(text: str) -> str:
    """입력 형식을 그대로 되풀이한 교정 응답에서 번역문만 꺼냅니다.

    교정 입력은 ``번호|type|한국어 원문|일본어 번역`` 이고, 요청하는 출력은
    ``번호|교정된 일본어`` 입니다. 모델이 형식을 지키지 않고 입력을 그대로
    되풀이하면, 느슨한 ``번호|텍스트`` 파서는 나머지 필드를 전부 붙잡아
    ``한국어|일본어`` 형태의 이중 언어 자막을 만듭니다. 실제로 완성된 자막
    2,194줄 중 169줄이 그렇게 오염되어 있었습니다.

    판정과 복구는 ``subtitle_quality`` 한 곳에서만 합니다. 두 구현이
    어긋나면 같은 결함이 다시 조용히 통과하기 때문입니다.
    """
    if "|" not in text:
        return text
    from ..subtitle_quality import split_bilingual_echo

    return split_bilingual_echo(text) or ""


def _batch_concurrency(engine) -> int:
    """교정 배치 동시 실행 폭.

    API 엔진은 여러 배치를 동시에 처리하지만, 16GB 통합 메모리의 로컬 12B
    모델은 병렬로 돌리면 OOM에 걸립니다. 엔진 종류에 따라 폭을 다르게 합니다.
    """
    from ...config import settings

    if getattr(engine, "auth_mode", ""):
        return max(1, int(settings.api_batch_concurrency))
    if getattr(engine, "base_url", "").startswith("http://127.0.0.1:11434"):
        return 1
    return 1


async def _run_batch_waves(batch_starts, width, worker, commit):
    """배치를 ``width``개씩 동시에 실행하되 결과는 항상 순서대로 커밋합니다.

    순서 커밋이 필요한 이유는 자막 인덱스와 진행률, 체크포인트가 배치 순서에
    의존하기 때문입니다. 한 파도가 전부 끝난 뒤에만 다음 파도로 넘어가므로
    중간 실패 시에도 이미 끝난 배치는 그대로 보존됩니다.
    """
    starts = list(batch_starts)
    if width <= 1 or len(starts) <= 1:
        for batch_idx in starts:
            await commit(batch_idx, await worker(batch_idx))
        return

    for wave_start in range(0, len(starts), width):
        wave = starts[wave_start : wave_start + width]
        results = await gather_or_cancel(*(worker(batch_idx) for batch_idx in wave))
        for batch_idx, result in sorted(zip(wave, results), key=lambda item: item[0]):
            await commit(batch_idx, result)



# 교정 입력은 줄바꿈을 공백으로 펴고, 로컬 번역도 이어지는 줄을 공백으로 합칩니다.
# 줄 시작의 대시만 세면 같은 줄의 두 화자를 한 명으로 보므로 공백 뒤 대시도 셉니다.
_SPEAKER_TURN_RE = re.compile(r"(?:^|\s)[-–—]\s+")


def _count_speaker_turns(text: str) -> int:
    return len(_SPEAKER_TURN_RE.findall(text or ""))


def _with_glossary(context_guide: str, context_hint: str) -> str:
    """배치 프롬프트는 모델이 만든 문맥 가이드만 받으므로 용어집을 직접 붙입니다."""
    rule = format_review_glossary(parse_glossary(context_hint))
    if not rule:
        return context_guide
    return f"{context_guide}\n\n【用語辞書】\n{rule}"

class ReviewApiExhaustedError(RuntimeError):
    """엔진 내부에서 전송·할당량 재시도를 이미 마친 오류입니다.

    배치 루프가 이것까지 다시 돌리면 429 한 번에 요청이 곱절로 늘어나므로
    응답 형식·누락 오류만 배치 루프에서 재시도합니다.
    """


_SHIFT_NEIGHBOR_MIN = 0.8
_SHIFT_OWN_MAX = 0.5
_SHIFT_GAP_MIN = 0.3
_SHIFT_MIN_RUN = 3
_SHIFT_MIN_CHARS = 4


def _shift_similarity(left: str, right: str) -> float:
    left = re.sub(r"\s+", "", left)
    right = re.sub(r"\s+", "", right)
    if not left or not right:
        return 0.0
    return SequenceMatcher(None, left, right, autojunk=False).ratio()


def _detect_shifted_review(reviewed: dict[int, str], originals: list[str]) -> int:
    """범위 안에서 번호가 한 칸씩 밀린 교정 응답을 찾습니다.

    reviewed 는 배치 안 위치(0부터) -> 교정문, originals 는 교정 전 문장입니다.
    같은 번호의 교정 전 문장보다 이웃 번호 문장을 더 닮은 줄이 같은 방향으로
    3줄 이상 이어지면 밀린 응답으로 봅니다. 뒤 줄이면 1, 앞 줄이면 -1,
    밀림이 없으면 0 을 돌려줍니다. 이웃끼리 비슷한 구간은 판단하지 않습니다.
    """
    flags: dict[int, int] = {}
    for pos, text in reviewed.items():
        if not 0 <= pos < len(originals):
            continue
        own = _shift_similarity(text, originals[pos])
        if own > _SHIFT_OWN_MAX:
            continue
        for direction in (1, -1):
            neighbor_pos = pos + direction
            if not 0 <= neighbor_pos < len(originals):
                continue
            neighbor_text = originals[neighbor_pos]
            if len(re.sub(r"\s+", "", neighbor_text)) < _SHIFT_MIN_CHARS:
                continue
            if _shift_similarity(originals[pos], neighbor_text) >= _SHIFT_NEIGHBOR_MIN:
                continue
            neighbor = _shift_similarity(text, neighbor_text)
            if neighbor >= _SHIFT_NEIGHBOR_MIN and neighbor - own >= _SHIFT_GAP_MIN:
                flags[pos] = direction
                break

    for direction in (1, -1):
        run = 0
        for pos in range(len(originals)):
            run = run + 1 if flags.get(pos) == direction else 0
            if run >= _SHIFT_MIN_RUN:
                return direction
    return 0


class _ReviewResponseCoverageError(RuntimeError):
    """교정 응답 일부가 누락됐지만 원문 보존 결과는 사용할 수 있는 경우."""

    def __init__(self, message: str, merged_texts: list[str], parsed_count: int):
        super().__init__(message)
        self.merged_texts = merged_texts
        self.parsed_count = parsed_count

# ─── 로컬 모델 출력 엄격화 추가 지시문 ───

_LOCAL_OUTPUT_STRICTNESS = """\

【追加厳守ルール】
- 出力各行は必ず 1 回だけ「番号|本文」の区切りを使ってください。
- 行の中に追加の「|」を入れないでください。
- 話者名、type、説明文を出力に含めないでください。
- 原文には英語・日本語など他言語の会話も含まれます。実際の原文の意味を守り、日本語の原文は不要に言い換えないでください。外国語の会話を省略しないでください。
- 箇条書き、コードブロック、前置き、後書きは禁止です。"""

# ─── Phase 1: 문맥 분석 프롬프트 ───

ANALYSIS_SYSTEM_PROMPT = """\
あなたは韓国バラエティ番組の字幕翻訳および校正の専門家です。
与えられた韓国語字幕全体を注意深く分析し、日本語に翻訳・校正する際に最も重要な「コンテキストガイド」を構築してください。

特に、人物間の敬語・タメ口の関係性（誰が誰に対して敬語を使い、誰がタメ口を使うか）や、人物のキャラクター、性別を正確に特定することが重要です。

出力フォーマット（必ずこのマークダウン形式を厳守すること）:

【登場人物】
- 韓国語名 → カタカナ読み（性別、話し方や性格の特徴、主要な役割）

【番組情報】
ジャンル、全体的な雰囲気、設定や特有のルールを1〜2文で説明

【口調ガイド（敬語・タメ口の関係）】
- [人物A] → [人物B]: [敬語/タメ口/丁寧語など、日本語での具体的な口調指定]
- [人物B] → [人物A]: [日本語での具体的な口調指定]
※ 親しさの度合い、上下関係、番組内での役割による口調の違いを細かく分析してください。

【用語辞書】
- 韓国語単語 → 日本語訳（番組固有のフレーズや文化的な背景説明）"""

ANALYSIS_USER_TEMPLATE = """\
以下は韓国語の放送番組字幕です。翻訳校正用のコンテキストガイドを作成してください。

{hint_section}

=== 韓国語字幕 ===
{ko_text}"""

# ─── Phase 2: 교정 프롬프트 ───

REVIEW_SYSTEM_TEMPLATE = """\
あなたは韓国語→日本語のプロの字幕校正者です。
提供されたコンテキストガイドと口調ガイド（敬語・タメ口の関係）に厳密に従い、機械翻訳結果を自然で没入感のある日本語字幕に校正してください。

{context_guide}

【校正のゴール】
日本の視聴者（特に自然な口語表現を好むネイティブスピーカー）が、違和感なくバラエティ番組やドラマを楽しめるレベルの自然な対話文に仕上げること。

【校正ルール】
1. 人名は漢字表記を絶対に禁止し、すべてカタカナ表記に統一してください。
2. 【口調ガイド】で指定された人物間の敬語・タメ口の関係性を徹底して反映させてください。会話の文末表現（「〜だよ」「〜ね」「〜です」「〜ます」など）を相手との関係性に合わせて最適化してください。
3. 【用語辞書】に定義された訳語や固有名詞を一貫して使用してください。
4. 機械翻訳特有の不自然な直訳を避け、口語体の自然な日本語表現（会話体）にブラッシュアップしてください。
5. 原文の意味やニュアンスが崩れている箇所は、韓国語原文（3番目のフィールド）を照らし合わせて正しく補正してください。
6. 各行には「type」情報が含まれます：
   - speech: 実際の発話（話し言葉なので、自然な口調、感情、語尾を重視）
   - onscreen_text: 画面字幕（画面上のグラフィック説明文なので、丁寧な会話体に直さず、体言止めや簡潔でシャープな見出し語スタイルを維持。日本語フォント表示枠に収まる簡潔さを重視）
   - mixed: 発話と画面文言が同じ時間帯に混在（原意を損なわない範囲で、画面上の重要情報や数字を残し、会話文と調和させる）
7. BGMの歌詞と確信した場合も行を削除したり空欄にせず、短い「♪」に置き換えてください。
8. 韓国語の「오빠」(オッパ)、「언니」(オンニ)などの呼称を、特定の人名(例: ウヨル 등)へ勝手に置換せず、文脈に応じた自然な日本語(「オッパ」「お兄さん」「〜さん」など)に翻訳・校正してください。
9. 各番号内の全ての発言と文の後半を保存してください。二人目の返答や短い相づちも省略しないでください。複数の話者は各発言の先頭に「- 」を付けて区別してください。

【出力形式】
各番号に対応する校正済みの日本語のみを出力してください。
必ず「番号|校正済み日本語」の形式を維持し、余計な説明や前置きは一切出力しないでください。
修正不要の場合もそのままの形式で出力してください。"""

REVIEW_USER_TEMPLATE = """\
以下の機械翻訳を校正してください。各行は「番号|type|韓国語原文|日本語翻訳」の形式です。

{lines}

番号|校正済み日本語 の形式で出力してください。"""


# ─── JA-only Phase 1: 일본어 텍스트 문맥 분석 프롬프트 ───

JA_ONLY_ANALYSIS_SYSTEM_PROMPT = """\
あなたはバラエティ番組の日本語字幕品質の専門家です。
以下の日本語字幕は、番組内の日本語発話を音声認識（STT）した字幕です。
この字幕全体を読み、校正に必要な情報をまとめてください。

特に注意すべき点:
- 登場人物名や専門用語（メイク、コスメ、番組固有名詞等）の正しい漢字・カタカナ表記
- 音声認識特有の誤変換・同音異義語パターンの特定
- 無音・BGM区間で混入した可能性のある字幕メタ文言（日本語字幕、提供、登録等）の検出

出力フォーマット（必ずこの形式で）:

【登場人物・固有名詞】
- 誤認識されやすい表記 → 正しい表記（役割、特徴）

【番組情報】
ジャンル、雰囲気、状況設定を1〜2文で

【STT誤認識の傾向と修正方針】
- よく見られる誤変換と修正方針

【口調ガイド】
話者ごとの敬語/タメ口のトーンを簡潔に"""

JA_ONLY_ANALYSIS_USER_TEMPLATE = """\
以下は番組内の日本語発話を音声認識（STT）した日本語字幕です。
校正用のコンテキストガイドを作成してください。

{hint_section}

=== 日本語字幕 ===
{ja_text}"""

# ─── JA-only Phase 2: 일본어 단독 교정 프롬프트 ───

JA_ONLY_REVIEW_SYSTEM_TEMPLATE = """\
あなたはバラエティ番組の日本語字幕校正者です。
以下の字幕は音声認識（STT）による日本語字幕です。
コンテキストガイドに従い、誤認識を修正して自然な日本語に校正してください。

{context_guide}

【校正ルール】
1. 人名や専門用語はコンテキストガイドの正しい表記に統一
2. 音声認識特有の同音異義語の誤変換・文末の聞き間違いを文脈に合わせて修正
3. 話者の口調（敬語・タメ口）に合わせた自然な会話体に整える
4. 「日本語字幕」「字幕制作」「ご視聴ありがとうございました」などの無関係なメタ文言・クレジット・宣伝文句は削除し、発話がなければ「♪」に置き換えてください（空欄にはしないでください）
5. 原意や実際の発話を損なわない範囲で最小限の修正にとどめる
6. 修正が不要な行はそのまま出力
7. BGMの歌詞と確信した箇所は「♪」に置き換えてください

【出力形式】
各番号に対応する校正済み日本語のみを出力。番号と区切り文字を含めてください。"""

JA_ONLY_REVIEW_USER_TEMPLATE = """\
以下の日本語STT字幕を校正してください。各行は「番号|日本語字幕」の形式です。

{lines}

番号|校正済み日本語 の形式で出力してください。"""


# ─── 한국어 STT 보정 프롬프트 ───

KO_CORRECTION_SYSTEM_PROMPT = """\
あなたは韓国語の音声認識(STT)結果を校正する専門家です。
Whisperによる韓国語STT結果を校正してください。

STTの典型的な誤り:
1. 同音異義語や類似した発音の語の混同
2. 固有名詞の誤認識（人名、番組名、地名など）
3. 文末語尾の聞き違い（例: 했어、거든 などの崩れ）
4. 句読点や文の区切りの問題
5. 空耳や意味不明な単語の挿入
6. 画面には正しく表示されているが音声認識では崩れた名前・数字・ミッション文言

【校正ルール】
1. 文脈に合わない単語を正しい同音異義語に修正
2. コンテキストガイドの固有名詞リストに従って修正
3. 不自然な語尾を自然な韓国語に修正
4. 意味不明な挿入語を削除または修正
5. 元の発話の意図を変えない範囲で修正
6. 修正不要な行はそのまま出力
7. 各行の type 情報:
   - speech: 実際の発話中心
   - onscreen_text: 画面字幕/説明文/名前/点数など
   - mixed: 発話と画面文言が同じ時間帯に混在
8. onscreen_text は大げさな会話体に直さず、画面字幕らしい簡潔さと正確な表記を維持してください。
9. mixed は発話文脈を保ちながら、画面文言で補強すべき情報（名前・数字・ミッション文言）を活用してください。
10. 背景音楽（BGM）の歌詞と確信した場合も行を削除したり空欄にせず、短い「♪」に置き換えてください。
11. 「오빠」「언니」「누나」「형」などの一般的な呼称・親称を、特定の登場人物名（例: 우열 등）へ勝手に置き換えないでください。原文の発話・表記を尊重してください。
12. これは校正であり、要約・翻訳・言い換えではありません。元の単語と語順をできるだけ残し、音声認識の誤りだと確信できる箇所だけを最小限修正してください。
13. 判断に迷う場合は必ず元のSTT文をそのまま残してください。発話の主語・目的語・肯定否定・敬語レベルを推測で変更してはいけません。
14. コンテキストガイドに明示された人名・番組固有語は表記を厳守し、別の一般名詞や似た発音の語へ変更してはいけません。
15. 英語・日本語など韓国語以外の発話は原文のまま保存し、韓国語に翻訳・置換・削除しないでください。

【出力形式】
各番号に対応する校正済み韓国語のみを出力。番号と区切り文字を含めてください。"""

KO_CORRECTION_USER_TEMPLATE = """\
以下のWhisper STT結果を校正してください。
各行は「番号|type|韓国語STT結果」の形式です。

{context_section}

{lines}

番号|校正済み韓国語 の形式で出力してください。"""

KO_ANALYSIS_SYSTEM_PROMPT = """\
あなたは韓国語放送の音声認識(STT)結果を分析する専門家です。
以下の韓国語STT結果を読み、校正に必要な情報をまとめてください。

特に注意すべき点:
- Whisperが頻繁に間違える固有名詞（人名、番組名）のパターン
- 文脈から推定できる正しい表記
- 話者の口調パターン

出力フォーマット:

【登場人物】
- 推定される正しい名前（STTでの誤認識パターンがあれば記載）

【番組情報】
ジャンル、状況を1〜2文で

【頻出誤認識パターン】
- 誤 → 正（理由）

【口調パターン】
各話者の話し方の特徴を簡潔に"""

KO_ANALYSIS_USER_TEMPLATE = """\
以下はWhisperによる韓国語放送のSTT結果です。校正用のコンテキストガイドを作成してください。

{hint_section}

=== 韓国語STT結果 ===
{ko_text}"""


class OllamaReviewEngine:
    """Ollama 로컬 AI 교정 엔진 (완전 독립 구현, 외부 API 의존 없음)"""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:11434",
        model: str = "gemma4:12b",
        timeout_seconds: int = 240,
    ):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout_seconds = timeout_seconds
        self.max_chars_for_analysis = 12000
        self._client: httpx.AsyncClient | None = None

    def _get_client(self) -> httpx.AsyncClient:
        """연결 풀링을 지원하는 재사용 비동기 HTTP 클라이언트를 반환합니다."""
        if self._client is None or self._client.is_closed:
            timeout = httpx.Timeout(
                connect=5.0,
                read=float(self.timeout_seconds),
                write=30.0,
                pool=5.0,
            )
            limits = httpx.Limits(
                max_keepalive_connections=5,
                max_connections=10,
                keepalive_expiry=60.0,
            )
            self._client = httpx.AsyncClient(timeout=timeout, limits=limits)
        return self._client

    async def aclose(self) -> None:
        """클라이언트 리소스를 안전하게 닫습니다."""
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
            self._client = None

    # ─── Ollama API 호출 ───

    async def _call_api_async(
        self,
        system_prompt: str,
        user_message: str,
        max_tokens: int = 4096,
        strict: bool = False,
    ) -> str:
        """비동기 Ollama 호출 (커넥션 풀 재사용)"""
        prompt_content = system_prompt.rstrip()
        if strict:
            prompt_content = f"{prompt_content}{_LOCAL_OUTPUT_STRICTNESS}"

        payload = {
            "model": self.model,
            "stream": False,
            "think": False,
            "keep_alive": "30m",
            "messages": [
                {
                    "role": "system",
                    "content": prompt_content,
                },
                {"role": "user", "content": user_message},
            ],
            "options": {
                "temperature": 0.2,
                "top_p": 0.95,
                "top_k": 64,
                "num_ctx": 8192,
                "num_predict": min(max_tokens, 4096),
            },
        }

        client = self._get_client()
        response = await client.post(f"{self.base_url}/api/chat", json=payload)

        if response.status_code == 404 and "not found" in response.text.lower():
            raise ValueError(
                f"Ollama 모델 `{self.model}` 이 설치되어 있지 않습니다. "
                f"`ollama pull {self.model}` 을 먼저 실행하세요."
            )

        response.raise_for_status()
        data = response.json()
        message = data.get("message") or {}
        content = str(message.get("content") or "").strip()
        if not content:
            raise RuntimeError("Ollama 교정 응답이 비어 있습니다.")
        logger.debug("Ollama review response preview: %s", content[:200])
        return content

    async def _invoke_api(
        self,
        system_prompt: str,
        user_message: str,
        max_tokens: int = 4096,
        strict: bool = False,
    ) -> str:
        """교정 API 를 부릅니다. 테스트는 이 메서드나 _call_api_async 를 바꿔 끼웁니다."""
        return await self._call_api_async(system_prompt, user_message, max_tokens=max_tokens, strict=strict)

    # ─── 공통 유틸 ───

    def _strip_srt_metadata_header(self, content: str) -> str:
        """SRT 메타 헤더(;; JIMAKU_META:)를 제거해 파서 호환성을 보장합니다."""
        return strip_srt_metadata(content)

    def _compress_for_analysis(self, ko_texts: list[str], max_chars: int | None = None) -> str:
        """
        분석용으로 자막 텍스트를 압축합니다.
        전체가 max_chars 이내면 그대로, 초과 시 앞/중간/끝을 샘플링합니다.
        """
        if max_chars is None:
            max_chars = self.max_chars_for_analysis

        full_text = "\n".join(ko_texts)

        if len(full_text) <= max_chars:
            logger.info(f"[Phase 1] 자막 압축 생략 (전체 {len(full_text)} chars <= 제한 {max_chars} chars)")
            return full_text

        # 앞 40%, 중간 20%, 끝 40% 비율로 샘플링
        n = len(ko_texts)
        front = ko_texts[: int(n * 0.4)]
        mid_start = int(n * 0.4)
        mid_end = int(n * 0.6)
        middle = ko_texts[mid_start:mid_end]
        back = ko_texts[int(n * 0.6) :]

        parts = [
            "\n".join(front),
            "\n... (중간 생략) ...\n",
            "\n".join(middle),
            "\n... (중간 생략) ...\n",
            "\n".join(back),
        ]
        compressed = "\n".join(parts)

        # 여전히 초과하면 더 강하게 압축
        if len(compressed) > max_chars:
            front = ko_texts[: int(n * 0.20)]
            back = ko_texts[int(n * 0.80) :]
            compressed = "\n".join(front) + "\n\n... (중간 생략) ...\n\n" + "\n".join(back)
            if len(compressed) > max_chars:
                logger.warning(f"[Phase 1] 자막이 너무 길어 강제 슬라이싱 처리합니다. ({len(compressed)} -> {max_chars})")
                compressed = compressed[:max_chars]

        logger.info(
            f"[Phase 1] 자막 압축: {len(full_text)} → {len(compressed)} chars "
            f"({len(compressed) / len(full_text) * 100:.0f}%)"
        )
        return compressed

    def _parse_review_response(
        self,
        response: str,
        ko_texts: list[str],
        ja_texts: list[str],
        start_index: int,
    ) -> list[str]:
        """
        응답을 파싱하여 교정된 텍스트 리스트를 반환합니다.
        파싱 실패 시 원본을 그대로 유지합니다.
        """
        result = list(ja_texts)  # 기본값: 원본 유지

        # 번호 사이의 블록 전체를 읽어 둘째 화자와 문장 뒷부분을 보존한다.
        response = re.sub(r"^```[^\n]*\n?|^```\s*$", "", response, flags=re.MULTILINE)
        markers = list(re.finditer(r"^(\d+)\|", response, re.MULTILINE))
        if not markers:
            markers = list(re.finditer(r"^(\d+)[.:][ \t]+", response, re.MULTILINE))
        matches = [
            (marker.group(1), response[marker.end():markers[pos + 1].start()
                if pos + 1 < len(markers) else len(response)].strip())
            for pos, marker in enumerate(markers)
        ]

        parsed_indices: set[int] = set()
        echo_rejected: list[str] = []
        expected_end = start_index + len(ja_texts)
        out_of_range: list[int] = []
        cleaned_by_pos: dict[int, str] = {}
        for idx_str, text in matches:
            idx = int(idx_str)
            if not start_index <= idx < expected_end:
                # 0-based 응답이나 한 칸 밀린 응답을 그대로 쓰면 모든 줄이
                # 한 칸씩 밀려 장면과 다른 대사가 표시됩니다. 범위 밖 번호는
                # 부분 채택하지 않고 배치를 재시도합니다.
                out_of_range.append(idx)
                continue
            local_idx = idx - start_index
            text_clean = text.strip()
            for prefix in ("speech|", "onscreen_text|", "mixed|"):
                if text_clean.startswith(prefix):
                    text_clean = text_clean[len(prefix):].strip()
            text_clean = _strip_echoed_review_fields(text_clean)
            if text_clean:
                cleaned_by_pos[local_idx] = text_clean
            previous_turns = _count_speaker_turns(ja_texts[local_idx])
            reviewed_turns = _count_speaker_turns(text_clean)
            if previous_turns >= 2 and reviewed_turns < previous_turns:
                logger.warning("[Phase 2] 자막 %d의 화자 누락을 감지해 교정 전 번역을 유지합니다", idx)
                text_clean = ja_texts[local_idx]
            if re.search(r"[가-힣ㄱ-ㅎㅏ-ㅣ]", text_clean) and not re.search(
                r"[가-힣ㄱ-ㅎㅏ-ㅣ]", ja_texts[local_idx]
            ):
                logger.warning("[Phase 2] 자막 %d의 한글 혼입을 감지해 교정 전 번역을 유지합니다", idx)
                text_clean = ja_texts[local_idx]
            if (
                re.fullmatch(r"[\d\s.,:%\-/()]+", text_clean)
                and not re.fullmatch(r"[\d\s.,:%\-/()]+", ja_texts[local_idx].strip())
                and ja_texts[local_idx].strip()
            ):
                logger.warning("[Phase 2] 자막 %d가 숫자로만 바뀌어 교정 전 번역을 유지합니다", idx)
                text_clean = ja_texts[local_idx]
            if text_clean and not re.search(r"\w", text_clean) and re.search(r"\w", ja_texts[local_idx]):
                logger.warning("[Phase 2] 자막 %d가 기호로만 바뀌어 교정 전 번역을 유지합니다", idx)
                text_clean = ja_texts[local_idx]
            if text_clean:
                result[local_idx] = text_clean
                parsed_indices.add(local_idx)
            else:
                # 입력을 그대로 되풀이한 응답은 버립니다. 원문 유지를
                # 택하면 최종 품질 게이트가 잡아낼 수 있습니다.
                echo_rejected.append(f"{idx}:{text[:60]}")

        if out_of_range:
            raise _ReviewResponseCoverageError(
                f"AI 교정 응답 번호가 기대 범위({start_index}~{expected_end - 1})를 "
                f"벗어났습니다: {sorted(set(out_of_range))[:5]}",
                # 범위 안 번호도 한 칸 밀렸을 수 있어 응답 전체를 신뢰하지 않습니다.
                merged_texts=list(ja_texts),
                parsed_count=0,
            )

        shift = _detect_shifted_review(cleaned_by_pos, ja_texts)
        if shift:
            # 범위 안에서 번호가 밀린 응답도 범위 밖 번호와 같게 전체를 버립니다.
            raise _ReviewResponseCoverageError(
                "AI 교정 응답이 한 칸씩 밀린 것으로 보입니다 "
                f"({'뒤' if shift > 0 else '앞'} 줄의 교정문이 연속으로 감지됨)",
                merged_texts=list(ja_texts),
                parsed_count=0,
            )

        parsed_count = len(parsed_indices)

        minimum_required = max(1, (len(ja_texts) + 1) // 2) if ja_texts else 0
        if parsed_count < minimum_required:
            raise _ReviewResponseCoverageError(
                f"AI 교정 응답 파싱률이 너무 낮습니다: {parsed_count}/{len(ja_texts)}. "
                f"누락 행은 원문을 유지합니다. 응답 일부: {response[:200]}",
                merged_texts=result,
                parsed_count=parsed_count,
            )

        if echo_rejected:
            logger.warning(
                "[Phase 2] 입력을 그대로 되풀이한 교정 응답 %d건을 버렸습니다: %s",
                len(echo_rejected),
                "; ".join(echo_rejected[:3]),
            )

        if parsed_count < len(ja_texts):
            # 응답이 잘렸거나 줄이 빠진 경우입니다. 빠진 줄은 교정 전 번역이 남습니다.
            logger.warning(
                "[Phase 2] 교정 응답이 일부만 반영됐습니다: %d/%d (누락 %d줄은 교정 전 번역 유지)",
                parsed_count,
                len(ja_texts),
                len(ja_texts) - parsed_count,
            )
        else:
            logger.info(f"[Phase 2] 파싱 성공: {parsed_count}/{len(ja_texts)}")

        return result

    async def _call_and_parse_review(
        self,
        system_prompt: str,
        user_message: str,
        ko_texts: list[str],
        ja_texts: list[str],
        start_index: int,
    ) -> list[str]:
        """형식이 깨진 응답을 재시도하고, 누락 행은 원문으로 안전하게 복구합니다."""
        last_error: Exception | None = None
        best_partial: list[str] | None = None
        best_parsed_count = -1
        for attempt in range(1, 4):
            try:
                raw_response = await self._invoke_api(
                    system_prompt,
                    user_message,
                    max_tokens=4096,
                    strict=True,
                )
                return self._parse_review_response(
                    raw_response,
                    ko_texts,
                    ja_texts,
                    start_index,
                )
            except ReviewApiExhaustedError:
                raise
            except _ReviewResponseCoverageError as exc:
                last_error = exc
                if exc.parsed_count > best_parsed_count:
                    best_partial = exc.merged_texts
                    best_parsed_count = exc.parsed_count
                if attempt < 3:
                    logger.warning(
                        "AI 교정 배치 일부 응답 누락 (%d/3, %d/%d개 반영), 재시도: %s",
                        attempt,
                        exc.parsed_count,
                        len(ja_texts),
                        exc,
                    )
                    await asyncio.sleep(attempt)
            except Exception as exc:
                last_error = exc
                if attempt < 3:
                    logger.warning("AI 교정 배치 응답 실패 (%d/3), 재시도: %s", attempt, exc)
                    await asyncio.sleep(attempt)

        if best_partial is not None and best_parsed_count > 0:
            logger.warning(
                "AI 교정 배치 3회 후에도 일부 응답 누락 (%d/%d개 반영). "
                "누락된 %d개 행은 원문을 유지하고 파이프라인을 계속합니다.",
                best_parsed_count,
                len(ja_texts),
                len(ja_texts) - best_parsed_count,
            )
            return best_partial
        if best_partial is not None:
            # 한 줄도 파싱하지 못한 응답을 성공으로 반환하면 호출부가
            # reviewed 체크포인트를 찍어 이후 재시도를 영구히 건너뜁니다.
            raise RuntimeError(
                f"AI 교정 응답에서 유효한 행을 하나도 파싱하지 못했습니다: {last_error}"
            ) from last_error
        raise RuntimeError(f"AI 교정 배치가 3회 실패했습니다: {last_error}") from last_error

    # ─── Phase 1: 전체 문맥 분석 ───

    async def analyze_context(
        self,
        ko_subtitles: list[srt.Subtitle],
        context_hint: str = "",
    ) -> str:
        logger.info(f"[Phase 1] 문맥 분석 시작 ({len(ko_subtitles)}개 자막)")

        ko_texts = [sub.content for sub in ko_subtitles]
        ko_text = self._compress_for_analysis(ko_texts)

        hint_section = ""
        if context_hint:
            hint_section = f"ユーザーが提供したヒント:\n{context_hint}\n"

        user_message = ANALYSIS_USER_TEMPLATE.format(
            hint_section=hint_section,
            ko_text=ko_text,
        )

        guide = await self._invoke_api(
            ANALYSIS_SYSTEM_PROMPT,
            user_message,
            4096,
        )

        logger.info(f"[Phase 1] 컨텍스트 가이드 생성 완료 ({len(guide)} chars)")
        logger.debug(f"[Phase 1] 가이드 내용:\n{guide[:500]}...")
        return guide

    # ─── Phase 2: 배치 교정 ───

    async def review_batch(
        self,
        ko_texts: list[str],
        ja_texts: list[str],
        context_guide: str,
        start_index: int = 1,
        line_hints: list[dict[str, str]] | None = None,
    ) -> list[str]:
        lines = []
        for i, (ko, ja) in enumerate(zip(ko_texts, ja_texts, strict=True)):
            idx = start_index + i
            hint = line_hints[i] if line_hints and i < len(line_hints) else {}
            line_type = (hint.get("line_type") or "speech").strip()
            ko_clean = re.sub(r"\s+", " ", ko).strip()
            ja_clean = re.sub(r"\s+", " ", ja).strip()
            lines.append(f"{idx}|{line_type}|{ko_clean}|{ja_clean}")
        lines_text = "\n".join(lines)

        system_prompt = REVIEW_SYSTEM_TEMPLATE.format(context_guide=context_guide)
        user_message = REVIEW_USER_TEMPLATE.format(lines=lines_text)

        reviewed = await self._call_and_parse_review(
            system_prompt,
            user_message,
            ko_texts,
            ja_texts,
            start_index,
        )
        from ..translation.base import is_japanese_original
        return [original if is_japanese_original(original) else
                (translated if re.sub(r"\s+", " ", edited).strip() == re.sub(r"\s+", " ", original).strip()
                 and re.sub(r"\s+", " ", translated).strip() != re.sub(r"\s+", " ", original).strip() else edited)
                for original, translated, edited in zip(ko_texts, ja_texts, reviewed, strict=True)]

    # ─── 전체 플로우: KO+JA 교정 ───

    async def review_srt_file(
        self,
        ko_srt_path: Path,
        ja_srt_path: Path,
        output_path: Path,
        context_hint: str = "",
        batch_size: int = 30,
        on_status: callable = None,
        line_hints: list[dict[str, str]] | None = None,
    ) -> Path:
        ko_content = ko_srt_path.read_text(encoding="utf-8")
        ja_content = ja_srt_path.read_text(encoding="utf-8")
        ko_subs = list(srt.parse(self._strip_srt_metadata_header(ko_content)))
        ja_subs = list(srt.parse(self._strip_srt_metadata_header(ja_content)))

        if len(ko_subs) != len(ja_subs):
            logger.warning(
                f"자막 수 불일치: KO={len(ko_subs)}, JA={len(ja_subs)}. "
                "일본어 줄은 모두 보존하고 같은 인덱스의 한국어 원문만 대조합니다."
            )

        ko_by_index = {sub.index: sub for sub in ko_subs}
        total = len(ja_subs)
        logger.info(f"교정 시작: {total}개 자막")

        if on_status:
            on_status("analyzing", "전체 문맥 분석 중...")

        context_guide = _with_glossary(await self.analyze_context(ko_subs, context_hint), context_hint)

        if on_status:
            on_status("reviewing", f"AI 교정 시작 (0/{total})")

        reviewed_subs: list[srt.Subtitle] = []
        total_batches = (total + batch_size - 1) // batch_size
        batch_starts = list(range(0, total, batch_size))

        async def worker(batch_idx: int):
            batch_num = batch_idx // batch_size + 1
            batch_end = min(batch_idx + batch_size, total)
            batch_ja = ja_subs[batch_idx:batch_end]
            if len(ko_subs) == len(ja_subs):
                ko_texts = [sub.content for sub in ko_subs[batch_idx:batch_end]]
            else:
                ko_texts = [
                    ko_by_index.get(sub.index).content if sub.index in ko_by_index else ""
                    for sub in batch_ja
                ]
            ja_texts = [sub.content for sub in batch_ja]
            logger.info(f"[Phase 2] 배치 {batch_num}/{total_batches} 교정 중 ({len(ko_texts)}개)")
            return await self.review_batch(
                ko_texts=ko_texts,
                ja_texts=ja_texts,
                context_guide=context_guide,
                start_index=batch_idx + 1,
                line_hints=line_hints[batch_idx:batch_end] if line_hints else None,
            )

        async def commit(batch_idx: int, reviewed_texts):
            batch_end = min(batch_idx + batch_size, total)
            for sub_ja, reviewed_text in zip(
                ja_subs[batch_idx:batch_end], reviewed_texts, strict=True
            ):
                reviewed_subs.append(srt.Subtitle(
                    index=sub_ja.index,
                    start=sub_ja.start,
                    end=sub_ja.end,
                    content=reviewed_text,
                ))
            if on_status:
                on_status("reviewing", f"AI 교정 중 ({batch_end}/{total})")

        await _run_batch_waves(
            batch_starts, _batch_concurrency(self), worker, commit
        )

        atomic_write_text(output_path, srt.compose(reviewed_subs, reindex=False))
        logger.info(f"교정 완료: {output_path.name} ({len(reviewed_subs)}개 자막)")
        return output_path

    # ═══════════════════════════════════════════════════════════
    # JA-only 모드: 일본어 단독 교정
    # ═══════════════════════════════════════════════════════════

    async def analyze_context_ja_only(
        self,
        ja_subtitles: list[srt.Subtitle],
        context_hint: str = "",
    ) -> str:
        logger.info(f"[Phase 1 JA-only] 문맥 분석 시작 ({len(ja_subtitles)}개 자막)")

        ja_texts = [sub.content for sub in ja_subtitles]
        ja_text = self._compress_for_analysis(ja_texts)

        hint_section = ""
        if context_hint:
            hint_section = f"ユーザーが提供したヒント:\n{context_hint}\n"

        user_message = JA_ONLY_ANALYSIS_USER_TEMPLATE.format(
            hint_section=hint_section,
            ja_text=ja_text,
        )

        guide = await self._invoke_api(
            JA_ONLY_ANALYSIS_SYSTEM_PROMPT,
            user_message,
            4096,
        )

        logger.info(f"[Phase 1 JA-only] 컨텍스트 가이드 생성 완료 ({len(guide)} chars)")
        logger.debug(f"[Phase 1 JA-only] 가이드 내용:\n{guide[:500]}...")
        return guide

    async def review_batch_ja_only(
        self,
        ja_texts: list[str],
        context_guide: str,
        start_index: int = 1,
    ) -> list[str]:
        lines = []
        for i, ja in enumerate(ja_texts):
            idx = start_index + i
            ja_clean = re.sub(r"\s+", " ", ja).strip()
            lines.append(f"{idx}|{ja_clean}")
        lines_text = "\n".join(lines)

        system_prompt = JA_ONLY_REVIEW_SYSTEM_TEMPLATE.format(context_guide=context_guide)
        user_message = JA_ONLY_REVIEW_USER_TEMPLATE.format(lines=lines_text)

        return await self._call_and_parse_review(
            system_prompt,
            user_message,
            ja_texts,
            ja_texts,
            start_index,
        )

    async def review_srt_file_ja_only(
        self,
        ja_srt_path: Path,
        output_path: Path,
        context_hint: str = "",
        batch_size: int = 30,
        on_status: callable = None,
    ) -> Path:
        ja_content = ja_srt_path.read_text(encoding="utf-8")
        ja_subs = list(srt.parse(self._strip_srt_metadata_header(ja_content)))

        total = len(ja_subs)
        logger.info(f"[JA-only] 교정 시작: {total}개 자막")

        if on_status:
            on_status("analyzing", "[JA-only] 전체 문맥 분석 중...")

        context_guide = _with_glossary(
            await self.analyze_context_ja_only(ja_subs, context_hint), context_hint
        )

        if on_status:
            on_status("reviewing", f"[JA-only] AI 교정 시작 (0/{total})")

        reviewed_subs: list[srt.Subtitle] = []
        total_batches = (total + batch_size - 1) // batch_size
        batch_starts = list(range(0, total, batch_size))

        async def worker(batch_idx: int):
            batch_num = batch_idx // batch_size + 1
            batch_end = min(batch_idx + batch_size, total)
            ja_texts = [sub.content for sub in ja_subs[batch_idx:batch_end]]
            logger.info(f"[JA-only Phase 2] 배치 {batch_num}/{total_batches} 교정 중 ({len(ja_texts)}개)")
            return await self.review_batch_ja_only(
                ja_texts=ja_texts,
                context_guide=context_guide,
                start_index=batch_idx + 1,
            )

        async def commit(batch_idx: int, reviewed_texts):
            batch_end = min(batch_idx + batch_size, total)
            for sub_ja, reviewed_text in zip(
                ja_subs[batch_idx:batch_end], reviewed_texts, strict=True
            ):
                reviewed_subs.append(srt.Subtitle(
                    index=sub_ja.index,
                    start=sub_ja.start,
                    end=sub_ja.end,
                    content=reviewed_text,
                ))
            if on_status:
                on_status("reviewing", f"[JA-only] AI 교정 중 ({batch_end}/{total})")

        await _run_batch_waves(
            batch_starts, _batch_concurrency(self), worker, commit
        )

        atomic_write_text(output_path, srt.compose(reviewed_subs, reindex=False))
        logger.info(f"[JA-only] 교정 완료: {output_path.name} ({len(reviewed_subs)}개 자막)")
        return output_path

    # ═══════════════════════════════════════════════════════════
    # 한국어 STT 보정 (KO Correction)
    # ═══════════════════════════════════════════════════════════

    async def analyze_ko_context(
        self,
        ko_subtitles: list[srt.Subtitle],
        context_hint: str = "",
    ) -> str:
        logger.info(f"[KO Phase 1] 한국어 STT 문맥 분석 시작 ({len(ko_subtitles)}개 자막)")

        ko_texts = [sub.content for sub in ko_subtitles]
        ko_text = self._compress_for_analysis(ko_texts)

        hint_section = ""
        if context_hint:
            hint_section = f"ユーザーが提供したヒント:\n{context_hint}\n"

        user_message = KO_ANALYSIS_USER_TEMPLATE.format(
            hint_section=hint_section,
            ko_text=ko_text,
        )

        guide = await self._invoke_api(
            KO_ANALYSIS_SYSTEM_PROMPT,
            user_message,
            4096,
        )

        logger.info(f"[KO Phase 1] 컨텍스트 가이드 생성 완료 ({len(guide)} chars)")
        return guide

    async def correct_ko_batch(
        self,
        ko_texts: list[str],
        context_guide: str,
        start_index: int = 1,
        line_hints: list[dict[str, str]] | None = None,
    ) -> list[str]:
        lines = []
        for i, ko in enumerate(ko_texts):
            idx = start_index + i
            hint = line_hints[i] if line_hints and i < len(line_hints) else {}
            line_type = (hint.get("line_type") or "speech").strip()
            ko_clean = re.sub(r"\s+", " ", ko).strip()
            lines.append(f"{idx}|{line_type}|{ko_clean}")
        lines_text = "\n".join(lines)

        context_section = f"=== コンテキストガイド ===\n{context_guide}" if context_guide else ""
        user_message = KO_CORRECTION_USER_TEMPLATE.format(
            context_section=context_section,
            lines=lines_text,
        )

        corrected = await self._call_and_parse_review(
            KO_CORRECTION_SYSTEM_PROMPT,
            user_message,
            ko_texts,
            ko_texts,
            start_index,
        )
        # The Korean corrector has no authority to rewrite foreign dialogue.
        return [edited if re.search(r"[가-힣]", original) else original
                for original, edited in zip(ko_texts, corrected, strict=True)]

    async def correct_ko_srt(
        self,
        ko_srt_path: Path,
        output_path: Path,
        context_hint: str = "",
        batch_size: int = 30,
        on_status: callable = None,
        line_hints: list[dict[str, str]] | None = None,
    ) -> Path:
        ko_content = ko_srt_path.read_text(encoding="utf-8")
        ko_subs = list(srt.parse(self._strip_srt_metadata_header(ko_content)))

        # 비정상적으로 긴 자막 라인(STT 루프 오류 등)에 대한 안전 장치로 자막 길이를 제한합니다.
        for sub in ko_subs:
            if len(sub.content) > 150:
                logger.warning(
                    f"[Sanity Check] 보정 입력 자막 {sub.index}이 깁니다 ({len(sub.content)}자). 원문을 보존합니다."
                )

        total = len(ko_subs)
        logger.info(f"[KO Correction] 한국어 보정 시작: {total}개 자막")

        if on_status:
            on_status("reviewing_ko", "한국어 STT 문맥 분석 중...")

        context_guide = await self.analyze_ko_context(ko_subs, context_hint)

        if on_status:
            on_status("reviewing_ko", f"한국어 보정 시작 (0/{total})")

        corrected_subs: list[srt.Subtitle] = []
        total_batches = (total + batch_size - 1) // batch_size
        batch_starts = list(range(0, total, batch_size))

        async def worker(batch_idx: int):
            batch_num = batch_idx // batch_size + 1
            batch_end = min(batch_idx + batch_size, total)
            ko_texts = [sub.content for sub in ko_subs[batch_idx:batch_end]]
            logger.info(
                f"[KO Phase 2] 배치 {batch_num}/{total_batches} "
                f"보정 중 ({len(ko_texts)}개)"
            )
            return await self.correct_ko_batch(
                ko_texts=ko_texts,
                context_guide=context_guide,
                start_index=batch_idx + 1,
                line_hints=line_hints[batch_idx:batch_end] if line_hints else None,
            )

        async def commit(batch_idx: int, corrected_texts):
            batch_end = min(batch_idx + batch_size, total)
            for sub_ko, corrected_text in zip(
                ko_subs[batch_idx:batch_end], corrected_texts, strict=True
            ):
                if len(corrected_text) > 150:
                    logger.warning(
                        f"[Sanity Check] 보정 결과 {sub_ko.index}이 깁니다 ({len(corrected_text)}자). 원문을 보존합니다."
                    )
                    corrected_text = sub_ko.content
                corrected_subs.append(srt.Subtitle(
                    index=sub_ko.index,
                    start=sub_ko.start,
                    end=sub_ko.end,
                    content=corrected_text,
                ))
            if on_status:
                on_status("reviewing_ko", f"한국어 보정 중 ({batch_end}/{total})")

        await _run_batch_waves(
            batch_starts, _batch_concurrency(self), worker, commit
        )

        atomic_write_text(output_path, srt.compose(corrected_subs, reindex=False))
        logger.info(f"[KO Correction] 보정 완료: {output_path.name} ({len(corrected_subs)}개 자막)")
        return output_path
