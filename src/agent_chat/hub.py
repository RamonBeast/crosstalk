"""In-process coordination: long-poll waiters, SSE subscribers, presence counters, sweeper, rate limit
(PLAN.md §3, §7 "Hub design", §4.7).

Everything here runs on the event-loop thread. One ``asyncio.Condition`` is notified on every
published event; waiters re-check their own pending state with ``Service.pending``.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections import Counter, deque
from collections.abc import Callable, Iterable

from .config import Config
from .service import Event, PresenceChange, Service, User

log = logging.getLogger(__name__)

SSEItem = Event | PresenceChange | None
"""Items put on an SSE subscriber queue. ``None`` means "server shutting down, close the stream"."""


class RateLimiter:
    """Sliding-window limiter: at most ``limit`` hits per ``window`` seconds per user (§6.1 "Limits").

    ``limit <= 0`` disables limiting. ``clock`` returns monotonic seconds (injectable for tests).
    """

    def __init__(self, limit: int, window: float = 60.0, clock: Callable[[], float] = time.monotonic) -> None:
        self.limit = limit
        self.window = window
        self.clock = clock
        self.hits: dict[int, deque[float]] = {}

    def allow(self, user_id: int) -> bool:
        """Record a hit and return True if the user is under the limit; return False (recording
        nothing) if ``limit`` hits already happened within the last ``window`` seconds."""
        raise NotImplementedError


class Hub:
    """Wakes long-poll waiters, fans events out to SSE queues, tracks presence counters, runs the
    presence sweeper and holds the rate limiter.

    ``waiting`` / ``sse`` are the same Counter objects as ``service.presence.waiting`` / ``.sse``.
    """

    def __init__(self, service: Service, config: Config) -> None:
        self.service = service
        self.config = config
        self.cond = asyncio.Condition()
        self.waiting: Counter[int] = service.presence.waiting
        self.sse: Counter[int] = service.presence.sse
        self.subscribers: dict[int, set[asyncio.Queue[SSEItem]]] = {}
        self.rate = RateLimiter(config.rate_limit, config.rate_window)
        self.closing = False
        self._sweeper: asyncio.Task[None] | None = None

    # -- lifecycle ----------------------------------------------------------------------------------

    async def start(self) -> None:
        """Start the presence sweeper task (period ``config.sweep_interval``)."""
        self.closing = False
        self._sweeper = asyncio.create_task(self._sweep_loop(), name="presence-sweeper")

    async def stop(self) -> None:
        """Graceful shutdown (§14 phase 9): stop the sweeper, wake all waiters, close all SSE streams."""
        self.closing = True
        if self._sweeper is not None:
            self._sweeper.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._sweeper
            self._sweeper = None
        async with self.cond:
            self.cond.notify_all()
        for queues in self.subscribers.values():
            for queue in queues:
                queue.put_nowait(None)

    async def _sweep_loop(self) -> None:
        while True:
            await asyncio.sleep(self.config.sweep_interval)
            try:
                await self.sweep_once()
            except Exception:
                log.exception("presence sweep failed")

    async def sweep_once(self) -> list[Event]:
        """Run ``service.sweep_presence()`` and publish the resulting leave events."""
        raise NotImplementedError

    # -- events -------------------------------------------------------------------------------------

    async def publish(self, events: Iterable[Event]) -> None:
        """Called after events are committed: put each event on the queues of subscribers who are active
        members of its channel (they filter visibility via ``service.view``), then ``notify_all`` waiters.
        No-op for an empty iterable.
        """
        raise NotImplementedError

    async def wait(
        self, user: User, *, channel: str | None = None, all: bool = False, timeout: float
    ) -> bool:
        """Block until ``service.pending(user, channel, all)`` is true or ``timeout`` seconds pass
        (§6.3 GET /wait steps 1-2). Returns True if something is pending, False on timeout or shutdown.

        While blocked the user counts as waiting (``waiting[user.id]`` incremented, decremented in a
        ``finally`` so a cancelled/disconnected request registers nothing); presence changes are
        broadcast on the 0↔1 transitions. Does not touch ``last_seen_at`` (the HTTP layer does).
        """
        raise NotImplementedError

    # -- SSE ----------------------------------------------------------------------------------------

    def subscribe(self, user: User) -> asyncio.Queue[SSEItem]:
        """Register an SSE connection for ``user``: new queue, ``sse[user.id] += 1``, presence broadcast
        on the 0→1 transition. The caller must ``unsubscribe`` in a ``finally``."""
        raise NotImplementedError

    def unsubscribe(self, user: User, queue: asyncio.Queue[SSEItem]) -> None:
        """Remove the queue, ``sse[user.id] -= 1`` (deleting zero entries), presence broadcast on 1→0."""
        raise NotImplementedError

    def broadcast_presence(self, user_id: int) -> None:
        """Push ``service.presence_of(user_id)`` changes to subscribers active in those channels."""
        raise NotImplementedError
