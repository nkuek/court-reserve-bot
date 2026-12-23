"""Background loops that run a coroutine on a fixed interval for as long as the bot runs."""

import asyncio
import logging
from collections.abc import Awaitable, Callable

log = logging.getLogger(__name__)


class Loop:
    """Runs coro at once on start, then every interval. Runs never overlap: a run that outlasts the interval delays the next."""

    def __init__(self, coro: Callable[[], Awaitable[None]], seconds: float):
        self.coro = coro
        self.seconds = seconds
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        """Start on the running event loop. Call once, or after the last run was cancelled."""
        if self.is_running():
            raise RuntimeError(f"{self.coro.__name__} is already running")
        self._task = asyncio.create_task(self._run(), name=self.coro.__name__)

    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def _run(self) -> None:
        clock = asyncio.get_running_loop().time
        while True:
            started = clock()
            try:
                await self.coro()
            except Exception:
                # One bad run must not end the loop, or bookings and posts would stop until a restart.
                log.exception(f"{self.coro.__name__} failed, next run in {self.seconds:g}s")
            await asyncio.sleep(max(0.0, self.seconds - (clock() - started)))


def every(*, seconds: float = 0, minutes: float = 0, hours: float = 0) -> Callable[[Callable[[], Awaitable[None]]], Loop]:
    """Decorator that turns a coroutine function into a Loop with this interval."""
    return lambda coro: Loop(coro, seconds + 60 * minutes + 3600 * hours)
