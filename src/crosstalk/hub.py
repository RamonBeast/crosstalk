"""In-process coordination: long-poll waiters, SSE subscribers, presence counters, sweeper, rate limit
(PLAN.md §3, §7 "Hub design", §4.7).

Everything here runs on the event-loop thread. One ``asyncio.Condition`` is notified on every
published event; waiters re-check their own pending state with ``Service.pending``.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sqlite3
import time
from collections import Counter, deque
from collections.abc import Callable, Iterable

from . import db
from .config import Config
from .service import Event, NotesResult, PresenceChange, Service, User

log = logging.getLogger(__name__)

SSEItem = Event | PresenceChange | NotesResult | None
"""Items put on an SSE subscriber queue. ``None`` means "close the stream" (server shutting down, or the
subscriber was dropped because its queue was full)."""

Full = list[tuple[int, asyncio.Queue[SSEItem]]]
"""Subscribers whose queue was full on a put: ``(user_id, queue)``, dropped by ``Hub._drop_full``."""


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
        if self.limit <= 0:
            return True
        now = self.clock()
        hits = self.hits.setdefault(user_id, deque())
        while hits and hits[0] <= now - self.window:
            hits.popleft()
        if len(hits) >= self.limit:
            return False
        hits.append(now)
        return True

    def refund(self, user_id: int) -> None:
        """Forget the user's most recent hit (the HTTP layer calls this when the send it allowed was then
        rejected, e.g. empty text), so only messages actually posted count against the limit."""
        hits = self.hits.get(user_id)
        if hits:
            hits.pop()


class Hub:
    """Wakes long-poll waiters, fans events out to SSE queues, tracks presence counters, runs the
    presence sweeper and holds the rate limiter.

    ``waiting`` / ``sse`` are the same Counter objects as ``service.presence.waiting`` / ``.sse``.
    SSE queues hold at most ``config.sse_queue_max`` items; a subscriber whose queue is full when the
    hub puts an item is dropped (see ``_drop_full``).
    """

    def __init__(self, service: Service, config: Config) -> None:
        self.service = service
        self.config = config
        self.cond = asyncio.Condition()
        self.waiting: Counter[int] = service.presence.waiting
        self.sse: Counter[int] = service.presence.sse
        self.subscribers: dict[int, set[asyncio.Queue[SSEItem]]] = {}
        self.stops: dict[int, set[asyncio.Event]] = {}  # each open long-poll's ``stop``, for ``kick``
        self.rate = RateLimiter(config.rate_limit, config.rate_window)
        self.closing = False
        self._sweeper: asyncio.Task[None] | None = None

    # -- lifecycle ----------------------------------------------------------------------------------

    async def start(self) -> None:
        """Start the presence sweeper task (period ``config.sweep_interval``); it also checkpoints the WAL."""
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
                _close(queue)

    async def _sweep_loop(self) -> None:
        while True:
            await asyncio.sleep(self.config.sweep_interval)
            try:
                await self.sweep_once()
            except Exception:
                log.exception("presence sweep failed")
            try:
                db.checkpoint(self.service.conn)
            except sqlite3.Error:
                log.exception("WAL checkpoint failed")

    async def sweep_once(self) -> list[Event]:
        """Run ``service.sweep_presence()`` and publish the resulting leave events."""
        events = self.service.sweep_presence()
        await self.publish(events)
        return events

    # -- events -------------------------------------------------------------------------------------

    async def publish(self, events: Iterable[Event]) -> None:
        """Called after events are committed: put each event on the queues of subscribers who are active
        members of its channel (they filter visibility via ``service.view``), then ``notify_all`` waiters.
        No-op for an empty iterable.
        """
        events = list(events)
        if not events:
            return
        # Queue puts happen synchronously, before the first await, so live events reach every queue in
        # commit order (the SSE stream relies on ascending seqs to drop replay duplicates).
        full: Full = []
        for event in events:
            for user_id, queues in self.subscribers.items():
                if queues and self.service.is_active(event.channel, user_id):
                    for queue in queues:
                        _offer(user_id, queue, event, full)
        self._drop_full(full)
        await self.notify()

    def publish_notes(self, result: NotesResult) -> None:
        """After a notes change: put the owner's notes on the queues of the owner and of every operator
        (§6.3 /events, §4.10); nobody else gets them."""
        full: Full = []
        for user_id, queues in self.subscribers.items():
            if queues and (user_id == result.user.id or self.service.is_operator(user_id)):
                for queue in queues:
                    _offer(user_id, queue, result, full)
        self._drop_full(full)

    async def notify(self) -> None:
        """Wake every long-poll waiter so it re-checks its own state (new event, disconnect, shutdown)."""
        async with self.cond:
            self.cond.notify_all()

    async def wait(
        self,
        user: User,
        *,
        channel: str | None = None,
        all: bool = False,
        events: bool = False,
        timeout: float,
        stop: asyncio.Event | None = None,
    ) -> bool:
        """Block until ``service.pending(user, channel, all, events)`` is true or ``timeout`` seconds
        pass (§6.3 GET /wait steps 1-2). Returns True if something is pending, False on timeout or
        shutdown.

        While blocked the user counts as waiting (``waiting[user.id]`` incremented, decremented in a
        ``finally`` so a cancelled/disconnected request registers nothing); presence changes are
        broadcast on the 0↔1 transitions. Does not touch ``last_seen_at`` (the HTTP layer does).

        ``stop`` (optional): when set (the HTTP layer sets it when the client disconnects, ``kick`` when
        the user is kicked, then ``notify``), the wait ends at its next wake-up and returns False unless
        something is pending. The caller must check ``stop`` itself before reading.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, timeout)
        if stop is None:
            stop = asyncio.Event()
        stops = self.stops.setdefault(user.id, set())
        stops.add(stop)
        self.waiting[user.id] += 1
        if self.waiting[user.id] == 1:
            self.broadcast_presence(user.id)
        try:
            async with self.cond:
                while True:
                    if self.service.pending(user, channel, all, events):
                        return True
                    if self.closing or stop.is_set():
                        return False
                    remaining = deadline - loop.time()
                    if remaining <= 0:
                        return False
                    try:
                        await asyncio.wait_for(self.cond.wait(), remaining)
                    except TimeoutError:
                        return self.service.pending(user, channel, all, events)
        finally:
            # No await between here and the caller's next statement, so the HTTP layer can touch the
            # user before the sweeper could see them as neither waiting nor recently active.
            stops.discard(stop)
            if not stops and self.stops.get(user.id) is stops:
                del self.stops[user.id]
            self.waiting[user.id] -= 1
            if self.waiting[user.id] <= 0:
                del self.waiting[user.id]
                self.broadcast_presence(user.id)

    async def kick(self, user_id: int) -> None:
        """End every open /wait and SSE stream of a user who was just kicked (§4.11). Their token is
        already revoked, so the HTTP layer answers those waits with 401 and doesn't count the end of a
        stream as activity; with no connection left, their name can be reclaimed at once."""
        for stop in self.stops.get(user_id, ()):
            stop.set()
        full: Full = []
        for queue in list(self.subscribers.get(user_id, ())):
            if self._remove(user_id, queue):
                self._broadcast_presence(user_id, full)
            _close(queue, discard=True)
        self._drop_full(full)
        await self.notify()

    # -- SSE ----------------------------------------------------------------------------------------

    def subscribe(self, user: User) -> asyncio.Queue[SSEItem]:
        """Register an SSE connection for ``user``: new queue, ``sse[user.id] += 1``, presence broadcast
        on the 0→1 transition. The caller must ``unsubscribe`` in a ``finally``."""
        queue: asyncio.Queue[SSEItem] = asyncio.Queue(maxsize=max(1, self.config.sse_queue_max))
        self.subscribers.setdefault(user.id, set()).add(queue)
        self.sse[user.id] += 1
        if self.sse[user.id] == 1:
            self.broadcast_presence(user.id)
        return queue

    def unsubscribe(self, user: User, queue: asyncio.Queue[SSEItem]) -> None:
        """Remove the queue, ``sse[user.id] -= 1`` (deleting zero entries), presence broadcast on 1→0.
        A no-op for a queue that is no longer subscribed (already unsubscribed, or dropped when full)."""
        if self._remove(user.id, queue):
            self.broadcast_presence(user.id)

    def broadcast_presence(self, user_id: int) -> None:
        """Push ``service.presence_of(user_id)`` changes to subscribers active in those channels."""
        full: Full = []
        self._broadcast_presence(user_id, full)
        self._drop_full(full)

    def _broadcast_presence(self, user_id: int, full: Full) -> None:
        if not self.subscribers:
            return
        for change in self.service.presence_of(user_id):
            for subscriber, queues in self.subscribers.items():
                if queues and self.service.is_active(change.channel, subscriber):
                    for queue in queues:
                        _offer(subscriber, queue, change, full)

    def _remove(self, user_id: int, queue: asyncio.Queue[SSEItem]) -> bool:
        """Unregister ``queue`` and decrement ``sse``. Returns True on the 1→0 transition (the caller
        broadcasts presence); False also when the queue was not subscribed (nothing changes)."""
        queues = self.subscribers.get(user_id)
        if queues is None or queue not in queues:
            return False
        queues.discard(queue)
        if not queues:
            del self.subscribers[user_id]
        self.sse[user_id] -= 1
        if self.sse[user_id] > 0:
            return False
        del self.sse[user_id]
        return True

    def _drop_full(self, full: Full) -> None:
        """Drop subscribers whose queue was full (a stalled or very slow client): unregister the queue
        (``sse`` decremented, presence broadcast on 1→0), discard its backlog and put the ``None``
        sentinel so the stream ends at once. The browser reconnects with ``Last-Event-ID`` and the replay
        resends the events; the UI refetches ``/who`` on reconnect. The presence broadcast can fill
        further queues, which are dropped in turn."""
        while full:
            user_id, queue = full.pop()
            if queue not in self.subscribers.get(user_id, ()):
                continue  # already dropped (it filled up more than once in this batch)
            last = self._remove(user_id, queue)
            _close(queue, discard=True)
            log.warning("dropped SSE subscriber u%s: queue full (%d items)", user_id, queue.maxsize)
            if last:
                self._broadcast_presence(user_id, full)


def _offer(user_id: int, queue: asyncio.Queue[SSEItem], item: SSEItem, full: Full) -> None:
    """Put ``item`` on ``queue``; if the queue is full, record it in ``full`` for dropping instead."""
    try:
        queue.put_nowait(item)
    except asyncio.QueueFull:
        full.append((user_id, queue))


def _close(queue: asyncio.Queue[SSEItem], *, discard: bool = False) -> None:
    """End the stream reading ``queue`` with the ``None`` sentinel. The backlog is kept (sent before the
    stream ends) unless ``discard`` is set or there is no room for the sentinel."""
    if discard or queue.full():
        while not queue.empty():
            queue.get_nowait()
    queue.put_nowait(None)
