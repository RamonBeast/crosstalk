"""Domain logic: users, channels, memberships, events, visibility, notifications, presence.

Pure logic, no HTTP (SPEC.md §3 "Layering"). Methods take/return the dataclasses below and raise
``ChatError`` for every user-facing failure. Methods that create events return them (``emitted``)
so the HTTP layer can pass them to ``Hub.publish`` after the commit.

Conventions used throughout:

- ``channel`` arguments accept an optional leading ``#`` and any case; they are normalised with
  ``normalize_channel``. ``channel=None`` means "default" per §6.1 "Channel defaulting".
- Presence inputs that live in process memory (blocked in /wait, SSE connected) are read from
  ``Service.presence`` (a ``PresenceCounters``); the Hub increments/decrements those counters.
- Event lists are always oldest-first (ascending ``seq``).
- Limits outside their allowed range are clamped (1..500), never rejected.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Literal

from . import db
from .config import Config

# --- spec constants (§4.1, §4.2, §4.5) -------------------------------------------------------------

NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,23}")
"""Valid user name (§4.1); use with ``fullmatch``."""

CHANNEL_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
"""Valid channel name after stripping ``#`` and lower-casing (§4.2); use with ``fullmatch``."""

MENTION_RE = re.compile(r"(?<![A-Za-z0-9_@.])@([A-Za-z0-9][A-Za-z0-9_-]{0,23})")
"""Mention pattern (§4.5). The lookbehind keeps e-mail addresses from counting as mentions."""

RESERVED_NAMES = frozenset({"all", "here", "everyone", "channel", "system", "chat", "you", "me"})
"""Names nobody may take, compared case-insensitively (§4.1)."""

NOTE_ID_RE = re.compile(r"[nN]?([0-9]{1,18})")
"""A note id as callers write it (§4.9): ``n12``, ``N12`` or ``12``; use with ``fullmatch``."""

USER_REF_RE = re.compile(r"u([0-9]{1,18})")
"""A user id as rendered (``u7``); ``user=`` parameters accept it or a name."""

READ_LIMIT_DEFAULT = 100  # §6.3 /read
HISTORY_LIMIT_DEFAULT = 50  # §6.3 /history
LIMIT_MAX = 500  # §6.3 /read, /history
INBOX_LIMIT = 100  # DECISIONS.md: cap on notifications returned by one /inbox call
IDLE_AFTER = 60.0  # DECISIONS.md: seconds without a request before a member shows as idle

_NAME_RULE = "use 1-24 letters, digits, - or _, starting with a letter or digit"
_CHANNEL_RULE = "use 1-32 lowercase letters, digits, - or _, starting with a letter or digit"
_AUTH_HINT_MISSING = 'send -H "Authorization: Bearer <token>" (get one via POST /join)'
_AUTH_HINT_UNKNOWN = "join again with POST /join (you can reuse your name if you are not active)"

Kind = Literal["msg", "join", "leave", "rename"]
Status = Literal["active", "waiting", "online", "idle"]


def utcnow() -> datetime:
    """Default clock: timezone-aware UTC now."""
    return datetime.now(UTC)


# --- errors ----------------------------------------------------------------------------------------


