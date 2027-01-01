"""Following a server event stream from this (NiceGUI) server, never from the browser: the streams
need the bearer token, and tokens stay server-side.

`EventFeed` keeps one stream open in a background task: it refreshes the token like any other
request, reconnects with exponential backoff (and jitter) when the connection drops, and stops
for good when the stream says `gone`, the session has ended, or `stop()` is called.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
from collections.abc import AsyncGenerator, Awaitable, Callable

from .api import ApiError, ServerEvent, SignInRequired

log = logging.getLogger(__name__)

type Handler[T] = Callable[[T], Awaitable[None] | None]


async def _call[T](handler: Handler[T] | None, value: T) -> None:
    if handler is None:
        return
    result = handler(value)
    if result is not None:
        await result


def _permanent(exc: ApiError) -> bool:
    """Errors that trying again won't fix: forbidden, not found, bad request."""
    return 400 <= exc.status < 500 and exc.status not in (408, 425, 429)


class EventFeed:
    def __init__(
        self,
        connect: Callable[[], AsyncGenerator[ServerEvent, None]],
        on_event: Handler[ServerEvent],
        *,
        on_open: Handler[bool] | None = None,
        on_error: Handler[ApiError] | None = None,
        on_end: Handler[ApiError | None] | None = None,
        initial_backoff: float = 1.0,
        max_backoff: float = 30.0,
    ) -> None:
        """`connect` opens the stream (e.g. `api.job_events`). `on_open(reconnected)` runs each
        time it is connected; `on_error` when the connection fails and will be tried again;
        `on_end` once the feed stops by itself (with the error, or None for `gone`)."""
        self._connect = connect
        self._on_event = on_event
        self._on_open = on_open
        self._on_error = on_error
        self._on_end = on_end
        self.initial_backoff = initial_backoff
        self.max_backoff = max_backoff
        self._task: asyncio.Task[None] | None = None
        self.connected = False
        self.connections = 0  # how many times the stream has been (re)opened

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def start(self) -> None:
        """Start following the stream (does nothing if it already is)."""
        if not self.running:
            self._task = asyncio.create_task(self._run(), name="echobook event feed")

    async def stop(self) -> None:
        """Close the stream and wait until it is closed."""
        task, self._task = self._task, None
        if task is None or task.done():
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    async def _run(self) -> None:
        backoff = self.initial_backoff
        try:
            while True:
                try:
                    if await self._follow():
                        await _call(self._on_end, None)
                        return
                except SignInRequired as exc:
                    await _call(self._on_end, exc)
                    return
                except ApiError as exc:
                    if _permanent(exc):
                        await _call(self._on_end, exc)
                        return
                    await _call(self._on_error, exc)
                except Exception:  # a bug in a handler must not end live updates
                    log.exception("event feed handler failed")
                if self.connected:  # it had been working: try again soon
                    backoff = self.initial_backoff
                self.connected = False
                await asyncio.sleep(backoff * random.uniform(0.8, 1.2))
                backoff = min(backoff * 2, self.max_backoff)
        finally:
            self.connected = False

    async def _follow(self) -> bool:
        """Follow one connection. True when the stream said `gone` (don't reconnect)."""
        async with contextlib.aclosing(self._connect()) as stream:
            async for event in stream:
                if event.event == "open":
                    self.connected = True
                    self.connections += 1
                    await _call(self._on_open, self.connections > 1)
                elif event.event == "gone":
                    return True
                else:
                    await _call(self._on_event, event)
        return False
