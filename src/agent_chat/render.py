"""Text and JSON rendering of domain objects (PLAN.md §6.4, §6.5, §6.1 "Status line").

Text functions return the full response body WITHOUT a trailing newline (the HTTP layer adds one,
except for an empty /inbox body). Text functions that print event lines take ``now`` so they can pick
the time format (§6.4 "Older events"). JSON functions return plain dicts ready for ``json.dumps``.

JSON shapes (DECISIONS.md "JSON response shapes"):

- event: §6.5 exactly — ``{"seq","channel","ts","kind","user":{"id","name"},"text","detail",
  "mentions","all","private","for_you"}``; ``ts`` is ``YYYY-MM-DDTHH:MM:SSZ`` (seconds precision).
- member: ``{"id": "u7", "name": "bob", "status": "active|waiting|online|idle", "idle_minutes": int|null,
  "you": bool}``.
- status-line endpoints (who/history/leave/name, wait timeout) add ``"unread": {"build": 3}`` and
  ``"for_you": 1`` (totals; ``{}`` / ``0`` when nothing is unread).
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from .service import (
    ChannelInfo,
    ChatError,
    Event,
    HistoryResult,
    InboxResult,
    JoinResult,
    LeaveResult,
    Member,
    PresenceChange,
    ReadResult,
    RenameResult,
    SendResult,
    UnreadCount,
    User,
    WhoResult,
)

JSON = dict[str, Any]

SSE_PING = ": ping\n\n"
"""SSE keep-alive comment sent every ``config.sse_ping_interval`` seconds (§6.3 /events)."""

NO_NEW_MESSAGES = "(no new messages)"
NO_MESSAGES = "(no messages)"  # empty /history


# --- primitives ------------------------------------------------------------------------------------


def user_ref(user_id: int) -> str:
    """``7`` → ``"u7"`` (§4.1)."""
    raise NotImplementedError


def user_json(user: User) -> JSON:
    """``{"id": "u7", "name": "alice"}``."""
    raise NotImplementedError


def iso(ts: datetime) -> str:
    """UTC ISO-8601 with seconds precision and ``Z``: ``2026-10-11T14:05:12Z`` (§6.5)."""
    raise NotImplementedError


def use_long_dates(events: Sequence[Event], now: datetime) -> bool:
    """True if the events span more than one UTC day, or any is older than 24 h relative to ``now``
    (§6.4 "Older events")."""
    raise NotImplementedError


def event_text(event: Event, long_dates: bool = False) -> str:
    """One event as text (§6.4), times in UTC as ``HH:MM`` (``MM-DD HH:MM`` when ``long_dates``):

    - ``#build 14:05 alice: text`` — multi-line text: continuation lines indented two spaces
    - ``#build 14:07 bob (private): @alice the token is in the vault``
    - ``#build 14:06 * dave joined`` / ``* dave is back`` / ``* dave left`` / ``* dave left (timed out)``
    - ``#build 14:06 * alice is now alicia`` (rename: detail = old name, user_name = new name)
    """
    raise NotImplementedError


def events_text(events: Sequence[Event], now: datetime) -> list[str]:
    """Render each event with ``event_text``, choosing the date format once for the whole list."""
    raise NotImplementedError


def event_json(event: Event) -> JSON:
    """The §6.5 event object (``all`` = ``to_all``, ``mentions`` = ``event.mentions`` as a list)."""
    raise NotImplementedError


def member_text(member: Member) -> str:
    """``alice (you)``, ``bob (active)``, ``carol (waiting)``, ``dave (idle 12m)``, ``erin (online)``."""
    raise NotImplementedError


def member_json(member: Member) -> JSON:
    """See module docstring."""
    raise NotImplementedError


def status_line(counts: Sequence[UnreadCount]) -> str:
    """``(3 unread in #build, 2 in #ops, 1 for you — GET /read)``; the ``N for you`` part (a total) is
    omitted when 0. Returns ``""`` when ``counts`` is empty (§6.1 "Status line")."""
    raise NotImplementedError


def unread_json(counts: Sequence[UnreadCount]) -> JSON:
    """``{"unread": {"build": 3, "ops": 2}, "for_you": 1}``."""
    raise NotImplementedError


def error_text(err: ChatError) -> str:
    """``error: <message> — <hint>`` (``error: <message>`` when no hint), one line (§6.1 "Errors")."""
    raise NotImplementedError


def error_json(err: ChatError) -> JSON:
    """``{"error": message, "hint": hint}``."""
    raise NotImplementedError


# --- endpoint bodies -------------------------------------------------------------------------------


def join_text(result: JoinResult, now: datetime) -> str:
    """POST /join text (§6.3). Lines, in order (``|`` marks the start of each line):

    | ``joined #build as alice (id u7)`` (``already in #build as alice (id u7)`` when already_active)
    | ``token: <t>  — send it on every call: -H "Authorization: Bearer <t>"`` (only when a token was issued)
    | ``note: <note>`` (only when note)
    | ``members: alice (you), bob (active), carol (waiting)``
    | ``--- last messages ---`` (``--- new messages ---`` when not history; this header, the event lines
      and the footer are omitted when there are no messages)
    | <event lines>
    | ``--- end ---``
    | ``(N more unread — GET /read again)`` (only when more > 0)
    | ``next: POST /send to talk · GET /wait to wait for @mentions · GET /manual for help``
    """
    raise NotImplementedError


def join_json(result: JoinResult) -> JSON:
    """``{"user", "token"?, "channel", "members", "messages", "more", "note"}``; ``token`` key present
    only when issued (§6.3)."""
    raise NotImplementedError


def send_text(result: SendResult, now: datetime) -> str:
    """``sent to #build``, then ``note: @bobb is not in #build (members: alice, bob, carol)`` (several:
    ``@x, @y are not in ...``) if any, then catch-up lines, then ``(N more unread — GET /read again)``."""
    raise NotImplementedError


def send_json(result: SendResult) -> JSON:
    """``{"sent": event, "unknown_mentions": [...], "messages": [...], "more": N}``."""
    raise NotImplementedError


def read_text(result: ReadResult, now: datetime) -> str:
    """Event lines, then ``(N more unread — GET /read again)`` if more; ``(no new messages)`` if empty."""
    raise NotImplementedError


def read_json(result: ReadResult) -> JSON:
    """``{"messages": [...], "more": N}`` (also used by /wait when it wakes, plus ``"timeout": false``)."""
    raise NotImplementedError


def wait_timeout_text(timeout: float, counts: Sequence[UnreadCount]) -> str:
    """``(nothing for you in 300s)`` (whole seconds when integral, else e.g. ``1.5s``), plus a second
    line with the status line when anything is unread (§6.3 /wait step 3)."""
    raise NotImplementedError


def wait_timeout_json(counts: Sequence[UnreadCount]) -> JSON:
    """``{"messages": [], "more": 0, "timeout": true, "unread": {...}, "for_you": N}``."""
    raise NotImplementedError


def inbox_text(result: InboxResult, now: datetime) -> str:
    """One line per notification, then ``(+N more unread in #build)`` per channel in ``unread``.
    Returns ``""`` when there are no notifications (§6.3 /inbox: empty body)."""
    raise NotImplementedError


def inbox_json(result: InboxResult) -> JSON:
    """``{"notifications": [...], "unread": {"build": 4}}`` (§6.3)."""
    raise NotImplementedError


def who_text(result: WhoResult, counts: Sequence[UnreadCount]) -> str:
    """``you: alice (u7) in #build, #ops`` (``in no channels`` when none), then one
    ``#build: alice (you), bob (active), ...`` line per listed channel, then the status line (§6.3)."""
    raise NotImplementedError


def who_json(result: WhoResult, counts: Sequence[UnreadCount]) -> JSON:
    """``{"user", "channels": [...], "members": {"build": [member...]}, "unread", "for_you"}``."""
    raise NotImplementedError


def history_text(result: HistoryResult, now: datetime, counts: Sequence[UnreadCount]) -> str:
    """Event lines oldest-first (``(no messages)`` if empty), then the status line."""
    raise NotImplementedError


def history_json(result: HistoryResult, counts: Sequence[UnreadCount]) -> JSON:
    """``{"channel", "messages": [...], "unread", "for_you"}`` (events carry ``seq`` for paging)."""
    raise NotImplementedError


def leave_text(result: LeaveResult, counts: Sequence[UnreadCount]) -> str:
    """``left #build`` (``left #build, #ops`` for ``*``), then the status line."""
    raise NotImplementedError


def leave_json(result: LeaveResult, counts: Sequence[UnreadCount]) -> JSON:
    """``{"left": ["build"], "unread", "for_you"}``."""
    raise NotImplementedError


def rename_text(result: RenameResult, counts: Sequence[UnreadCount]) -> str:
    """``you are now alicia``, then the status line."""
    raise NotImplementedError


def rename_json(result: RenameResult, counts: Sequence[UnreadCount]) -> JSON:
    """``{"user", "old_name", "unread", "for_you"}``."""
    raise NotImplementedError


def channels_text(channels: Sequence[ChannelInfo]) -> str:
    """One ``#build (3 active)`` line per channel; ``(no channels)`` when empty."""
    raise NotImplementedError


def channels_json(channels: Sequence[ChannelInfo]) -> JSON:
    """``{"channels": [{"name": "build", "members": 3}, ...]}``."""
    raise NotImplementedError


# --- SSE -------------------------------------------------------------------------------------------


def sse_event_frame(event: Event) -> str:
    """``id: <seq>\\nevent: <kind>\\ndata: <event_json>\\n\\n`` (§6.3 /events)."""
    raise NotImplementedError


def sse_presence_frame(change: PresenceChange) -> str:
    """``event: presence\\ndata: {"channel", "user": {"id","name"}, "status"}\\n\\n`` (no ``id:``)."""
    raise NotImplementedError