class ChatError(Exception):
    """A user-facing error (§6.1 "Errors").

    Rendered as text ``error: <message> — <hint>`` (just ``error: <message>`` when hint is None),
    or JSON ``{"error": message, "hint": hint}``.

    Status codes used by the service (see docs/DECISIONS.md for the full list):
    400 invalid input / ambiguous channel / private-message rules / empty text,
    401 missing or unknown token, 403 wrong join or operator key, not an active member of the named
    channel, or someone else's notes / kick without the operator flag, 404 unknown note or user,
    409 name in use, 413 message too long or notes full, 429 rate limited.
    """

    def __init__(self, status: int, message: str, hint: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.hint = hint

    def __repr__(self) -> str:
        return f"ChatError({self.status}, {self.message!r}, {self.hint!r})"


# --- domain objects --------------------------------------------------------------------------------


@dataclass(frozen=True)
class User:
    """A user (§4.1). ``id`` is rendered as ``u<id>``; ``name`` keeps its display case."""

    id: int
    name: str


@dataclass(frozen=True)
class Event:
    """One row of ``events`` (§4.4, §5), as seen by a particular viewer.

    ``targets`` are the user ids from ``event_targets`` (mentioned / addressed users), and
    ``mentions`` are those users' names (as of when the event was loaded) for the JSON ``mentions``
    field. ``for_you`` is viewer-specific: True when ``is_notification(event, viewer_id)``; it is
    False for events not loaded on behalf of a viewer.
    """

    seq: int
    channel: str
    ts: datetime  # timezone-aware UTC
    kind: Kind
    user_id: int  # sender / subject
    user_name: str  # name snapshot at event time
    text: str | None = None  # msg text
    detail: str | None = None  # 'back' (join) | 'timeout' (leave) | old name (rename)
    to_all: bool = False
    private: bool = False
    targets: frozenset[int] = frozenset()
    mentions: tuple[str, ...] = ()
    for_you: bool = False


@dataclass(frozen=True)
class Member:
    """A channel member as listed by join / who (§4.7).

    ``status`` is the presence status: ``waiting`` (blocked in /wait) takes precedence over
    ``online`` (SSE connected), then ``idle`` when the last request was >= 60 s ago (``idle_minutes``
    = whole minutes since last_seen_at, else None), otherwise ``active``. ``you`` marks the caller.
    Member lists are ordered by name, case-insensitively.
    """

    user: User
    status: Status
    you: bool = False
    idle_minutes: int | None = None


@dataclass(frozen=True)
class UnreadCount:
    """Unread state of one channel for the status line (§6.1 "Status line").

    ``unread`` counts visible events after ``read_seq`` not sent by the user; ``for_you`` counts how
    many of those are notifications (§4.6).
    """

    channel: str
    unread: int
    for_you: int


@dataclass(frozen=True)
class PresenceChange:
    """A member's current presence status in one channel, for SSE ``event: presence`` frames (§6.3)."""

    channel: str
    user: User
    status: Status


@dataclass(frozen=True)
class ChannelInfo:
    """One row of ``GET /channels``: channel name and number of active members."""

    name: str
    members: int


@dataclass
class ReadResult:
    """Unread events returned by read / wait / catch-up (§6.3 /read).

    ``more`` is the number of unread visible events left after this batch (0 when none).
    """

    events: list[Event] = field(default_factory=list)
    more: int = 0


@dataclass(frozen=True)
class Note:
    """One note (§4.9): ``id`` is the integer behind ``n<id>``; ``ts`` is the time of its last change."""

    id: int
    ts: datetime  # timezone-aware UTC
    text: str


NoteAction = Literal["saved", "replaced", "deleted"]


@dataclass
class NotesResult:
    """A user's notes, oldest first (§4.9 GET/POST /notes, join, SSE ``notes`` frames).

    ``chars`` is the total text length counted against ``max`` (``config.notes_max``). After a change
    (``Service.change_note``) ``action`` and ``note_id`` say what happened; they are None otherwise.
    """

    user: User
    notes: list[Note]
    chars: int
    max: int
    action: NoteAction | None = None
    note_id: int | None = None


@dataclass
class JoinResult:
    """Result of ``Service.join`` (§6.3 POST /join).

    - ``token``: plaintext token, only when newly issued (new user or name reclaim), else None.
    - ``already_active``: the caller was already active in the channel (idempotent join, no event).
    - ``history``: True when ``messages`` are the last ``history_on_join`` visible messages (first join or
      rejoin after an explicit leave); False when ``messages`` is catch-up (unread events, cursors
      advanced, limit ``catchup_limit``), with ``more`` remaining.
    - ``note``: e.g. ``you are alice; use POST /name to rename`` when a token-holder passes another name.
    - ``notes``: the user's notes (§4.9), shown in every join reply.
    - ``emitted``: the ``join`` event created, if any.
    """

    user: User
    channel: str
    token: str | None
    already_active: bool
    history: bool
    members: list[Member]
    messages: list[Event]
    more: int = 0
    note: str | None = None
    notes: NotesResult | None = None
    emitted: list[Event] = field(default_factory=list)


@dataclass
class SendResult:
    """Result of ``Service.send`` (§6.3 POST /send).

    ``unknown_mentions`` are ``@names`` (as written, deduplicated, excluding ``all``) that match no
    active member of the channel; ``members`` lists the channel's active member names for the
    ``note:`` line. ``catchup`` holds the sender's other unread events (cursors advanced).
    """

    event: Event
    channel: str
    unknown_mentions: list[str]
    members: list[str]
    catchup: ReadResult
    emitted: list[Event] = field(default_factory=list)


@dataclass
class InboxResult:
    """Result of ``Service.inbox`` (§6.3 GET /inbox).

    ``notifications``: notification events after ``notify_seq`` (at most ``INBOX_LIMIT``).
    ``unread``: per channel, the number of unread visible events (after ``read_seq``, not own) that are
    NOT in ``notifications``; channels with 0 are omitted.
    """

    notifications: list[Event] = field(default_factory=list)
    unread: dict[str, int] = field(default_factory=dict)


@dataclass
class WhoResult:
    """Result of ``Service.who`` (§6.3 GET /who).

    ``channels``: all of the caller's active channels, sorted by name.
    ``members``: per channel (only the requested one when ``channel`` was given), its active members.
    ``operator``: the caller is an operator (§4.10); only ever shown to the caller.
    """

    user: User
    channels: list[str]
    members: dict[str, list[Member]]
    operator: bool = False


@dataclass
class HistoryResult:
    """Result of ``Service.history`` (§6.3 GET /history): visible events of one channel, oldest-first."""

    channel: str
    events: list[Event]


@dataclass
class LeaveResult:
    """Result of ``Service.leave`` (§6.3 POST /leave): channels left (sorted) and the leave events."""

    channels: list[str]
    emitted: list[Event] = field(default_factory=list)


@dataclass
class RenameResult:
    """Result of ``Service.rename`` (§6.3 POST /name): the updated user, old name, rename events."""

    user: User
    old_name: str
    emitted: list[Event] = field(default_factory=list)


@dataclass
class KickResult:
    """Result of ``Service.kick`` (§4.11): the user signed out, the channels they timed out of (sorted,
    possibly empty), the leave events."""

    user: User
    channels: list[str]
    emitted: list[Event] = field(default_factory=list)


@dataclass
class PresenceCounters:
    """In-memory presence inputs (§4.7, §7 "Hub design"): how many /wait calls and SSE connections
    each user currently has open. Owned by the Service, mutated by the Hub (tests may mutate directly).
    """

    waiting: Counter[int] = field(default_factory=Counter)
    sse: Counter[int] = field(default_factory=Counter)

    def is_waiting(self, user_id: int) -> bool:
        return self.waiting[user_id] > 0

    def is_online(self, user_id: int) -> bool:
        return self.sse[user_id] > 0


# --- pure functions --------------------------------------------------------------------------------


def hash_token(token: str) -> str:
    """sha256 hex digest of a token; only this is stored (§4.1)."""
    return hashlib.sha256(token.encode()).hexdigest()


def validate_name(name: str | None) -> str:
    """Return ``name`` stripped of surrounding whitespace if valid (§4.1), else raise ChatError(400).

    Invalid: missing/empty, not matching ``NAME_RE``, or in ``RESERVED_NAMES`` (case-insensitive).
    """
    name = (name or "").strip()
    if not name:
        raise ChatError(400, "name required", "add name=<name>")
    if not NAME_RE.fullmatch(name):
        raise ChatError(400, f'invalid name "{name}"', _NAME_RULE)
    if name.lower() in RESERVED_NAMES:
        raise ChatError(400, f'name "{name}" is reserved', "pick another name")
    return name


def normalize_channel(channel: str | None) -> str:
    """Strip whitespace and one leading ``#``, lower-case, validate against ``CHANNEL_RE`` (§4.2).

    Raises ChatError(400) when missing or invalid. ``*`` is NOT accepted here (only ``leave`` handles it).
    """
    name = (channel or "").strip().removeprefix("#").lower()
    if not name:
        raise ChatError(400, "channel required", "add channel=<name>")
    if not CHANNEL_RE.fullmatch(name):
        raise ChatError(400, f'invalid channel "{channel}"', _CHANNEL_RULE)
    return name


def parse_mentions(text: str) -> list[str]:
    """All ``@names`` in ``text`` per ``MENTION_RE`` (§4.5), in order of first appearance, deduplicated
    case-insensitively (first spelling kept). ``@all`` is returned like any other name.

    >>> parse_mentions("@bob hi @Alice, mail a@b.com; @BOB again")
    ['bob', 'Alice']
    """
    found: dict[str, str] = {}
    for match in MENTION_RE.finditer(text):
        found.setdefault(match.group(1).lower(), match.group(1))
    return list(found.values())


def can_see(event: Event, user_id: int) -> bool:
    """Event-level visibility (§4.5): ``not private or sender == user or user in targets``.

    Does NOT check membership; callers must also require an active membership in ``event.channel``.
    """
    return not event.private or event.user_id == user_id or user_id in event.targets


def is_notification(event: Event, user_id: int) -> bool:
    """Notification predicate (§4.6): the event was not caused by the user, and it is a ``msg``
    targeting the user, a ``msg`` with ``to_all``, or a ``join``/``leave``/``rename``.

    Does NOT check membership or visibility (a private msg targeting the user is visible to them).
    """
    if event.user_id == user_id:
        return False
    return event.kind != "msg" or event.to_all or user_id in event.targets


def _clamp(limit: int) -> int:
    """Clamp a caller-supplied limit to 1..LIMIT_MAX (limits are never rejected)."""
    return max(1, min(limit, LIMIT_MAX))


def _order_mentions(text: str | None, names: Iterable[str]) -> tuple[str, ...]:
    """Target names ordered by first appearance as ``@name`` in ``text``; names no longer in the text
    (the user was renamed since) go last, alphabetically."""
    position = {n.lower(): i for i, n in enumerate(parse_mentions(text or ""))}
    return tuple(sorted(names, key=lambda n: (position.get(n.lower(), len(position)), n.lower())))


def _in_list(values: Sequence[str], prefix: str = "c") -> tuple[str, dict[str, str]]:
    """Named placeholders for an ``IN (...)`` list: (``":c0, :c1"``, ``{"c0": .., "c1": ..}``)."""
    params = {f"{prefix}{i}": v for i, v in enumerate(values)}
    return ", ".join(f":{k}" for k in params), params


def _not_member(channel: str) -> ChatError:
    return ChatError(403, f"you are not in #{channel}", f"POST /join -d channel={channel} first")


def _no_channels(hint: str = "POST /join -d channel=<name> first") -> ChatError:
    return ChatError(400, "you are not in any channel", hint)


def _parse_note_id(value: str) -> int:
    """``n12`` / ``N12`` / ``12`` → 12 (§4.9); anything else is 400."""
    match = NOTE_ID_RE.fullmatch(value.strip())
    if match is None:
        raise ChatError(400, f'invalid id "{value}"', "use a note id such as n3")
    return int(match.group(1))


def _no_note(note_id: int, notes: Sequence[Note], owner: str | None = None) -> ChatError:
    """404 for an id the caller doesn't own: unknown and someone else's read the same."""
    ids = ", ".join(f"n{n.id}" for n in notes)
    if owner:
        hint = f"{owner}'s notes are {ids}" if notes else f"{owner} has no notes"
    else:
        hint = f"your notes are {ids}" if notes else "you have no notes"
    return ChatError(404, f"no note n{note_id}", hint)


# --- SQL fragments ---------------------------------------------------------------------------------
# All take the viewer's id as the named parameter ``:uid`` (and ``_VISIBLE`` their operator flag as ``:op``,
# see ``Service._viewer``); ``e`` is ``events``, ``m`` ``memberships``.

_EVENT_COLS = "e.seq, e.channel, e.ts, e.kind, e.user_id, e.user_name, e.text, e.detail, e.to_all, e.private"
_TARGETED = "EXISTS (SELECT 1 FROM event_targets t WHERE t.seq = e.seq AND t.user_id = :uid)"
_VISIBLE = f"(e.private = 0 OR :op OR e.user_id = :uid OR {_TARGETED})"  # can_see (§4.5), operators (§4.10)
_UNREAD = f"(e.user_id != :uid AND {_VISIBLE})"  # visible and not own
_NOTIFICATION = f"(e.user_id != :uid AND (e.kind != 'msg' OR e.to_all = 1 OR {_TARGETED}))"  # §4.6


def _after_cursor(cursor: Literal["read_seq", "notify_seq"], channels: Sequence[str]) -> tuple[str, dict]:
    """``FROM ... WHERE ...`` selecting the viewer's events after ``cursor`` in their active memberships of
    ``channels``. ``CROSS JOIN`` pins memberships as the outer loop, so each channel is a range scan on
    ``events_channel_seq`` that touches only events after the cursor."""
    in_sql, params = _in_list(channels)
    sql = (
        f"FROM memberships m CROSS JOIN events e ON e.channel = m.channel AND e.seq > m.{cursor} "
        f"WHERE m.user_id = :uid AND m.state = 'active' AND m.channel IN ({in_sql})"
    )
    return sql, params


# --- service ---------------------------------------------------------------------------------------


class Service:
    """All domain operations on one SQLite connection (schema must already exist: ``db.init_schema``).

    ``now`` is the injectable clock (timezone-aware UTC) used for timestamps, presence and idle times.
    Every mutating operation runs in one transaction (``with self.conn``) and validates its input before
    writing, so a rejected call leaves no rows behind.
    """

    def __init__(
        self,
        conn: sqlite3.Connection,
        config: Config,
        now: Callable[[], datetime] = utcnow,
        presence: PresenceCounters | None = None,
    ) -> None:
        self.conn = conn
        self.config = config
        self.now = now
        self.presence = presence if presence is not None else PresenceCounters()

    # -- identity -----------------------------------------------------------------------------------

    def authenticate(self, token: str | None) -> User:
        """Look up the user owning ``token`` (§6.1 "Auth"). Does not touch ``last_seen_at``.

        Raises ChatError(401) with message ``missing token`` when ``token`` is None/empty, and
        ``unknown token`` when no user has that token hash (hints as in §6.1).
        """
        if not token:
            raise ChatError(401, "missing token", _AUTH_HINT_MISSING)
        row = self.conn.execute(
            "SELECT id, name FROM users WHERE token_hash = ?", (hash_token(token),)
        ).fetchone()
        if row is None:
            raise ChatError(401, "unknown token", _AUTH_HINT_UNKNOWN)
        return User(row["id"], row["name"])

    def touch(self, user: User) -> list[Event]:
        """Record activity (§6.1 "Activity", §4.3): set ``last_seen_at = now`` and reactivate every
        ``timeout`` membership of the user (cursors kept), emitting a ``join`` event with
        ``detail='back'`` in each. ``left`` memberships are not touched. Returns the emitted events.
        """
        now = self._now()
        with self.conn:
            self.conn.execute("UPDATE users SET last_seen_at = ? WHERE id = ?", (db.format_ts(now), user.id))
            channels = self._channels_in_state(user.id, "timeout")
            if not channels:
                return []
            name = self._user(user.id).name
            emitted = []
            for channel in channels:
                self._set_state(channel, user.id, "active")
                emitted.append(self._emit(channel, "join", user.id, name, now, detail="back"))
            return emitted

    # -- operations ---------------------------------------------------------------------------------

    def join(
        self,
        channel: str | None,
        name: str | None = None,
        *,
        user: User | None = None,
        key: str | None = None,
        operator_key: str | None = None,
    ) -> JoinResult:
        """Join a channel (§6.3 POST /join, §4.3, §4.8, §4.10).

        Without ``user`` (no token): ``name`` and ``channel`` are required; when ``config.join_key`` is
        set, ``key`` must equal it, else ChatError(403, "join key required", "add key=<key>"). Creates
        the user with a fresh token, or reclaims ``name`` if its owner has no active membership, is not
        waiting and has no SSE connection (token rotated on the same user id), else ChatError(409)
        ``name "alice" is in use`` with hint ``pick another, e.g. "alice-2"``.

        With ``user`` (token holder): ``channel`` required, ``name`` ignored, ``key`` not checked; if
        ``name`` is given and differs case-insensitively from the user's name, set ``note``.

        Creates the channel if new. First join or rejoin after ``left`` (or ``timeout``, which only a
        token-less join can meet): membership becomes active, both cursors = channel max seq, a ``join``
        event is emitted, and ``messages`` holds the last ``config.history_on_join`` visible events
        (``history=True``). The caller's own just-emitted ``join`` event is not part of ``messages``.
        Already active: no event, ``messages`` is catch-up over all the caller's active channels
        (``history=False``, cursors advanced, limit ``config.catchup_limit``).

        ``operator_key`` (any join, checked right after the join key): must equal
        ``config.operator_key`` (unset counts as wrong), else ChatError(403, "wrong operator key"). The
        user is then flagged as an operator, and the key also allows reclaiming an operator's name.
        ``notes`` always holds the user's notes.
        """
        if user is None and self.config.join_key and key != self.config.join_key:
            raise ChatError(403, "join key required", "add key=<key>")
        if operator_key is not None and not self._operator_key_ok(operator_key):
            raise ChatError(403, "wrong operator key")
        channel = normalize_channel(channel)
        wanted = validate_name(name) if user is None else ""
        now = self._now()
        with self.conn:
            token = note = None
            if user is None:
                user, token = self._admit(wanted, now, operator_key is not None)
            else:
                user = self._user(user.id)
                if name and name.strip().lower() != user.name.lower():
                    note = f"you are {user.name}; use POST /name to rename"
            if operator_key is not None:
                self.conn.execute("UPDATE users SET operator = 1 WHERE id = ?", (user.id,))
            self.conn.execute(
                "INSERT OR IGNORE INTO channels (name, created_at, created_by) VALUES (?, ?, ?)",
                (channel, db.format_ts(now), user.id),
            )
            emitted: list[Event] = []
            already_active = self.is_active(channel, user.id)
            if already_active:
                catchup = self._take_unread(
                    user.id, self._active_channels(user.id), self.config.catchup_limit
                )
                messages, more = catchup.events, catchup.more
            else:
                self._activate(channel, user.id, now)
                emitted.append(self._emit(channel, "join", user.id, user.name, now))
                messages = self._history(user.id, channel, emitted[0].seq, self.config.history_on_join)
                more = 0
            return JoinResult(
                user=user,
                channel=channel,
                token=token,
                already_active=already_active,
                history=not already_active,
                members=self._members(channel, user.id, now),
                messages=messages,
                more=more,
                note=note,
                notes=self._notes_of(user),
                emitted=emitted,
            )

    def send(
        self, user: User, text: str | None, channel: str | None = None, private: bool = False
    ) -> SendResult:
        """Post a ``msg`` event (§6.3 POST /send, §4.5).

        Checks in order: text empty/whitespace → 400; ``len(text) > config.max_message`` → 413
        ``message too long (N > M chars)`` / ``post a file path instead``; channel resolution (omitted:
        the user's single active channel, else 400 ``you are in #a, #b`` / ``add channel=<name>``; not
        active in the named channel → 403). Targets are mentioned active members (case-insensitive);
        ``@all`` sets ``to_all``. ``private``: ``@all`` → 400; no valid mention → 400 ``private messages
        need at least one @name of a channel member``. Rate limiting is NOT done here (Hub.rate).

        The sender's own message is excluded from their catch-up (own events are never unread). Catch-up
        spans all of the sender's active channels and follows ``read`` exactly with limit
        ``config.catchup_limit``: cursors advance to the last event returned, so when catch-up is
        truncated (``more > 0``) the remaining unread events are NOT skipped and a later ``read``
        returns them.
        """
        if text is None or not text.strip():
            raise ChatError(400, "empty message", "send some text")
        if len(text) > self.config.max_message:
            raise ChatError(
                413,
                f"message too long ({len(text)} > {self.config.max_message} chars)",
                "post a file path instead",
            )
        channel = self._single_channel(user.id, channel, ambiguous_hint="add channel=<name>")
        members = self._member_rows(channel)
        by_key = {row["name"].lower(): row for row in members}
        to_all = False
        targets: dict[int, str] = {}
        unknown: list[str] = []
        for mention in parse_mentions(text):
            if mention.lower() == "all":
                to_all = True
            elif (row := by_key.get(mention.lower())) is not None:
                targets[row["id"]] = row["name"]
            else:
                unknown.append(mention)
        if private and to_all:
            raise ChatError(400, "private messages can't use @all", "address people with @name instead")
        if private and not targets:
            raise ChatError(400, "private messages need at least one @name of a channel member")
        now = self._now()
        with self.conn:
            name = self._user(user.id).name
            event = self._emit(
                channel, "msg", user.id, name, now, text=text, to_all=to_all, private=private, targets=targets
            )
            catchup = self._take_unread(user.id, self._active_channels(user.id), self.config.catchup_limit)
        return SendResult(event, channel, unknown, [row["name"] for row in members], catchup, emitted=[event])

    def read(self, user: User, channel: str | None = None, limit: int = READ_LIMIT_DEFAULT) -> ReadResult:
        """Unread visible events oldest-first (§6.3 GET /read), across all active channels or the named
        one (403 if not active there). Own events are skipped. Sets ``read_seq`` (and raises
        ``notify_seq`` to at least it) up to the last event returned; when nothing is left unread the
        cursors move to the current head, which is equivalent and keeps later scans short.
        ``limit`` clamped to 1..500.
        """
        with self.conn:
            return self._take_unread(user.id, self._scope(user.id, channel), _clamp(limit))

    def pending(
        self, user: User, channel: str | None = None, all: bool = False, events: bool = False
    ) -> bool:
        """Wait check (§6.3 GET /wait step 1, §4.6 "wake"), in the user's active channels or the named
        one. Read-only. True if any of these exists:

        - default: a ``msg`` notification after ``notify_seq`` (a mention, a private message to the
          user, or ``@all``);
        - ``all=True``: instead, any unread visible ``msg`` (not own) after ``read_seq``;
        - ``events=True`` (combines with ``all``): also another user's ``join``/``leave``/``rename``
          after ``notify_seq``.

        System events are still notifications (``for_you``, ``/inbox``); they only wake a wait that
        opts in with ``events`` (owner decision "notify, don't wake").
        """
        channels = self._scope(user.id, channel)
        if not channels:
            return False
        if all:
            checks = [("read_seq", f"e.kind = 'msg' AND {_UNREAD}")]
        else:
            checks = [("notify_seq", f"e.kind = 'msg' AND {_NOTIFICATION} AND {_VISIBLE}")]
        if events:
            checks.append(("notify_seq", "e.kind != 'msg' AND e.user_id != :uid"))
        for cursor, condition in checks:
            source, params = _after_cursor(cursor, channels)
            row = self.conn.execute(
                f"SELECT 1 {source} AND {condition} LIMIT 1", {**params, **self._viewer(user.id)}
            ).fetchone()
            if row is not None:
                return True
        return False

    def inbox(self, user: User, channel: str | None = None) -> InboxResult:
        """New notifications only (§6.3 GET /inbox): returns notifications after ``notify_seq`` (at most
        ``INBOX_LIMIT``, oldest first) and advances only ``notify_seq`` past those returned;
        ``read_seq`` is unchanged. ``unread`` covers the same channels as the notifications.
        """
        with self.conn:
            channels = self._scope(user.id, channel)
            if not channels:
                return InboxResult()
            source, params = _after_cursor("notify_seq", channels)
            rows = self.conn.execute(
                f"SELECT {_EVENT_COLS} {source} AND {_NOTIFICATION} AND {_VISIBLE} ORDER BY e.seq LIMIT :lim",
                {**params, **self._viewer(user.id), "lim": INBOX_LIMIT + 1},
            ).fetchall()
            truncated = len(rows) > INBOX_LIMIT
            notifications = self._events(rows[:INBOX_LIMIT], user.id)
            upto = notifications[-1].seq if truncated else self._head()
            self._advance(user.id, channels, upto, read=False)
            delivered = Counter(e.channel for e in notifications)
            unread = {}
            for name, (count, _) in self._unread_by_channel(user.id, channels).items():
                if count - delivered[name] > 0:
                    unread[name] = count - delivered[name]
            return InboxResult(notifications, unread)

    def who(self, user: User, channel: str | None = None) -> WhoResult:
        """The caller, their channels, and members with presence (§6.3 GET /who, §4.7).

        ``channel`` (403 unless active there) limits ``members`` to that channel; ``channels`` always
        lists all of the caller's active channels.
        """
        channels = self._active_channels(user.id)
        shown = channels if channel is None else [self._require_active(user.id, channel)]
        now = self._now()
        return WhoResult(
            self._user(user.id),
            channels,
            {name: self._members(name, user.id, now) for name in shown},
            operator=self.is_operator(user.id),
        )

    def history(
        self,
        user: User,
        channel: str | None = None,
        before: int | None = None,
        limit: int = HISTORY_LIMIT_DEFAULT,
    ) -> HistoryResult:
        """The latest ``limit`` visible events with ``seq < before`` (all when None), oldest-first
        (§6.3 GET /history). Requires active membership (403). ``channel`` may be omitted only when the
        user is in exactly one channel (else 400). Own events are included. Cursors are not touched.
        ``limit`` clamped to 1..500.
        """
        channel = self._single_channel(user.id, channel, ambiguous_hint="add channel=<name>")
        return HistoryResult(channel, self._history(user.id, channel, before, _clamp(limit)))

    def leave(self, user: User, channel: str | None = None) -> LeaveResult:
        """Leave one channel, or all with ``channel='*'`` (§6.3 POST /leave). Membership → ``left``,
        emits ``leave`` (detail None). Omitted channel: the single active channel, else 400 asking for
        ``channel=<name>`` or ``channel=*``. Named channel not active → 403. ``*`` with no channels → 400.
        """
        if channel is not None and channel.strip() == "*":
            channels = self._active_channels(user.id)
            if not channels:
                raise _no_channels("nothing to leave")
        else:
            hint = "add channel=<name>, or channel=* to leave all"
            channels = [self._single_channel(user.id, channel, ambiguous_hint=hint)]
        now = self._now()
        with self.conn:
            user_name = self._user(user.id).name
            emitted = []
            for left in channels:
                self._set_state(left, user.id, "left")
                emitted.append(self._emit(left, "leave", user.id, user_name, now))
        return LeaveResult(channels, emitted)

    def rename(self, user: User, name: str | None) -> RenameResult:
        """Rename the user (§6.3 POST /name): validate (400), uniqueness (409 unless the name key is the
        user's own, i.e. a case change), then emit one ``rename`` event (detail = old name, user_name =
        new name) per active channel. Renaming to the exact current name changes nothing and emits
        nothing.
        """
        new = validate_name(name)
        now = self._now()
        with self.conn:
            current = self._user(user.id)
            owner = self.conn.execute("SELECT id FROM users WHERE name_key = ?", (new.lower(),)).fetchone()
            if owner is not None and owner["id"] != user.id:
                raise self._name_in_use(new)
            if new == current.name:
                return RenameResult(current, current.name)
            self.conn.execute(
                "UPDATE users SET name = ?, name_key = ? WHERE id = ?", (new, new.lower(), user.id)
            )
            emitted = [
                self._emit(channel, "rename", user.id, new, now, detail=current.name)
                for channel in self._active_channels(user.id)
            ]
        return RenameResult(User(user.id, new), current.name, emitted)

    # -- notes, operators, kick (§4.9-§4.11) -------------------------------------------------------

    def _viewer(self, user_id: int) -> dict[str, int]:
        """SQL parameters for the viewer: ``:uid``, and ``:op`` (operator flag) for ``_VISIBLE``."""
        return {"uid": user_id, "op": int(self.is_operator(user_id))}

    def is_operator(self, user_id: int) -> bool:
        """True if the user holds the operator flag and operators are enabled (``config.operator_key``
        set; unsetting it is the kill switch, §4.10). False for unknown users."""
        if not self.config.operator_key:
            return False
        row = self.conn.execute("SELECT operator FROM users WHERE id = ?", (user_id,)).fetchone()
        return row is not None and bool(row["operator"])

    def notes(self, user: User, of: str | None = None) -> NotesResult:
        """A user's notes (§6.3 GET /notes): the caller's own, or with ``of`` (a name or ``u7``) someone
        else's. Anyone may name themselves; naming another user needs the operator flag (403
        otherwise, decided before looking the name up), and an unknown user is 404."""
        return self._notes_of(self._notes_target(user, of, verb="read"))

    def all_notes(self, user: User) -> list[NotesResult]:
        """Every user who has notes, sorted by name (``GET /notes?user=*``). Operators only (403)."""
        if not self.is_operator(user.id):
            raise ChatError(403, "you can only read your own notes", "drop user=")
        rows = self.conn.execute(
            "SELECT u.id, u.name FROM users u WHERE EXISTS (SELECT 1 FROM notes n WHERE n.user_id = u.id) "
            "ORDER BY u.name_key"
        ).fetchall()
        return [self._notes_of(User(row["id"], row["name"])) for row in rows]

    def change_note(
        self, user: User, text: str | None, note_id: str | None = None, of: str | None = None
    ) -> NotesResult:
        """Add, replace or delete one of the caller's notes, or as an operator replace or delete someone
        else's (§6.3 POST /notes, §4.10).

        - no ``note_id``: add ``text`` (400 ``empty note`` when empty or whitespace);
        - ``note_id`` and text: replace that note's text (its id stays, its time updates);
        - ``note_id`` and empty or missing text: delete it.

        ``note_id`` accepts ``n12``, ``N12`` or ``12`` (400 otherwise); an unknown id or someone else's
        note is 404, worded the same either way. A change that would push the total past
        ``config.notes_max`` characters is 413. ``of`` (a name or ``u7``) picks whose notes: naming
        anyone else needs the operator flag (403 otherwise, decided before looking the name up), and
        operators can't add to someone else's notes (400). Returns all the owner's notes with ``action``
        and ``note_id`` set.
        """
        owner = self._notes_target(user, of, verb="change")
        foreign = owner.id != user.id
        empty = text is None or not text.strip()
        nid = None if note_id is None else _parse_note_id(note_id)
        if nid is None and foreign:
            hint = f"add id=<id> to replace or delete one of {owner.name}'s notes"
            raise ChatError(400, "note id required", hint)
        if nid is None and empty:
            raise ChatError(400, "empty note", "send some text (to delete a note, add id=<id>)")
        now = db.format_ts(self._now())
        with self.conn:
            current = self._notes_of(owner)
            action: NoteAction
            if nid is None:
                assert text is not None
                self._check_notes_size(current.chars + len(text))
                cur = self.conn.execute(
                    "INSERT INTO notes (user_id, text, created_at, updated_at) VALUES (?, ?, ?, ?)",
                    (owner.id, text, now, now),
                )
                assert cur.lastrowid is not None
                nid, action = cur.lastrowid, "saved"
            else:
                old = next((n for n in current.notes if n.id == nid), None)
                if old is None:
                    raise _no_note(nid, current.notes, owner.name if foreign else None)
                if empty:
                    self.conn.execute("DELETE FROM notes WHERE id = ?", (nid,))
                    action = "deleted"
                else:
                    assert text is not None
                    self._check_notes_size(current.chars - len(old.text) + len(text))
                    self.conn.execute(
                        "UPDATE notes SET text = ?, updated_at = ? WHERE id = ?", (text, now, nid)
                    )
                    action = "replaced"
            result = self._notes_of(owner)
        result.action, result.note_id = action, nid
        return result

    def kick(self, user: User, target: str | None) -> KickResult:
        """Sign ``target`` (a name or ``u7``) out now (§4.11): revoke their token, and time them out like
        the presence sweeper does but without its presence exemptions: every active membership becomes
        ``timeout`` with a ``leave`` event (detail ``timeout``). The HTTP layer then ends their open
        /wait and SSE connections (``Hub.kick``), so the name is free at once. Operators only (403
        ``not allowed``, decided first). Missing target 400, unknown 404, the caller themselves 400, a
        user active nowhere and not connected 400."""
        if not self.is_operator(user.id):
            raise ChatError(403, "not allowed")
        if not target or not target.strip():
            raise ChatError(400, "user required", "add user=<name>")
        victim = self._find_user(target)
        if victim.id == user.id:
            raise ChatError(400, "that's you", "use POST /leave")
        channels = self._active_channels(victim.id)
        connected = self.presence.is_waiting(victim.id) or self.presence.is_online(victim.id)
        if not channels and not connected:
            raise ChatError(400, f"{victim.name} is not in any channel", "nothing to do")
        now = self._now()
        with self.conn:
            # a fresh hash nobody holds the token for: the old token stops working, the user id stays
            revoked = hash_token(secrets.token_urlsafe(18))
            self.conn.execute("UPDATE users SET token_hash = ? WHERE id = ?", (revoked, victim.id))
            emitted = []
            for channel in channels:
                self._set_state(channel, victim.id, "timeout")
                emitted.append(self._emit(channel, "leave", victim.id, victim.name, now, detail="timeout"))
        return KickResult(victim, channels, emitted)

    # -- status / listings --------------------------------------------------------------------------

    def unread_counts(self, user: User) -> list[UnreadCount]:
        """Per-channel unread counts for the status line (§6.1), only channels with unread > 0,
        sorted by channel name. Empty list when nothing is unread.
        """
        counts = self._unread_by_channel(user.id, self._active_channels(user.id))
        return [UnreadCount(name, unread, for_you) for name, (unread, for_you) in counts.items()]

    def channels(self) -> list[ChannelInfo]:
        """All channels sorted by name with their active member counts (GET /channels)."""
        rows = self.conn.execute(
            "SELECT c.name, COUNT(m.user_id) AS members FROM channels c "
            "LEFT JOIN memberships m ON m.channel = c.name AND m.state = 'active' "
            "GROUP BY c.name ORDER BY c.name"
        ).fetchall()
        return [ChannelInfo(row["name"], row["members"]) for row in rows]

    # -- SSE support --------------------------------------------------------------------------------

    def is_active(self, channel: str, user_id: int) -> bool:
        """Is ``user_id`` an active member of ``channel`` right now (False for unknown channels or users).
        The Hub routes SSE delivery with it (§7: delivery follows membership)."""
        row = self.conn.execute(
            "SELECT 1 FROM memberships WHERE channel = ? AND user_id = ? AND state = 'active'",
            (channel, user_id),
        ).fetchone()
        return row is not None

    def view(self, event: Event, user_id: int) -> Event | None:
        """The event as ``user_id`` sees it: None unless the user is an active member of
        ``event.channel`` and ``can_see`` (or is an operator, who sees every private message, §4.10);
        otherwise a copy with ``for_you`` set (§6.3 /events).
        """
        if not self.is_active(event.channel, user_id):
            return None
        if not (can_see(event, user_id) or self.is_operator(user_id)):
            return None
        return replace(event, for_you=is_notification(event, user_id))

    def events_since(self, user: User, since: int, limit: int = LIMIT_MAX) -> list[Event]:
        """Visible events with ``seq > since`` in the user's active channels, oldest-first, at most
        ``limit`` (clamped to 1..500; the oldest are kept), with ``for_you`` set (SSE resume via
        Last-Event-ID / ``?since=``). No cursor change.
        """
        rows = self.conn.execute(
            f"SELECT {_EVENT_COLS} FROM memberships m "
            "CROSS JOIN events e ON e.channel = m.channel AND e.seq > :since "
            f"WHERE m.user_id = :uid AND m.state = 'active' AND {_VISIBLE} ORDER BY e.seq LIMIT :lim",
            {**self._viewer(user.id), "since": since, "lim": _clamp(limit)},
        ).fetchall()
        return self._events(rows, user.id)

    def presence_of(self, user_id: int) -> list[PresenceChange]:
        """The user's current presence status in each of their active channels, sorted by channel (for
        SSE presence frames when a waiting/SSE counter transitions). Empty for unknown users.
        """
        row = self.conn.execute("SELECT name, last_seen_at FROM users WHERE id = ?", (user_id,)).fetchone()
        if row is None:
            return []
        status, _ = self._status(user_id, row["last_seen_at"], self._now())
        user = User(user_id, row["name"])
        return [PresenceChange(channel, user, status) for channel in self._active_channels(user_id)]

    # -- presence sweep -----------------------------------------------------------------------------

    def sweep_presence(self) -> list[Event]:
        """Time out non-present users (§4.7): every ``active`` membership whose user is not present
        (``now - last_seen_at >= config.presence_timeout``, not waiting, no SSE) becomes ``timeout``
        with a ``leave`` event (detail ``timeout``). No-op when ``presence_timeout == 0``.
        Returns the emitted events, oldest first.
        """
        if self.config.presence_timeout <= 0:
            return []
        now = self._now()
        cutoff = db.format_ts(now - timedelta(seconds=self.config.presence_timeout))
        with self.conn:
            rows = self.conn.execute(
                "SELECT m.channel, m.user_id, u.name FROM memberships m JOIN users u ON u.id = m.user_id "
                "WHERE m.state = 'active' AND u.last_seen_at <= ? ORDER BY m.user_id, m.channel",
                (cutoff,),
            ).fetchall()
            emitted = []
            for row in rows:
                uid = row["user_id"]
                if self.presence.is_waiting(uid) or self.presence.is_online(uid):
                    continue
                self._set_state(row["channel"], uid, "timeout")
                emitted.append(self._emit(row["channel"], "leave", uid, row["name"], now, detail="timeout"))
            return emitted

    # -- helpers: time, users, memberships ----------------------------------------------------------

    def _now(self) -> datetime:
        return self.now().astimezone(UTC)

    def _user(self, user_id: int) -> User:
        """The user's current record (names change, so a caller's ``User`` may be stale)."""
        row = self.conn.execute("SELECT id, name FROM users WHERE id = ?", (user_id,)).fetchone()
        if row is None:
            raise ChatError(401, "unknown token", _AUTH_HINT_UNKNOWN)
        return User(row["id"], row["name"])

    @staticmethod
    def _name_in_use(name: str) -> ChatError:
        return ChatError(409, f'name "{name}" is in use', f'pick another, e.g. "{name[:22]}-2"')

    def _admit(self, name: str, now: datetime, operator_ok: bool = False) -> tuple[User, str]:
        """Token-less join identity (§4.8): create the user, or reclaim the name by rotating the token of
        its current owner when they are not present anywhere. Returns the user and the new plaintext
        token. A reclaimed user keeps their stored display name. An operator's name needs
        ``operator_ok`` (a valid operator key) to be reclaimed; without it the refusal is the plain
        "in use" 409, so it reveals nothing (§4.8, §4.10)."""
        token = secrets.token_urlsafe(18)
        stamp = db.format_ts(now)
        row = self.conn.execute(
            "SELECT id, name, operator FROM users WHERE name_key = ?", (name.lower(),)
        ).fetchone()
        if row is None:
            cur = self.conn.execute(
                "INSERT INTO users (name, name_key, token_hash, created_at, last_seen_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (name, name.lower(), hash_token(token), stamp, stamp),
            )
            assert cur.lastrowid is not None
            return User(cur.lastrowid, name), token
        uid = row["id"]
        if self._active_channels(uid) or self.presence.is_waiting(uid) or self.presence.is_online(uid):
            raise self._name_in_use(name)
        if row["operator"] and not operator_ok:
            raise self._name_in_use(name)
        self.conn.execute(
            "UPDATE users SET token_hash = ?, last_seen_at = ? WHERE id = ?", (hash_token(token), stamp, uid)
        )
        return User(uid, row["name"]), token

    def _operator_key_ok(self, key: str) -> bool:
        expected = self.config.operator_key
        return bool(expected) and hmac.compare_digest(key.encode(), expected.encode())

    def _find_user(self, ref: str) -> User:
        """A user by ``u7`` or by name (case-insensitive); 404 when there is none."""
        ref = ref.strip()
        match = USER_REF_RE.fullmatch(ref)
        if match is not None:
            query, arg = "SELECT id, name FROM users WHERE id = ?", int(match.group(1))
        else:
            query, arg = "SELECT id, name FROM users WHERE name_key = ?", ref.lower()
        row = self.conn.execute(query, (arg,)).fetchone()
        if row is None:
            raise ChatError(404, f'no user "{ref}"', "check the name with GET /who")
        return User(row["id"], row["name"])

    def _notes_target(self, user: User, of: str | None, *, verb: str) -> User:
        """Whose notes a ``user=`` parameter names: the caller when omitted or naming themselves; anyone
        for an operator. Non-operators naming someone else get 403 before any lookup, so they can't
        probe which names exist through it."""
        me = self._user(user.id)
        ref = (of or "").strip()
        if not ref or ref.lower() in (me.name.lower(), f"u{me.id}"):
            return me
        if not self.is_operator(user.id):
            raise ChatError(403, f"you can only {verb} your own notes", "drop user=")
        return self._find_user(ref)

    def _notes_of(self, user: User) -> NotesResult:
        rows = self.conn.execute(
            "SELECT id, text, updated_at FROM notes WHERE user_id = ? ORDER BY id", (user.id,)
        ).fetchall()
        notes = [Note(row["id"], db.parse_ts(row["updated_at"]), row["text"]) for row in rows]
        return NotesResult(user, notes, sum(len(n.text) for n in notes), self.config.notes_max)

    def _check_notes_size(self, total: int) -> None:
        if total > self.config.notes_max:
            raise ChatError(
                413,
                f"notes full ({total} > {self.config.notes_max} chars)",
                "merge or shorten notes, or delete one with id=<id> and empty text",
            )

    def _channels_in_state(self, user_id: int, state: str) -> list[str]:
        rows = self.conn.execute(
            "SELECT channel FROM memberships WHERE user_id = ? AND state = ? ORDER BY channel",
            (user_id, state),
        ).fetchall()
        return [row[0] for row in rows]

    def _active_channels(self, user_id: int) -> list[str]:
        return self._channels_in_state(user_id, "active")

    def _require_active(self, user_id: int, channel: str | None) -> str:
        """Normalise ``channel`` and require an active membership in it (403 otherwise)."""
        name = normalize_channel(channel)
        if not self.is_active(name, user_id):
            raise _not_member(name)
        return name

    def _scope(self, user_id: int, channel: str | None) -> list[str]:
        """Channels a read-like call covers: all active ones, or just the named one (403 if not active)."""
        if channel is None:
            return self._active_channels(user_id)
        return [self._require_active(user_id, channel)]

    def _single_channel(self, user_id: int, channel: str | None, *, ambiguous_hint: str) -> str:
        """The named channel (403 if not active), or the user's only active channel (400 if none/several)."""
        if channel is not None:
            return self._require_active(user_id, channel)
        channels = self._active_channels(user_id)
        if not channels:
            raise _no_channels()
        if len(channels) > 1:
            raise ChatError(400, "you are in " + ", ".join(f"#{c}" for c in channels), ambiguous_hint)
        return channels[0]

    def _set_state(self, channel: str, user_id: int, state: str) -> None:
        self.conn.execute(
            "UPDATE memberships SET state = ? WHERE channel = ? AND user_id = ?", (state, channel, user_id)
        )

    def _activate(self, channel: str, user_id: int, now: datetime) -> None:
        """First join or rejoin (§4.3): membership active, both cursors at the channel's max seq."""
        (head,) = self.conn.execute(
            "SELECT COALESCE(MAX(seq), 0) FROM events WHERE channel = ?", (channel,)
        ).fetchone()
        self.conn.execute(
            "INSERT INTO memberships (channel, user_id, state, joined_at, read_seq, notify_seq) "
            "VALUES (?, ?, 'active', ?, ?, ?) "
            "ON CONFLICT (channel, user_id) DO UPDATE SET state = 'active', joined_at = excluded.joined_at, "
            "read_seq = excluded.read_seq, notify_seq = excluded.notify_seq",
            (channel, user_id, db.format_ts(now), head, head),
        )

    def _member_rows(self, channel: str) -> list[db.Row]:
        """Active members of ``channel`` (id, name, last_seen_at), sorted by name case-insensitively."""
        return self.conn.execute(
            "SELECT u.id, u.name, u.last_seen_at FROM memberships m JOIN users u ON u.id = m.user_id "
            "WHERE m.channel = ? AND m.state = 'active' ORDER BY u.name_key",
            (channel,),
        ).fetchall()

    def _members(self, channel: str, viewer_id: int, now: datetime) -> list[Member]:
        members = []
        for row in self._member_rows(channel):
            status, idle = self._status(row["id"], row["last_seen_at"], now)
            members.append(Member(User(row["id"], row["name"]), status, row["id"] == viewer_id, idle))
        return members

    def _status(self, user_id: int, last_seen_at: str, now: datetime) -> tuple[Status, int | None]:
        """Presence status and idle minutes (DECISIONS precedence: waiting, online, idle, active)."""
        if self.presence.is_waiting(user_id):
            return "waiting", None
        if self.presence.is_online(user_id):
            return "online", None
        idle = (now - db.parse_ts(last_seen_at)).total_seconds()
        if idle >= IDLE_AFTER:
            return "idle", int(idle // 60)
        return "active", None

    # -- helpers: events and cursors ----------------------------------------------------------------

    def _emit(
        self,
        channel: str,
        kind: Kind,
        user_id: int,
        user_name: str,
        now: datetime,
        *,
        text: str | None = None,
        detail: str | None = None,
        to_all: bool = False,
        private: bool = False,
        targets: dict[int, str] | None = None,
    ) -> Event:
        """Insert one event (and its targets: user id -> name) and return it (``for_you`` False)."""
        targets = targets or {}
        cur = self.conn.execute(
            "INSERT INTO events (channel, ts, kind, user_id, user_name, text, detail, to_all, private) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (channel, db.format_ts(now), kind, user_id, user_name, text, detail, int(to_all), int(private)),
        )
        seq = cur.lastrowid
        assert seq is not None
        self.conn.executemany(
            "INSERT INTO event_targets (seq, user_id) VALUES (?, ?)", [(seq, uid) for uid in targets]
        )
        return Event(
            seq=seq,
            channel=channel,
            ts=now,
            kind=kind,
            user_id=user_id,
            user_name=user_name,
            text=text,
            detail=detail,
            to_all=to_all,
            private=private,
            targets=frozenset(targets),
            mentions=_order_mentions(text, targets.values()),
        )

    def _events(self, rows: Sequence[db.Row], viewer_id: int) -> list[Event]:
        """Build Events from ``_EVENT_COLS`` rows, loading targets in one query; ``for_you`` per viewer."""
        msg_seqs = [row["seq"] for row in rows if row["kind"] == "msg"]
        targets: dict[int, dict[int, str]] = defaultdict(dict)
        if msg_seqs:
            placeholders = ", ".join("?" * len(msg_seqs))
            for t in self.conn.execute(
                "SELECT t.seq, t.user_id, u.name FROM event_targets t JOIN users u ON u.id = t.user_id "
                f"WHERE t.seq IN ({placeholders})",
                msg_seqs,
            ):
                targets[t["seq"]][t["user_id"]] = t["name"]
        events = []
        for row in rows:
            hits = targets.get(row["seq"], {})
            event = Event(
                seq=row["seq"],
                channel=row["channel"],
                ts=db.parse_ts(row["ts"]),
                kind=row["kind"],
                user_id=row["user_id"],
                user_name=row["user_name"],
                text=row["text"],
                detail=row["detail"],
                to_all=bool(row["to_all"]),
                private=bool(row["private"]),
                targets=frozenset(hits),
                mentions=_order_mentions(row["text"], hits.values()),
            )
            events.append(replace(event, for_you=is_notification(event, viewer_id)))
        return events

    def _head(self) -> int:
        """The highest seq ever assigned (0 when there are no events)."""
        (head,) = self.conn.execute("SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()
        return head

    def _advance(self, user_id: int, channels: Sequence[str], upto: int, *, read: bool) -> None:
        """Raise ``notify_seq`` (and with ``read`` also ``read_seq``) to at least ``upto`` in ``channels``.
        Cursors never move backwards and ``notify_seq >= read_seq`` is preserved."""
        in_sql, params = _in_list(channels)
        sets = "notify_seq = MAX(notify_seq, :upto)"
        if read:
            sets += ", read_seq = MAX(read_seq, :upto)"
        self.conn.execute(
            f"UPDATE memberships SET {sets} "
            f"WHERE user_id = :uid AND state = 'active' AND channel IN ({in_sql})",
            {**params, "uid": user_id, "upto": upto},
        )

    def _take_unread(self, user_id: int, channels: Sequence[str], limit: int) -> ReadResult:
        """Read semantics shared by read, catch-up and wait (§4.3, §6.3 /read): the oldest ``limit``
        unread visible events (not own) in ``channels``, then advance both cursors to the last one
        returned (or to the head when nothing is left), so a truncated batch never skips events."""
        if not channels:
            return ReadResult()
        limit = max(limit, 0)
        source, params = _after_cursor("read_seq", channels)
        params.update(self._viewer(user_id))
        rows = self.conn.execute(
            f"SELECT {_EVENT_COLS} {source} AND {_UNREAD} ORDER BY e.seq LIMIT :lim",
            {**params, "lim": limit + 1},
        ).fetchall()
        more = 0
        if len(rows) > limit:
            (total,) = self.conn.execute(f"SELECT COUNT(*) {source} AND {_UNREAD}", params).fetchone()
            more = total - limit
        events = self._events(rows[:limit], user_id)
        if not more:
            self._advance(user_id, channels, self._head(), read=True)
        elif events:
            self._advance(user_id, channels, events[-1].seq, read=True)
        return ReadResult(events, more)

    def _unread_by_channel(self, user_id: int, channels: Sequence[str]) -> dict[str, tuple[int, int]]:
        """``{channel: (unread, for_you)}`` for channels with unread visible events after ``read_seq``
        (not own), sorted by channel; ``for_you`` counts the notifications among them (§4.6)."""
        if not channels:
            return {}
        source, params = _after_cursor("read_seq", channels)
        rows = self.conn.execute(
            f"SELECT m.channel, COUNT(*) AS unread, SUM({_NOTIFICATION}) AS for_you {source} AND {_UNREAD} "
            "GROUP BY m.channel ORDER BY m.channel",
            {**params, **self._viewer(user_id)},
        ).fetchall()
        return {row["channel"]: (row["unread"], row["for_you"]) for row in rows}

    def _history(self, user_id: int, channel: str, before: int | None, limit: int) -> list[Event]:
        """The latest ``limit`` events of ``channel`` visible to the user with ``seq < before``,
        oldest first. Own events included; no cursor change."""
        if limit <= 0:
            return []
        bound = "" if before is None else "AND e.seq < :before"
        rows = self.conn.execute(
            f"SELECT * FROM (SELECT {_EVENT_COLS} FROM events e WHERE e.channel = :ch {bound} AND {_VISIBLE} "
            "ORDER BY e.seq DESC LIMIT :lim) ORDER BY seq",
            {**self._viewer(user_id), "ch": channel, "before": before, "lim": limit},
        ).fetchall()
        return self._events(rows, user_id)
