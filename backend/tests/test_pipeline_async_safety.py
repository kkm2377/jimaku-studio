from __future__ import annotations

import asyncio
import unittest

from app.utils.aio import gather_or_cancel


class GatherOrCancelTests(unittest.TestCase):
    def test_sibling_is_cancelled_before_error_is_raised(self) -> None:
        sibling_state = {}

        async def slow() -> str:
            try:
                await asyncio.sleep(10)
                return "done"
            except asyncio.CancelledError:
                sibling_state["cancelled"] = True
                raise

        async def failing() -> str:
            await asyncio.sleep(0)
            raise RuntimeError("chunk failed")

        async def scenario() -> None:
            await gather_or_cancel(slow(), failing())

        with self.assertRaisesRegex(RuntimeError, "chunk failed"):
            asyncio.run(scenario())
        self.assertTrue(sibling_state.get("cancelled"))

    def test_results_keep_input_order(self) -> None:
        async def value(v: int) -> int:
            await asyncio.sleep(0.01 * (3 - v))
            return v

        self.assertEqual(asyncio.run(gather_or_cancel(value(1), value(2), value(3))), [1, 2, 3])


if __name__ == "__main__":
    unittest.main()
