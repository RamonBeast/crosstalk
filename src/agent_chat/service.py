"""Domain logic: users, channels, memberships, events, visibility, notifications, presence.

Pure logic, no HTTP (PLAN.md §3 "Layering"). Methods take/return the dataclasses below and raise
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

import re
import sqlite3
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Literal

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

READ_LIMIT_DEFAULT = 100  # §6.3 /read
HISTORY_LIMIT_DEFAULT = 50  # §6.3 /history
LIMIT_MAX = 500  # §6.3 /read, /history
INBOX_LIMIT = 100  # DECISIONS.md: cap on notifications returned by one /inbox call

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
    401 missing or unknown token, 403 wrong join key or not an active member of the named channel,
    409 name in use, 413 message too long, 429 rate limited.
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


@dataclass
class JoinResult:
    """Result of ``Service.join`` (§6.3 POST /join).

    - ``token``: plaintext token, only when newly issued (new user or name reclaim), else None.
    - ``already_active``: the caller was already active in the channel (idempotent join, no event).
    - ``history``: True when ``messages`` are the last ``history_on_join`` visible messages (first join or
      rejoin after an explicit leave); False when ``messages`` is catch-up (unread events, cursors
      advanced, limit ``catchup_limit``), with ``more`` remaining.
    - ``note``: e.g. ``you are alice; use POST /name to rename`` when a token-holder passes another name.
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
    """

    user: User
    channels: list[str]
    members: dict[str, list[Member]]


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
    raise NotImplementedError


def validate_name(name: str | None) -> str:
    """Return ``name`` stripped of surrounding whitespace if valid (§4.1), else raise ChatError(400).

    Invalid: missing/empty, not matching ``NAME_RE``, or in ``RESERVED_NAMES`` (case-insensitive).
    """
    raise NotImplementedError


def normalize_channel(channel: str | None) -> str:
    """Strip whitespace and one leading ``#``, lower-case, validate against ``CHANNEL_RE`` (§4.2).

    Raises ChatError(400) when missing or invalid. ``*`` is NOT accepted here (only ``leave`` handles it).
    """
    raise NotImplementedError


def parse_mentions(text: str) -> list[str]:
    """All ``@names`` in ``text`` per ``MENTION_RE`` (§4.5), in order of first appearance, deduplicated
    case-insensitively (first spelling kept). ``@all`` is returned like any other name.

    >>> parse_mentions("@bob hi @Alice, mail a@b.com; @BOB again")
    ['bob', 'Alice']
    """
    raise NotImplementedError


def can_see(event: Event, user_id: int) -> bool:
    """Event-level visibility (§4.5): ``not private or sender == user or user in targets``.

    Does NOT check membership; callers must also require an active membership in ``event.channel``.
    """
    raise NotImplementedError


def is_notification(event: Event, user_id: int) -> bool:
    """Notification predicate (§4.6): the event was not caused by the user, and it is a ``msg``
    targeting the user, a ``msg`` with ``to_all``, or a ``join``/``leave``/``rename``.

    Does NOT check membership or visibility (a private msg targeting the user is visible to them).
    """
    raise NotImplementedError


# --- service ---------------------------------------------------------------------------------------


class Service:
    """All domain operations on one SQLite connection (schema must already exist: ``db.init_schema``).

    ``now`` is the injectable clock (timezone-aware UTC) used for timestamps, presence and idle times.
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
        raise NotImplementedError

    def touch(self, user: User) -> list[Event]:
        """Record activity (§6.1 "Activity", §4.3): set ``last_seen_at = now`` and reactivate every
        ``timeout`` membership of the user (cursors kept), emitting a ``join`` event with
        ``detail='back'`` in each. ``left`` memberships are not touched. Returns the emitted events.
        """
        raise NotImplementedError

    # -- operations ---------------------------------------------------------------------------------

    def join(
        self,
        channel: str | None,
        name: str | None = None,
        *,
        user: User | None = None,
        key: str | None = None,
    ) -> JoinResult:
        """Join a channel (§6.3 POST /join, §4.3, §4.8).

        Without ``user`` (no token): ``name`` and ``channel`` are required; when ``config.join_key`` is
        set, ``key`` must equal it, else ChatError(403, "join key required", "add key=<key>"). Creates
        the user with a fresh token, or reclaims ``name`` if its owner has no active membership, is not
        waiting and has no SSE connection (token rotated on the same user id), else ChatError(409)
        ``name "alice" is in use`` with hint ``pick another, e.g. "alice-2"``.

        With ``user`` (token holder): ``channel`` required, ``name`` ignored, ``key`` not checked; if
        ``name`` is given and differs case-insensitively from the user's name, set ``note``.

        Creates the channel if new. First join or rejoin after ``left``: membership becomes active,
        both cursors = channel max seq, a ``join`` event is emitted, and ``messages`` holds the last
        ``config.history_on_join`` visible messages (``history=True``). Already active: no event,
        ``messages`` is catch-up (``history=False``, cursors advanced).
        """
        raise NotImplementedError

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

        The sender's own message is excluded from their catch-up; catch-up uses limit
        ``config.catchup_limit`` and advances the cursors past everything returned (and past the sent
        message).
        """
        raise NotImplementedError

    def read(self, user: User, channel: str | None = None, limit: int = READ_LIMIT_DEFAULT) -> ReadResult:
        """Unread visible events oldest-first (§6.3 GET /read), across all active channels or the named
        one (403 if not active there). Own events are skipped. Sets ``read_seq`` (and raises
        ``notify_seq`` to at least it) up to the last event returned. ``limit`` clamped to 1..500.
        """
        raise NotImplementedError

    def pending(self, user: User, channel: str | None = None, all: bool = False) -> bool:
        """Wait check (§6.3 GET /wait step 1): True if any notification exists after ``notify_seq``
        (with ``all=True``: any unread visible event after ``read_seq``), in the user's active channels
        or the named one. Read-only.
        """
        raise NotImplementedError

    def inbox(self, user: User, channel: str | None = None) -> InboxResult:
        """New notifications only (§6.3 GET /inbox): returns notifications after ``notify_seq`` and
        advances only ``notify_seq`` past those returned; ``read_seq`` is unchanged.
        """
        raise NotImplementedError

    def who(self, user: User, channel: str | None = None) -> WhoResult:
        """The caller, their channels, and members with presence (§6.3 GET /who, §4.7)."""
        raise NotImplementedError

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
        raise NotImplementedError

    def leave(self, user: User, channel: str | None = None) -> LeaveResult:
        """Leave one channel, or all with ``channel='*'`` (§6.3 POST /leave). Membership → ``left``,
        emits ``leave`` (detail None). Omitted channel: the single active channel, else 400 asking for
        ``channel=<name>`` or ``channel=*``. Named channel not active → 403. ``*`` with no channels → 400.
        """
        raise NotImplementedError

    def rename(self, user: User, name: str | None) -> RenameResult:
        """Rename the user (§6.3 POST /name): validate (400), uniqueness (409 unless the name key is the
        user's own, i.e. a case change), then emit one ``rename`` event (detail = old name, user_name =
        new name) per active channel.
        """
        raise NotImplementedError

    # -- status / listings --------------------------------------------------------------------------

    def unread_counts(self, user: User) -> list[UnreadCount]:
        """Per-channel unread counts for the status line (§6.1), only channels with unread > 0,
        sorted by channel name. Empty list when nothing is unread.
        """
        raise NotImplementedError

    def channels(self) -> list[ChannelInfo]:
        """All channels sorted by name with their active member counts (GET /channels)."""
        raise NotImplementedError

    # -- SSE support --------------------------------------------------------------------------------

    def view(self, event: Event, user_id: int) -> Event | None:
        """The event as ``user_id`` sees it: None unless the user is an active member of
        ``event.channel`` and ``can_see``; otherwise a copy with ``for_you`` set (§6.3 /events).
        """
        raise NotImplementedError

    def events_since(self, user: User, since: int, limit: int = LIMIT_MAX) -> list[Event]:
        """Visible events with ``seq > since`` in the user's active channels, oldest-first, at most
        ``limit``, with ``for_you`` set (SSE resume via Last-Event-ID / ``?since=``). No cursor change.
        """
        raise NotImplementedError

    def presence_of(self, user_id: int) -> list[PresenceChange]:
        """The user's current presence status in each of their active channels (for SSE presence
        frames when a waiting/SSE counter transitions).
        """
        raise NotImplementedError

    # -- presence sweep -----------------------------------------------------------------------------

    def sweep_presence(self) -> list[Event]:
        """Time out non-present users (§4.7): every ``active`` membership whose user is not present
        (``now - last_seen_at >= config.presence_timeout``, not waiting, no SSE) becomes ``timeout``
        with a ``leave`` event (detail ``timeout``). No-op when ``presence_timeout == 0``.
        Returns the emitted events.
        """
        raise NotImplementedError
