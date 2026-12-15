"""The bounded waits of the tests: poll a condition until it holds."""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

POLL_SECONDS: Final = 0.05
# How long a started process may take to end.
ENDS_WITHIN_SECONDS: Final = 60


def wait_until(
    condition: Callable[[], bool], seconds: float, *, poll_seconds: float = POLL_SECONDS
) -> bool:
    """Whether `condition` holds within `seconds`."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(poll_seconds)
    return condition()


async def until[Result](
    attempt: Callable[[], Awaitable[Result | None]],
    *,
    poll_seconds: float = POLL_SECONDS,
) -> Result:
    """The first result `attempt` gives other than None; the caller bounds the wait."""
    while True:
        result = await attempt()
        if result is not None:
            return result
        await asyncio.sleep(poll_seconds)
