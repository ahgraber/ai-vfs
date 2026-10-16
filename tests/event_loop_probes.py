"""Probes that show whether the host event loop keeps running while a call is in progress."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
import contextlib
from dataclasses import dataclass
from typing import Any


@dataclass
class Heartbeat:
    """The number of times the heartbeat task has run on the host event loop."""

    ticks: int = 0


@contextlib.asynccontextmanager
async def heartbeat(*, interval: float = 0.01) -> AsyncIterator[Heartbeat]:
    """Run a task that counts a tick every ``interval`` seconds until the block exits."""
    beat = Heartbeat()

    async def tick() -> None:
        while True:
            beat.ticks += 1
            await asyncio.sleep(interval)

    task = asyncio.create_task(tick())
    try:
        yield beat
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


def ticks_during_calls(
    beat: Heartbeat, *, method: Callable[..., Awaitable[Any]], delay: float = 0.2
) -> tuple[Callable[..., Awaitable[Any]], list[int]]:
    """Wrap ``method`` so each call waits ``delay`` seconds, then runs it.

    Returns the wrapper and a list that gets, for each call, the ticks counted during its wait.
    A blocked host event loop counts none.
    """
    during: list[int] = []

    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        start = beat.ticks
        await asyncio.sleep(delay)
        during.append(beat.ticks - start)
        return await method(*args, **kwargs)

    return wrapper, during
