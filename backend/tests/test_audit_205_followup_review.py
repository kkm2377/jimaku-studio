"""2.0.5 후속: 교정 응답이 범위 안에서 한 칸씩 밀린 경우의 감지 회귀 테스트."""

from __future__ import annotations

import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from app.services.review.ollama import (
    OllamaReviewEngine,
    _detect_shifted_review,
)

ORIGINALS = [
    "今日は天気がとてもいいですね",
    "昨日の夜に友達と映画を見ました",
    "駅まで歩いて十五分ぐらいかかります",
    "この料理は本当に美味しいと思います",
    "来週の会議の資料を準備しておいてください",
    "電車が遅れているので少し遅刻します",
    "週末に家族で温泉旅行に行く予定です",
    "新しいパソコンを買おうか迷っています",
]


def _as_response(texts: list[str], start: int = 0) -> dict[int, str]:
    return {start + i: text for i, text in enumerate(texts)}


class ShiftedReviewDetectionTests(unittest.TestCase):
    def test_뒤_줄_교정문이_앞_번호에_온_응답을_잡는다(self) -> None:
        # 번호 k 에 원래 k+1 번 줄의 교정문이 들어간 경우(한 줄이 빠진 응답)
        reviewed = _as_response([
            "昨日の夜、友達と映画を見ました",
            "駅まで歩いて十五分ほどかかります",
            "この料理は本当に美味しいと思います。",
            "来週の会議の資料を準備しておいてください。",
            "電車が遅れているので、少し遅刻します",
        ])
        self.assertEqual(_detect_shifted_review(reviewed, ORIGINALS), 1)

    def test_앞_줄_교정문이_뒤_번호에_온_응답을_잡는다(self) -> None:
        # 번호 k 에 원래 k-1 번 줄의 교정문이 들어간 경우(한 줄이 끼어든 응답)
        reviewed = _as_response([
            "今日は天気がとてもいいですね。",
            "今日は天気がとてもいいですね",
            "昨日の夜、友達と映画を見ました",
            "駅まで歩いて十五分ほどかかります",
            "この料理は本当に美味しいと思います。",
        ])
        self.assertEqual(_detect_shifted_review(reviewed, ORIGINALS), -1)

    def test_문장을_조금_고친_정상_교정은_통과한다(self) -> None:
        reviewed = _as_response([text + "。" for text in ORIGINALS])
        self.assertEqual(_detect_shifted_review(reviewed, ORIGINALS), 0)

    def test_크게_고쳐_쓴_정상_교정은_통과한다(self) -> None:
        reviewed = _as_response([
            "本日は晴天に恵まれましたね",
            "昨晩は友人と映画鑑賞を楽しみました",
            "駅までは徒歩で十五分程度です",
            "こちらのお料理は格別においしいです",
            "来週の会議用の資料をご準備ください",
            "電車遅延のため遅れて到着します",
            "週末は家族みんなで温泉に出かけます",
            "新しいパソコンの購入を検討中です",
        ])
        self.assertEqual(_detect_shifted_review(reviewed, ORIGINALS), 0)

    def test_일부_줄만_돌려준_정상_응답은_통과한다(self) -> None:
        reviewed = {1: "昨日の夜、友達と映画を見ました", 4: "来週の会議の資料を準備してください", 6: "週末に家族で温泉旅行に行きます"}
        self.assertEqual(_detect_shifted_review(reviewed, ORIGINALS), 0)

    def test_반복_대사_구간은_판단하지_않는다(self) -> None:
        originals = ["ありがとうございます", "ありがとうございます！", "ありがとうございますね", "ありがとうございます。", "ありがとうございました"]
        reviewed = _as_response(["ありがとうございます！", "ありがとうございますね", "ありがとうございます。", "ありがとうございました", "ありがとうございます"])
        self.assertEqual(_detect_shifted_review(reviewed, originals), 0)

    def test_두_줄만_밀린_것처럼_보이면_통과한다(self) -> None:
        # 0, 1번만 뒤 줄 교정문이고 2번부터는 제 줄의 교정문이다. 3줄 미만이라 판단하지 않는다.
        reviewed = {
            0: "昨日の夜、友達と映画を見ました",
            1: "駅まで歩いて十五分ほどかかります",
            2: "駅まで歩いて十五分ほどかかります。",
            3: "この料理は本当に美味しいと思います。",
        }
        self.assertEqual(_detect_shifted_review(reviewed, ORIGINALS), 0)


class ShiftedReviewIntegrationTests(unittest.TestCase):
    def test_밀린_응답은_채택되지_않고_교정_전_번역이_남는다(self) -> None:
        engine = OllamaReviewEngine("http://127.0.0.1:11434", "gemma4:12b")
        ko = [f"원문{i}" for i in range(len(ORIGINALS))]
        shifted = "\n".join(
            f"{i + 1}|{text}"
            for i, text in enumerate([
                "昨日の夜、友達と映画を見ました",
                "駅まで歩いて十五分ほどかかります",
                "この料理は本当に美味しいと思います。",
                "来週の会議の資料を準備しておいてください。",
                "電車が遅れているので、少し遅刻します",
                "週末に家族で温泉旅行に行く予定です。",
            ])
        )
        engine._invoke_api = AsyncMock(return_value=shifted)
        with (
            patch("app.services.review.ollama.asyncio.sleep", new=AsyncMock()),
            self.assertRaisesRegex(RuntimeError, "하나도 파싱하지 못했습니다"),
        ):
            asyncio.run(engine._call_and_parse_review("system", "user", ko, ORIGINALS, 1))
        # 같은 처리 경로를 타므로 3회 재시도한다
        self.assertEqual(engine._invoke_api.await_count, 3)

    def test_이어진_정상_응답은_재시도_없이_채택된다(self) -> None:
        engine = OllamaReviewEngine("http://127.0.0.1:11434", "gemma4:12b")
        ko = [f"원문{i}" for i in range(len(ORIGINALS))]
        good = "\n".join(f"{i + 1}|{text}。" for i, text in enumerate(ORIGINALS))
        engine._invoke_api = AsyncMock(return_value=good)
        result = asyncio.run(engine._call_and_parse_review("system", "user", ko, ORIGINALS, 1))
        self.assertEqual(result, [text + "。" for text in ORIGINALS])
        self.assertEqual(engine._invoke_api.await_count, 1)


if __name__ == "__main__":
    unittest.main()
