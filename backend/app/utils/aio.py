"""asyncio 보조 함수."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from typing import TypeVar

T = TypeVar("T")


async def gather_or_cancel(*awaitables: Awaitable[T]) -> list[T]:
    """하나가 실패하면 나머지를 취소하고, 모두 끝난 뒤 예외를 다시 던집니다.

    ``asyncio.gather`` 는 실패한 형제를 취소하지 않습니다. 호출자의 ``finally`` 가
    엔진을 닫고 임시 파일을 지우는 동안 남은 요청(유료 API 포함)이 계속 돌지
    않게 합니다.
    """
    tasks = [asyncio.ensure_future(awaitable) for awaitable in awaitables]
    try:
        return await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
