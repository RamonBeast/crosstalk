"""Text and JSON rendering of domain objects (PLAN.md §6.4, §6.5, §6.1 "Status line").

Text functions return the full response body WITHOUT a trailing newline (the HTTP layer adds one,
except for an empty /inbox body). Text functions that print event lines take ``now`` so they can pick
the time format (§6.4 "Older events"). JSON functions return plain dicts ready for ``json.dumps``.

JSON shapes (DECISIONS.md "JSON response shapes"):

- event: §6.5 exactly — ``{"seq","msg_id","channel","ts","kind","user":{"id","name"},"text","detail",
  "mentions","all","private","for_you"}``; ``ts`` is ``YYYY-MM-DDTHH:MM:SSZ`` (seconds precision);
  ``msg_id`` is ``m-000041`` for messages and null for system events.
- member: ``{"id": "u7", "name": "bob", "status": "active|waiting|online|idle", "idle_minutes": int|null,
  "you": bool}``.
- status-line endpoints (who/history/leave/name, wait timeout) add ``"unread": {"build": 3}`` and
  ``"for_you": 1`` (totals; ``{}`` / ``0`` when nothing is unread).
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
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
JOIN_NEXT = "next: POST /send to talk · GET /wait to wait for @mentions · GET /manual for help"

_DAY = timedelta(hours=24)
_CONTROL = {i: f"\\x{i:02x}" for i in range(32)} | {10: "\\n", 13: "\\r", 9: " ", 127: "\\x7f"}


def one_line(text: str) -> str:
    """Escape control characters (newlines included) so an error stays on one line (§6.1 "Errors")."""
    return text.translate(_CONTROL)


def _more(n: int) -> str:
    return f"({n} more unread — GET /read again)"


def _with_status(body: str, counts: Sequence[UnreadCount]) -> str:
    """``body``, plus the status line on its own line when anything is unread."""
    line = status_line(counts)
    return f"{body}\n{line}" if line else body


def _dumps(data: JSON) -> str:
    """Compact one-line JSON for SSE ``data:`` (newlines in text are escaped by JSON)."""
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


# --- primitives ------------------------------------------------------------------------------------


def user_ref(user_id: int) -> str:
    """``7`` → ``"u7"`` (§4.1)."""
    return f"u{user_id}"


def user_json(user: User) -> JSON:
    """``{"id": "u7", "name": "alice"}``."""
    return {"id": user_ref(user.id), "name": user.name}


def msg_id(seq: int) -> str:
    """``41`` → ``"m-000041"``: a message's server-wide id, its event seq zero-padded to 6 digits
    (more digits once seq passes 999999)."""
    return f"m-{seq:06d}"


def iso(ts: datetime) -> str:
    """UTC ISO-8601 with seconds precision and ``Z``: ``2026-10-11T14:05:12Z`` (§6.5)."""
    return ts.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def use_long_dates(events: Sequence[Event], now: datetime) -> bool:
    """True if the events span more than one UTC day, or any is older than 24 h relative to ``now``
    (§6.4 "Older events")."""
    if not events:
        return False
    now = now.astimezone(UTC)
    days = {event.ts.astimezone(UTC).date() for event in events}
    return len(days) > 1 or any(now - event.ts > _DAY for event in events)


def event_text(event: Event, long_dates: bool = False) -> str:
    """One event as text (§6.4), times in UTC as ``HH:MM`` (``MM-DD HH:MM`` when ``long_dates``):

    - ``#build 14:05 m-000041 alice: text`` — multi-line text: continuation lines indented two spaces
    - ``#build 14:07 m-000042 bob (private): @alice the token is in the vault``
    - ``#build 14:06 * dave joined`` / ``* dave is back`` / ``* dave left`` / ``* dave left (timed out)``
    - ``#build 14:06 * alice is now alicia`` (rename: detail = old name, user_name = new name)
    """
    ts = event.ts.astimezone(UTC)
    when = ts.strftime("%m-%d %H:%M" if long_dates else "%H:%M")
    prefix = f"#{event.channel} {when}"
    if event.kind == "msg":
        marker = " (private)" if event.private else ""
        first, *rest = (event.text or "").split("\n")
        lines = [f"{prefix} {msg_id(event.seq)} {event.user_name}{marker}: {first}"]
        lines.extend(f"  {line}" for line in rest)
        return "\n".join(lines)
    if event.kind == "join":
        action = "is back" if event.detail == "back" else "joined"
    elif event.kind == "leave":
        action = "left (timed out)" if event.detail == "timeout" else "left"
    else:  # rename: user_name is the new name, detail the old one
        return f"{prefix} * {event.detail} is now {event.user_name}"
    return f"{prefix} * {event.user_name} {action}"


def events_text(events: Sequence[Event], now: datetime) -> list[str]:
    """Render each event with ``event_text``, choosing the date format once for the whole list."""
    long_dates = use_long_dates(events, now)
    return [event_text(event, long_dates) for event in events]


def event_json(event: Event) -> JSON:
    """The §6.5 event object (``all`` = ``to_all``, ``mentions`` = ``event.mentions`` as a list)."""
    return {
        "seq": event.seq,
        "msg_id": msg_id(event.seq) if event.kind == "msg" else None,
        "channel": event.channel,
        "ts": iso(event.ts),
        "kind": event.kind,
        "user": {"id": user_ref(event.user_id), "name": event.user_name},
        "text": event.text,
        "detail": event.detail,
        "mentions": list(event.mentions),
        "all": event.to_all,
        "private": event.private,
        "for_you": event.for_you,
    }


def member_text(member: Member) -> str:
    """``alice (you)``, ``bob (active)``, ``carol (waiting)``, ``dave (idle 12m)``, ``erin (online)``."""
    if member.you:
        label = "you"
    elif member.status == "idle":
        label = f"idle {member.idle_minutes or 0}m"
    else:
        label = member.status
    return f"{member.user.name} ({label})"


def member_json(member: Member) -> JSON:
    """See module docstring."""
    return {
        "id": user_ref(member.user.id),
        "name": member.user.name,
        "status": member.status,
        "idle_minutes": member.idle_minutes,
        "you": member.you,
    }


def status_line(counts: Sequence[UnreadCount]) -> str:
    """``(3 unread in #build, 2 in #ops, 1 for you — GET /read)``; the ``N for you`` part (a total) is
    omitted when 0. Returns ``""`` when ``counts`` is empty (§6.1 "Status line")."""
    if not counts:
        return ""
    first, *rest = counts
    parts = [f"{first.unread} unread in #{first.channel}"]
    parts.extend(f"{c.unread} in #{c.channel}" for c in rest)
    for_you = sum(c.for_you for c in counts)
    if for_you:
        parts.append(f"{for_you} for you")
    return f"({', '.join(parts)} — GET /read)"


def unread_json(counts: Sequence[UnreadCount]) -> JSON:
    """``{"unread": {"build": 3, "ops": 2}, "for_you": 1}``."""
    return {
        "unread": {c.channel: c.unread for c in counts},
        "for_you": sum(c.for_you for c in counts),
    }


def error_text(err: ChatError) -> str:
    """``error: <message> — <hint>`` (``error: <message>`` when no hint), one line (§6.1 "Errors")."""
    text = f"error: {err.message}" + (f" — {err.hint}" if err.hint else "")
    return one_line(text)


def error_json(err: ChatError) -> JSON:
    """``{"error": message, "hint": hint}``."""
    return {"error": err.message, "hint": err.hint}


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
    user = result.user
    verb = "already in" if result.already_active else "joined"
    lines = [f"{verb} #{result.channel} as {user.name} (id {user_ref(user.id)})"]
    if result.token:
        t = result.token
        lines.append(f'token: {t}  — send it on every call: -H "Authorization: Bearer {t}"')
    if result.note:
        lines.append(f"note: {result.note}")
    lines.append("members: " + ", ".join(member_text(m) for m in result.members))
    if result.messages:
        lines.append("--- last messages ---" if result.history else "--- new messages ---")
        lines.extend(events_text(result.messages, now))
        lines.append("--- end ---")
    if result.more:
        lines.append(_more(result.more))
    lines.append(JOIN_NEXT)
    return "\n".join(lines)


def join_json(result: JoinResult) -> JSON:
    """``{"user", "token"?, "channel", "members", "messages", "more", "note"}``; ``token`` key present
    only when issued (§6.3)."""
    data: JSON = {"user": user_json(result.user)}
    if result.token:
        data["token"] = result.token
    data.update(
        channel=result.channel,
        members=[member_json(m) for m in result.members],
        messages=[event_json(e) for e in result.messages],
        more=result.more,
        note=result.note,
    )
    return data


def send_text(result: SendResult, now: datetime) -> str:
    """``sent to #build as m-000041`` (the new message's id), then
    ``note: @bobb is not in #build (members: alice, bob, carol)`` (several: ``@x, @y are not in ...``)
    if any, then catch-up lines, then ``(N more unread — GET /read again)``."""
    lines = [f"sent to #{result.channel} as {msg_id(result.event.seq)}"]
    if result.unknown_mentions:
        names = ", ".join(f"@{name}" for name in result.unknown_mentions)
        verb = "is" if len(result.unknown_mentions) == 1 else "are"
        members = ", ".join(result.members)
        lines.append(f"note: {names} {verb} not in #{result.channel} (members: {members})")
    lines.extend(events_text(result.catchup.events, now))
    if result.catchup.more:
        lines.append(_more(result.catchup.more))
    return "\n".join(lines)


def send_json(result: SendResult) -> JSON:
    """``{"sent": event, "unknown_mentions": [...], "messages": [...], "more": N}``."""
    return {
        "sent": event_json(result.event),
        "unknown_mentions": list(result.unknown_mentions),
        "messages": [event_json(e) for e in result.catchup.events],
        "more": result.catchup.more,
    }


def read_text(result: ReadResult, now: datetime) -> str:
    """Event lines, then ``(N more unread — GET /read again)`` if more; ``(no new messages)`` if empty."""
    if not result.events:
        return NO_NEW_MESSAGES
    lines = events_text(result.events, now)
    if result.more:
        lines.append(_more(result.more))
    return "\n".join(lines)


def read_json(result: ReadResult) -> JSON:
    """``{"messages": [...], "more": N}`` (also used by /wait when it wakes, plus ``"timeout": false``)."""
    return {"messages": [event_json(e) for e in result.events], "more": result.more}


def wait_timeout_text(timeout: float, counts: Sequence[UnreadCount]) -> str:
    """``(nothing for you in 300s)`` (whole seconds when integral, else e.g. ``1.5s``), plus a second
    line with the status line when anything is unread (§6.3 /wait step 3)."""
    seconds = f"{timeout:.3f}".rstrip("0").rstrip(".")  # 300.0 -> "300", 1.5 -> "1.5"
    return _with_status(f"(nothing for you in {seconds}s)", counts)


def wait_timeout_json(counts: Sequence[UnreadCount]) -> JSON:
    """``{"messages": [], "more": 0, "timeout": true, "unread": {...}, "for_you": N}``."""
    return {"messages": [], "more": 0, "timeout": True, **unread_json(counts)}


def inbox_text(result: InboxResult, now: datetime) -> str:
    """One line per notification, then ``(+N more unread in #build)`` per channel in ``unread``.
    Returns ``""`` when there are no notifications (§6.3 /inbox: empty body)."""
    if not result.notifications:
        return ""
    lines = events_text(result.notifications, now)
    lines.extend(f"(+{n} more unread in #{channel})" for channel, n in sorted(result.unread.items()))
    return "\n".join(lines)


def inbox_json(result: InboxResult) -> JSON:
    """``{"notifications": [...], "unread": {"build": 4}}`` (§6.3)."""
    return {
        "notifications": [event_json(e) for e in result.notifications],
        "unread": dict(result.unread),
    }


def who_text(result: WhoResult, counts: Sequence[UnreadCount]) -> str:
    """``you: alice (u7) in #build, #ops`` (``in no channels`` when none), then one
    ``#build: alice (you), bob (active), ...`` line per listed channel, then the status line (§6.3)."""
    user = result.user
    where = ", ".join(f"#{c}" for c in result.channels) if result.channels else "no channels"
    lines = [f"you: {user.name} ({user_ref(user.id)}) in {where}"]
    for channel, members in result.members.items():
        lines.append(f"#{channel}: " + ", ".join(member_text(m) for m in members))
    return _with_status("\n".join(lines), counts)


def who_json(result: WhoResult, counts: Sequence[UnreadCount]) -> JSON:
    """``{"user", "channels": [...], "members": {"build": [member...]}, "unread", "for_you"}``."""
    return {
        "user": user_json(result.user),
        "channels": list(result.channels),
        "members": {c: [member_json(m) for m in ms] for c, ms in result.members.items()},
        **unread_json(counts),
    }


def history_text(result: HistoryResult, now: datetime, counts: Sequence[UnreadCount]) -> str:
    """Event lines oldest-first (``(no messages)`` if empty), then the status line."""
    body = "\n".join(events_text(result.events, now)) if result.events else NO_MESSAGES
    return _with_status(body, counts)


def history_json(result: HistoryResult, counts: Sequence[UnreadCount]) -> JSON:
    """``{"channel", "messages": [...], "unread", "for_you"}`` (events carry ``seq`` for paging)."""
    return {
        "channel": result.channel,
        "messages": [event_json(e) for e in result.events],
        **unread_json(counts),
    }


def leave_text(result: LeaveResult, counts: Sequence[UnreadCount]) -> str:
    """``left #build`` (``left #build, #ops`` for ``*``), then the status line."""
    return _with_status("left " + ", ".join(f"#{c}" for c in result.channels), counts)


def leave_json(result: LeaveResult, counts: Sequence[UnreadCount]) -> JSON:
    """``{"left": ["build"], "unread", "for_you"}``."""
    return {"left": list(result.channels), **unread_json(counts)}


def rename_text(result: RenameResult, counts: Sequence[UnreadCount]) -> str:
    """``you are now alicia``, then the status line."""
    return _with_status(f"you are now {result.user.name}", counts)


def rename_json(result: RenameResult, counts: Sequence[UnreadCount]) -> JSON:
    """``{"user", "old_name", "unread", "for_you"}``."""
    return {"user": user_json(result.user), "old_name": result.old_name, **unread_json(counts)}


def channels_text(channels: Sequence[ChannelInfo]) -> str:
    """One ``#build (3 active)`` line per channel; ``(no channels)`` when empty."""
    if not channels:
        return "(no channels)"
    return "\n".join(f"#{c.name} ({c.members} active)" for c in channels)


def channels_json(channels: Sequence[ChannelInfo]) -> JSON:
    """``{"channels": [{"name": "build", "members": 3}, ...]}``."""
    return {"channels": [{"name": c.name, "members": c.members} for c in channels]}


# --- SSE -------------------------------------------------------------------------------------------


def sse_event_frame(event: Event) -> str:
    """``id: <seq>\\nevent: <kind>\\ndata: <event_json>\\n\\n`` (§6.3 /events)."""
    return f"id: {event.seq}\nevent: {event.kind}\ndata: {_dumps(event_json(event))}\n\n"


def sse_presence_frame(change: PresenceChange) -> str:
    """``event: presence\\ndata: {"channel", "user": {"id","name"}, "status"}\\n\\n`` (no ``id:``)."""
    payload = {"channel": change.channel, "user": user_json(change.user), "status": change.status}
    return f"event: presence\ndata: {_dumps(payload)}\n\n"
