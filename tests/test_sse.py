"""GET /events (SSE) and its service/hub/render building blocks (PLAN.md §6.3, §6.5, §4.5-§4.7, §7).

Live tests talk to a real uvicorn server through ``SSEReader``: a background thread that streams
``GET /events`` with httpx, parses frames (``id:``/``event:``/``data:`` lines, blank-line terminated,
``:`` comments) and lets the test wait for frames matching a predicate, always with a deadline.

Negative checks ("this frame must NOT arrive") use a barrier: the test posts a marker message that the
stream is allowed to see, waits for it, then inspects everything received before the marker. SSE frames
arrive in order, so this is deterministic and needs no sleeping.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import socket
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

import httpx
import pytest

from agent_chat.config import Config
from agent_chat.hub import Hub
from agent_chat.render import sse_event_frame, sse_presence_frame
from agent_chat.service import Event, PresenceChange, User

DEADLINE = 5.0  # default wait for any frame / condition, seconds
TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")

# --- SSE reader ------------------------------------------------------------------------------------


class SSEReader:
    """Streams ``GET /events`` in a daemon thread and collects parsed frames.

    A frame is a dict: ``id`` (str|None), ``event`` (str|None), ``data`` (str|None), ``json`` (parsed data
    or None), ``comment`` (text of a ``:`` comment line, else None) and ``raw`` (the frame's lines).
    """

    def __init__(self, url: str, *, params=None, headers=None) -> None:
        self.url, self.params, self.headers_out = url, params, headers
        self.status: int | None = None
        self.headers: httpx.Headers | None = None
        self.body = ""
        self.error: BaseException | None = None
        self.frames: list[dict] = []
        self.ended = threading.Event()
        self._opened = threading.Event()
        self._cond = threading.Condition()
        self._pos = 0
        self._sock: socket.socket | None = None
        self._thread = threading.Thread(target=self._run, name="sse-reader", daemon=True)
        self._thread.start()
        self._opened.wait(DEADLINE)

    def _push(self, frame: dict) -> None:
        with self._cond:
            self.frames.append(frame)
            self._cond.notify_all()

    def _run(self) -> None:
        try:
            timeout = httpx.Timeout(10.0, read=30.0)
            with httpx.stream(
                "GET", self.url, params=self.params, headers=self.headers_out, timeout=timeout
            ) as resp:
                self.status, self.headers = resp.status_code, resp.headers
                net = resp.extensions.get("network_stream")
                self._sock = net.get_extra_info("socket") if net is not None else None
                self._opened.set()
                if resp.status_code != 200:
                    self.body = resp.read().decode(errors="replace")
                    return
                raw: list[str] = []
                fields: dict[str, list[str]] = {}
                for line in resp.iter_lines():
                    if line == "":
                        if fields:
                            self._push(self._frame(raw, fields))
                        raw, fields = [], {}
                    elif line.startswith(":"):
                        self._push(self._frame([line], {}, comment=line[1:].strip()))
                    else:
                        raw.append(line)
                        name, _, value = line.partition(":")
                        fields.setdefault(name, []).append(value[1:] if value.startswith(" ") else value)
        except BaseException as exc:
            self.error = exc
        finally:
            self._opened.set()
            self.ended.set()
            with self._cond:
                self._cond.notify_all()

    @staticmethod
    def _frame(raw: list[str], fields: dict[str, list[str]], comment: str | None = None) -> dict:
        data = "\n".join(fields["data"]) if "data" in fields else None
        parsed = None
        if data is not None:
            try:
                parsed = json.loads(data)
            except ValueError:
                parsed = None
        return {
            "id": fields["id"][-1] if "id" in fields else None,
            "event": fields["event"][-1] if "event" in fields else None,
            "data": data,
            "json": parsed,
            "comment": comment,
            "raw": raw,
        }

    def snapshot(self) -> list[dict]:
        with self._cond:
            return list(self.frames)

    def expect(self, pred: Callable[[dict], bool], timeout: float = DEADLINE) -> dict:
        """Return the first not-yet-consumed frame matching ``pred`` (earlier frames are skipped over)."""
        deadline = time.monotonic() + timeout
        with self._cond:
            while True:
                while self._pos < len(self.frames):
                    frame = self.frames[self._pos]
                    self._pos += 1
                    if pred(frame):
                        return frame
                if self.ended.is_set():
                    pytest.fail(
                        f"stream ended before the expected frame (error={self.error!r}); got {self._dump()}"
                    )
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    pytest.fail(f"timed out after {timeout}s waiting for a frame; got {self._dump()}")
                self._cond.wait(remaining)

    def _dump(self) -> str:
        return json.dumps([f["raw"] for f in self.frames])

    def close(self) -> None:
        sock = self._sock
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)  # wakes the blocked read and tells the server we are gone
        self._thread.join(3)


@pytest.fixture
def sse(make_server):
    """``sse(base, token=None, *, since=None, last_event_id=None, headers=None, sync=True)`` -> SSEReader.

    Asserts a 200 stream. With ``sync`` it then waits (best effort, 2 s) until the server reports the
    user as ``online`` in /who, so the subscription exists before the test starts sending events.
    All readers are closed at teardown (before the server stops).
    """
    readers: list[SSEReader] = []

    def open_stream(base, token=None, *, since=None, last_event_id=None, headers=None, sync=True):
        params = {}
        if token and headers is None:
            params["token"] = token
        if since is not None:
            params["since"] = str(since)
        hdrs = dict(headers or {})
        if last_event_id is not None:
            hdrs["Last-Event-ID"] = str(last_event_id)
        reader = SSEReader(f"{base}/events", params=params or None, headers=hdrs or None)
        readers.append(reader)
        assert reader.status == 200, (
            f"GET /events -> {reader.status} {reader.body!r} (error={reader.error!r})"
        )
        if sync and token:
            _wait_online(base, token)
        return reader

    yield open_stream
    for reader in readers:
        reader.close()


# --- HTTP helpers ----------------------------------------------------------------------------------


@dataclass
class Actor:
    name: str
    token: str
    id: str  # "u7"

    @property
    def ref(self) -> dict:
        return {"id": self.id, "name": self.name}


def cast(base, join, channel, *names) -> tuple[Actor, ...]:
    out = []
    for name in names:
        j = join(base, name, channel)
        out.append(Actor(name, j["token"], j["user"]["id"]))
    return tuple(out)


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def post(base, path, actor, **data) -> dict:
    r = httpx.post(
        f"{base}{path}", params={"format": "json"}, data=data, headers=_bearer(actor.token), timeout=5
    )
    assert r.status_code == 200, f"POST {path} {data} -> {r.status_code} {r.text}"
    return r.json()


def get(base, path, actor, **params) -> dict:
    r = httpx.get(
        f"{base}{path}", params={"format": "json", **params}, headers=_bearer(actor.token), timeout=5
    )
    assert r.status_code == 200, f"GET {path} {params} -> {r.status_code} {r.text}"
    return r.json()


def say(base, actor, text, *, private=False, channel=None) -> None:
    data = {"text": text}
    if private:
        data["private"] = "1"
    if channel:
        data["channel"] = channel
    post(base, "/send", actor, **data)


def head_seq(base, actor, channel) -> int:
    msgs = get(base, "/history", actor, channel=channel, limit=500)["messages"]
    return max(m["seq"] for m in msgs)


def status_of(base, viewer: Actor, channel: str, name: str) -> str | None:
    members = get(base, "/who", viewer, channel=channel)["members"].get(channel, [])
    for m in members:
        if m["name"] == name:
            return m["status"]
    return None


def wait_until(cond: Callable[[], bool], timeout: float = DEADLINE, interval: float = 0.03) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(interval)
    return cond()


def _wait_online(base: str, token: str, timeout: float = 2.0) -> bool:
    def online() -> bool:
        r = httpx.get(f"{base}/who", params={"format": "json"}, headers=_bearer(token), timeout=5)
        if r.status_code != 200:
            return False
        return any(
            m.get("you") and m.get("status") in ("online", "waiting")
            for members in r.json().get("members", {}).values()
            for m in members
        )

    return wait_until(online, timeout)


# --- frame predicates ------------------------------------------------------------------------------


def is_msg(text: str) -> Callable[[dict], bool]:
    return lambda f: f["event"] == "msg" and f["json"]["text"] == text


def is_kind(kind: str, name: str | None = None) -> Callable[[dict], bool]:
    return lambda f: f["event"] == kind and (name is None or f["json"]["user"]["name"] == name)


def is_presence(name: str, status: str | None = None) -> Callable[[dict], bool]:
    return lambda f: (
        f["event"] == "presence"
        and f["json"]["user"]["name"] == name
        and (status is None or f["json"]["status"] == status)
    )


def msg_texts(reader: SSEReader) -> list[str]:
    return [f["json"]["text"] for f in reader.snapshot() if f["event"] == "msg"]


# --- auth ------------------------------------------------------------------------------------------


def test_events_without_token_is_401_not_a_stream(server):
    r = httpx.get(f"{server}/events", timeout=DEADLINE)
    assert r.status_code == 401
    assert not r.headers.get("content-type", "").startswith("text/event-stream")
    assert r.text.startswith("error:")


def test_events_with_unknown_token_is_401_not_a_stream(server):
    r = httpx.get(f"{server}/events", params={"token": "definitely-not-a-token"}, timeout=DEADLINE)
    assert r.status_code == 401
    assert not r.headers.get("content-type", "").startswith("text/event-stream")
    assert r.text.startswith("error:")


def test_events_token_query_param_opens_event_stream(server, join, sse):
    (alice,) = cast(server, join, "build", "alice")
    reader = sse(server, alice.token)
    assert reader.status == 200
    assert reader.headers["content-type"].startswith("text/event-stream")


def test_events_accepts_bearer_header_too(server, join, sse):
    (alice,) = cast(server, join, "build", "alice")
    reader = sse(server, alice.token, headers=_bearer(alice.token))
    assert reader.headers["content-type"].startswith("text/event-stream")


# --- live delivery ---------------------------------------------------------------------------------


def test_public_message_arrives_as_msg_frame_with_spec_json(server, join, sse):
    alice, bob = cast(server, join, "build", "alice", "bob")
    reader = sse(server, alice.token)
    say(server, bob, "hello team")
    frame = reader.expect(is_msg("hello team"))
    data = frame["json"]

    # exact wire format: id / event / data lines, in this order, nothing else
    assert frame["raw"] == [f"id: {data['seq']}", "event: msg", f"data: {frame['data']}"]
    assert frame["id"] == str(data["seq"])
    # §6.5 object
    assert isinstance(data["seq"], int)
    assert data["channel"] == "build"
    assert TS_RE.match(data["ts"])
    assert data["kind"] == "msg"
    assert data["user"] == bob.ref
    assert data["text"] == "hello team"
    assert data["detail"] is None
    assert data["mentions"] == []
    assert data["all"] is False
    assert data["private"] is False
    assert data["for_you"] is False
    assert set(data) >= {
        "seq",
        "channel",
        "ts",
        "kind",
        "user",
        "text",
        "detail",
        "mentions",
        "all",
        "private",
        "for_you",
    }


def test_multiline_and_unicode_text_stays_in_one_data_line(server, join, sse):
    alice, bob = cast(server, join, "build", "alice", "bob")
    reader = sse(server, alice.token)
    text = "line one\nline two — ünïcode ✓\n\nafter blank"
    say(server, bob, text)
    frame = reader.expect(is_msg(text))
    assert len([ln for ln in frame["raw"] if ln.startswith("data:")]) == 1
    assert frame["json"]["text"] == text


def test_mentions_and_all_flag_in_event_json(server, join, sse):
    alice, bob, _carol = cast(server, join, "build", "alice", "bob", "carol")
    reader = sse(server, alice.token)
    say(server, bob, "@carol and @bob ping")
    say(server, bob, "@all heads up")
    data = reader.expect(is_msg("@carol and @bob ping"))["json"]
    # ASSUMPTION: `mentions` lists the display names of the target users (DECISIONS: "names of the
    # target users"); order is not specified, so compare sorted.
    assert sorted(data["mentions"]) == ["bob", "carol"]
    assert data["all"] is False
    all_data = reader.expect(is_msg("@all heads up"))["json"]
    assert all_data["all"] is True


def test_join_leave_and_rename_events_arrive_with_their_kinds(server, join, sse):
    (alice,) = cast(server, join, "build", "alice")
    reader = sse(server, alice.token)

    bob_join = join(server, "bob", "build")
    bob = Actor("bob", bob_join["token"], bob_join["user"]["id"])
    f = reader.expect(is_kind("join", "bob"))
    assert f["json"]["kind"] == "join" and f["json"]["channel"] == "build"
    assert f["json"]["user"] == bob.ref
    assert f["id"] == str(f["json"]["seq"])

    post(server, "/name", bob, name="bobby")
    f = reader.expect(is_kind("rename"))
    assert f["json"]["user"] == {"id": bob.id, "name": "bobby"}  # name snapshot at event time = the new name
    assert f["json"]["detail"] == "bob"  # DECISIONS/§4.4: detail = old name

    post(server, "/leave", bob, channel="build")
    f = reader.expect(is_kind("leave"))
    assert f["json"]["user"] == {"id": bob.id, "name": "bobby"}
    assert f["json"]["detail"] is None


def test_stream_picks_up_a_channel_joined_after_connecting(server, join, sse):
    # ASSUMPTION: delivery follows *current* membership (§7: hub pushes to subscribers who are active
    # members of the event's channel), so joining a second channel mid-stream starts delivering it.
    alice, bob = cast(server, join, "build", "alice", "bob")
    join(server, bob.name, "ops", token=bob.token)
    reader = sse(server, alice.token)
    join(server, None, "ops", token=alice.token)
    say(server, bob, "hello ops", channel="ops")
    f = reader.expect(is_msg("hello ops"))
    assert f["json"]["channel"] == "ops"


# --- visibility ------------------------------------------------------------------------------------


def test_private_message_reaches_sender_and_target_but_not_third_member(server, join, sse):
    alice, bob, carol = cast(server, join, "build", "alice", "bob", "carol")
    alice_stream, bob_stream, carol_stream = (sse(server, u.token) for u in (alice, bob, carol))

    say(server, alice, "@bob the vault code is 1234", private=True)
    say(server, alice, "marker-1")

    at_bob = bob_stream.expect(is_msg("@bob the vault code is 1234"))["json"]
    assert at_bob["private"] is True
    assert at_bob["for_you"] is True
    assert at_bob["user"] == alice.ref

    at_alice = alice_stream.expect(is_msg("@bob the vault code is 1234"))["json"]
    assert at_alice["private"] is True
    assert at_alice["for_you"] is False  # own message

    carol_stream.expect(is_msg("marker-1"))
    assert "@bob the vault code is 1234" not in msg_texts(carol_stream)
    assert not any("vault" in (f["data"] or "") for f in carol_stream.snapshot())


def test_private_message_is_hidden_from_third_member_on_replay_too(server, join, sse):
    alice, _bob, carol = cast(server, join, "build", "alice", "bob", "carol")
    cursor = head_seq(server, alice, "build")
    say(server, alice, "@bob hush", private=True)
    say(server, alice, "public after")
    reader = sse(server, carol.token, since=cursor)
    reader.expect(is_msg("public after"))
    assert msg_texts(reader) == ["public after"]


def test_events_from_channels_you_are_not_in_are_not_delivered(server, join, sse):
    (alice,) = cast(server, join, "build", "alice")
    bob, carol = cast(server, join, "ops", "bob", "carol")
    reader = sse(server, alice.token)
    (dave,) = cast(server, join, "build", "dave")

    say(server, bob, "ops chatter", channel="ops")
    post(server, "/name", carol, name="carol2")  # a rename in ops
    say(server, dave, "marker-build")
    reader.expect(is_msg("marker-build"))

    assert "ops chatter" not in msg_texts(reader)
    assert not [f for f in reader.snapshot() if f["json"] and f["json"].get("channel") == "ops"]


def test_events_after_you_left_a_channel_are_not_delivered(server, join, sse):
    alice, bob = cast(server, join, "build", "alice", "bob")
    join(server, "alice", "ops", token=alice.token)
    join(server, "bob", "ops", token=bob.token)
    reader = sse(server, alice.token)

    post(server, "/leave", alice, channel="ops")
    say(server, bob, "ops after leave", channel="ops")
    say(server, bob, "marker-build", channel="build")
    reader.expect(is_msg("marker-build"))
    assert "ops after leave" not in msg_texts(reader)


# --- for_you ---------------------------------------------------------------------------------------


def test_for_you_flag_matches_notification_rules(server, join, sse):
    alice, bob, _carol = cast(server, join, "build", "alice", "bob", "carol")
    reader = sse(server, alice.token)

    say(server, bob, "just chatting")
    assert reader.expect(is_msg("just chatting"))["json"]["for_you"] is False

    say(server, bob, "@alice please look")
    data = reader.expect(is_msg("@alice please look"))["json"]
    assert data["for_you"] is True and data["mentions"] == ["alice"]

    say(server, bob, "@all stand-up now")
    data = reader.expect(is_msg("@all stand-up now"))["json"]
    assert data["for_you"] is True and data["all"] is True

    say(server, bob, "@carol this one is for carol")  # public mention of someone else
    assert reader.expect(is_msg("@carol this one is for carol"))["json"]["for_you"] is False

    say(server, alice, "my own words")
    assert reader.expect(is_msg("my own words"))["json"]["for_you"] is False

    say(server, alice, "@all my own broadcast")  # @all never notifies the sender
    assert reader.expect(is_msg("@all my own broadcast"))["json"]["for_you"] is False


def test_for_you_on_membership_events_depends_on_who_caused_them(server, join, sse):
    alice, bob = cast(server, join, "build", "alice", "bob")
    reader = sse(server, alice.token)

    dave = join(server, "dave", "build")
    assert reader.expect(is_kind("join", "dave"))["json"]["for_you"] is True  # another user's join

    post(server, "/name", alice, name="alicia")
    assert reader.expect(is_kind("rename"))["json"]["for_you"] is False  # caused by me

    post(server, "/name", bob, name="bobby")
    assert reader.expect(is_kind("rename"))["json"]["for_you"] is True

    post(server, "/leave", Actor("dave", dave["token"], dave["user"]["id"]), channel="build")
    assert reader.expect(is_kind("leave", "dave"))["json"]["for_you"] is True


# --- resume ----------------------------------------------------------------------------------------


@pytest.mark.parametrize("how", ["last-event-id", "since"])
def test_resume_replays_visible_events_after_cursor_then_continues_live(server, join, sse, how):
    alice, bob, _carol = cast(server, join, "build", "alice", "bob", "carol")
    say(server, bob, "before cursor")
    cursor = head_seq(server, bob, "build")
    say(server, bob, "@alice m1")
    say(server, bob, "@carol hush", private=True)  # alice must never see this
    say(server, bob, "m2")

    kwargs = {"last_event_id": cursor} if how == "last-event-id" else {"since": cursor}
    reader = sse(server, alice.token, **kwargs)

    f1 = reader.expect(is_msg("@alice m1"))
    f2 = reader.expect(is_msg("m2"))
    assert f1["json"]["for_you"] is True  # for_you is computed for replayed events as well
    assert f2["json"]["for_you"] is False
    assert cursor < int(f1["id"]) < int(f2["id"])
    assert f1["raw"][:2] == [f"id: {f1['id']}", "event: msg"]

    say(server, bob, "live now")  # replay first, then live
    f3 = reader.expect(is_msg("live now"))
    assert int(f3["id"]) > int(f2["id"])

    assert msg_texts(reader) == ["@alice m1", "m2", "live now"]
    ids = [int(f["id"]) for f in reader.snapshot() if f["id"] is not None]
    assert ids == sorted(set(ids)), "event ids must be unique and ascending"
    assert min(ids) > cursor


@pytest.mark.parametrize("how", ["last-event-id", "since"])
def test_resume_from_head_replays_nothing(server, join, sse, how):
    alice, bob = cast(server, join, "build", "alice", "bob")
    say(server, bob, "old news")
    head = head_seq(server, bob, "build")
    kwargs = {"last_event_id": head} if how == "last-event-id" else {"since": head}
    reader = sse(server, alice.token, **kwargs)
    say(server, bob, "fresh")
    reader.expect(is_msg("fresh"))
    assert msg_texts(reader) == ["fresh"]


def test_without_resume_cursor_nothing_is_replayed(server, join, sse):
    alice, bob = cast(server, join, "build", "alice", "bob")
    say(server, bob, "history is not replayed")
    reader = sse(server, alice.token)
    say(server, bob, "fresh")
    reader.expect(is_msg("fresh"))
    assert msg_texts(reader) == ["fresh"]


# --- pings -----------------------------------------------------------------------------------------


def test_idle_stream_receives_ping_comments(make_server, join, sse):
    base = make_server(sse_ping_interval=0.2)
    (alice,) = cast(base, join, "build", "alice")
    reader = sse(base, alice.token)
    first = reader.expect(lambda f: f["comment"] == "ping", timeout=1.5)
    assert first["raw"] == [": ping"]
    assert first["id"] is None and first["event"] is None
    reader.expect(lambda f: f["comment"] == "ping", timeout=1.5)  # and keeps pinging


# --- presence --------------------------------------------------------------------------------------


def test_who_shows_user_online_while_stream_is_open_then_not(server, join, sse):
    alice, bob = cast(server, join, "build", "alice", "bob")
    assert status_of(server, bob, "build", "alice") == "active"

    reader = sse(server, alice.token)
    assert wait_until(lambda: status_of(server, bob, "build", "alice") == "online")

    reader.close()
    assert wait_until(lambda: status_of(server, bob, "build", "alice") != "online")
    assert status_of(server, bob, "build", "alice") == "active"


def test_user_stays_online_until_last_of_their_streams_closes(server, join, sse):
    alice, bob = cast(server, join, "build", "alice", "bob")
    first = sse(server, alice.token)
    second = sse(server, alice.token)
    assert wait_until(lambda: status_of(server, bob, "build", "alice") == "online")

    first.close()
    time.sleep(0.5)  # give the server time to notice the disconnect
    assert status_of(server, bob, "build", "alice") == "online"

    second.close()
    assert wait_until(lambda: status_of(server, bob, "build", "alice") == "active")


def test_presence_frames_on_open_and_close_have_exact_payload_and_no_id(server, join, sse):
    alice, bob = cast(server, join, "build", "alice", "bob")
    observer = sse(server, bob.token)
    subject = sse(server, alice.token)

    opened = observer.expect(is_presence("alice", "online"))
    assert opened["id"] is None
    assert opened["json"] == {"channel": "build", "user": alice.ref, "status": "online"}
    assert opened["raw"] == ["event: presence", f"data: {opened['data']}"]

    subject.close()
    closed = observer.expect(is_presence("alice", "active"))
    assert closed["id"] is None
    assert closed["json"] == {"channel": "build", "user": alice.ref, "status": "active"}


def test_presence_frames_follow_waiting_over_online_precedence(server, join, sse):
    alice, bob = cast(server, join, "build", "alice", "bob")
    get(server, "/read", alice)
    observer = sse(server, bob.token)
    sse(server, alice.token)
    observer.expect(is_presence("alice", "online"))

    result: dict = {}

    def long_poll() -> None:
        try:
            result["r"] = httpx.get(
                f"{server}/wait", params={"timeout": "6"}, headers=_bearer(alice.token), timeout=15
            )
        except Exception as exc:
            result["error"] = exc

    t = threading.Thread(target=long_poll, daemon=True)
    t.start()
    try:
        waiting = observer.expect(is_presence("alice", "waiting"))
        assert waiting["json"] == {"channel": "build", "user": alice.ref, "status": "waiting"}

        say(server, bob, "@alice wake up")
        observer.expect(is_presence("alice", "online"))  # back to online (SSE still open)
    finally:
        t.join(DEADLINE)
    assert not t.is_alive()
    assert result["r"].status_code == 200


def test_presence_frames_only_go_to_members_of_that_channel(server, join, sse):
    (alice,) = cast(server, join, "build", "alice")
    carol, dave = cast(server, join, "ops", "carol", "dave")
    outsider = sse(server, carol.token)
    sse(server, alice.token)  # alice comes online in #build
    say(server, dave, "marker-ops")
    outsider.expect(is_msg("marker-ops"))
    assert not [
        f for f in outsider.snapshot() if f["event"] == "presence" and f["json"]["user"]["name"] == "alice"
    ]


# --- cursors untouched -----------------------------------------------------------------------------


def test_streaming_does_not_move_read_or_notify_cursors(server, join, sse):
    alice, bob = cast(server, join, "build", "alice", "bob")
    get(server, "/read", alice)
    reader = sse(server, alice.token)
    say(server, bob, "one")
    say(server, bob, "@alice two")
    reader.expect(is_msg("one"))
    reader.expect(is_msg("@alice two"))

    inbox = get(server, "/inbox", alice)
    assert [n["text"] for n in inbox["notifications"]] == ["@alice two"]
    read = get(server, "/read", alice)
    assert [m["text"] for m in read["messages"] if m["kind"] == "msg"] == ["one", "@alice two"]


# --- shutdown --------------------------------------------------------------------------------------


def test_open_stream_ends_when_server_stops(make_config, join):
    # conftest's `make_server` fixture gives no handle to stop a server early, so this test builds one
    # from conftest's private `_LiveServer` (same startup/stop path as the fixture).
    try:
        from conftest import _LiveServer
    except ImportError:  # pragma: no cover
        pytest.skip("conftest._LiveServer not importable; cannot stop the server early")

    srv = _LiveServer(make_config(), None)
    srv.start()
    reader = None
    try:
        j = join(srv.base_url, "alice", "build")
        reader = SSEReader(f"{srv.base_url}/events", params={"token": j["token"]})
        assert reader.status == 200, f"GET /events -> {reader.status} {reader.body!r}"
        _wait_online(srv.base_url, j["token"])

        srv.stop()
        assert reader.ended.wait(DEADLINE), "SSE stream did not end after the server stopped"
        assert not srv.thread.is_alive(), "server thread still running after stop"
    finally:
        if reader is not None:
            reader.close()
        srv.stop()  # no-op if already stopped; force-exits otherwise


# --- render: SSE frames ----------------------------------------------------------------------------


def _event(**over) -> Event:
    base = {
        "seq": 5,
        "channel": "build",
        "ts": datetime(2026, 10, 11, 14, 5, 12, tzinfo=UTC),
        "kind": "msg",
        "user_id": 7,
        "user_name": "alice",
        "text": "@bob done",
        "targets": frozenset({8}),
        "mentions": ("bob",),
    }
    base.update(over)
    return Event(**base)


def test_sse_event_frame_exact_format():
    frame = sse_event_frame(_event())
    assert frame.endswith("\n\n") and not frame.endswith("\n\n\n")
    lines = frame[:-2].split("\n")
    assert len(lines) == 3
    assert lines[0] == "id: 5"
    assert lines[1] == "event: msg"
    assert lines[2].startswith("data: ")
    assert json.loads(lines[2][len("data: ") :]) == {
        "seq": 5,
        "msg_id": "m-000005",
        "channel": "build",
        "ts": "2026-10-11T14:05:12Z",
        "kind": "msg",
        "user": {"id": "u7", "name": "alice"},
        "text": "@bob done",
        "detail": None,
        "mentions": ["bob"],
        "all": False,
        "private": False,
        "for_you": False,
    }


def test_sse_event_frame_for_you_kind_and_whole_second_ts():
    ts = datetime(2026, 10, 11, 14, 5, 12, 250000, tzinfo=UTC)
    frame = sse_event_frame(_event(kind="rename", text=None, detail="old", for_you=True, ts=ts, mentions=()))
    lines = frame[:-2].split("\n")
    assert lines[:2] == ["id: 5", "event: rename"]
    data = json.loads(lines[2][len("data: ") :])
    assert data["ts"] == "2026-10-11T14:05:12Z"
    assert data["detail"] == "old" and data["text"] is None and data["for_you"] is True
    assert data["msg_id"] is None  # system events are not messages


def test_sse_event_frame_keeps_newlines_inside_one_data_line():
    frame = sse_event_frame(_event(text="a\nb\n\nc"))
    assert frame.count("\n\n") == 1 and frame.endswith("\n\n")
    data_lines = [ln for ln in frame.split("\n") if ln.startswith("data:")]
    assert len(data_lines) == 1
    assert json.loads(data_lines[0][len("data: ") :])["text"] == "a\nb\n\nc"


def test_sse_presence_frame_exact_format():
    frame = sse_presence_frame(PresenceChange("build", User(7, "alice"), "waiting"))
    assert frame.endswith("\n\n")
    lines = frame[:-2].split("\n")
    assert len(lines) == 2  # no id: line
    assert lines[0] == "event: presence"
    assert lines[1].startswith("data: ")
    assert json.loads(lines[1][len("data: ") :]) == {
        "channel": "build",
        "user": {"id": "u7", "name": "alice"},
        "status": "waiting",
    }


# --- service: view / events_since / presence_of ----------------------------------------------------


def _user(service, name, channel="build", **kw) -> User:
    return service.join(channel, name, **kw).user


def test_view_returns_none_for_non_members(service):
    alice = _user(service, "alice")
    carol = _user(service, "carol", "ops")  # a user, but not in #build
    ev = service.send(alice, "hello").event
    assert service.view(ev, carol.id) is None
    assert service.view(ev, 99999) is None  # unknown user id


def test_view_returns_none_after_user_left_the_channel(service):
    alice = _user(service, "alice")
    dave = _user(service, "dave")
    ev = service.send(alice, "hello").event
    assert service.view(ev, dave.id) is not None
    service.leave(dave, "build")
    assert service.view(ev, dave.id) is None


def test_view_hides_private_messages_from_users_not_addressed(service):
    alice, bob, carol = (_user(service, n) for n in ("alice", "bob", "carol"))
    ev = service.send(alice, "@bob secret", private=True).event
    assert service.view(ev, carol.id) is None
    to_bob = service.view(ev, bob.id)
    assert to_bob is not None and to_bob.for_you is True and to_bob.private is True
    to_sender = service.view(ev, alice.id)
    assert to_sender is not None and to_sender.for_you is False


def test_view_sets_for_you_per_viewer_and_keeps_event_fields(service):
    alice, bob, carol = (_user(service, n) for n in ("alice", "bob", "carol"))

    plain = service.send(alice, "just chatting").event
    v = service.view(plain, bob.id)
    assert v is not None and v.for_you is False
    assert (v.seq, v.channel, v.kind, v.text, v.user_id, v.user_name) == (
        plain.seq,
        "build",
        "msg",
        "just chatting",
        alice.id,
        "alice",
    )

    mention = service.send(alice, "@bob look").event
    assert service.view(mention, bob.id).for_you is True
    assert service.view(mention, carol.id).for_you is False
    assert service.view(mention, alice.id).for_you is False

    everyone = service.send(alice, "@all hi").event
    assert service.view(everyone, bob.id).for_you is True
    assert service.view(everyone, alice.id).for_you is False


def test_view_for_you_on_membership_events(service):
    alice = _user(service, "alice")
    bob_join = service.join("build", "bob")
    join_ev = bob_join.emitted[0]
    assert join_ev.kind == "join"
    assert service.view(join_ev, alice.id).for_you is True
    assert service.view(join_ev, bob_join.user.id).for_you is False  # own join


def test_view_public_history_from_before_joining_is_visible_private_is_not(service):
    alice, bob = _user(service, "alice"), _user(service, "bob")
    early = service.send(alice, "early public").event
    early_private = service.send(alice, "@bob early private", private=True).event
    carol = _user(service, "carol")
    assert service.view(early, carol.id) is not None  # §4.5: public history before joining is visible
    assert service.view(early_private, carol.id) is None
    assert service.view(early_private, bob.id) is not None


def _world(service):
    """alice, bob, carol in #build; bob and dave in #ops. Returns users and the events by label."""
    alice, bob, carol = (_user(service, n) for n in ("alice", "bob", "carol"))
    dave = _user(service, "dave", "ops")
    service.join("ops", user=bob)
    events = {
        "pub": service.send(bob, "pub-1", channel="build").event,
        "hush": service.send(bob, "@carol hush", channel="build", private=True).event,
        "ops": service.send(dave, "ops-1", channel="ops").event,
        "mention": service.send(bob, "@alice for you", channel="build").event,
        "mine": service.send(alice, "mine", channel="build").event,
    }
    return alice, bob, carol, dave, events


def test_events_since_respects_visibility_and_channels(service):
    alice, bob, carol, dave, _ = _world(service)

    got = service.events_since(alice, 0)
    assert [e.text for e in got if e.kind == "msg"] == ["pub-1", "@alice for you", "mine"]
    assert all(e.channel == "build" for e in got)

    got = service.events_since(carol, 0)
    assert [e.text for e in got if e.kind == "msg"] == ["pub-1", "@carol hush", "@alice for you", "mine"]

    got = service.events_since(bob, 0)  # bob is in both channels: sees both, interleaved by seq
    assert [e.text for e in got if e.kind == "msg"] == [
        "pub-1",
        "@carol hush",
        "ops-1",
        "@alice for you",
        "mine",
    ]
    assert {e.channel for e in got} == {"build", "ops"}

    got = service.events_since(dave, 0)
    assert {e.channel for e in got} == {"ops"}
    assert [e.text for e in got if e.kind == "msg"] == ["ops-1"]


def test_events_since_is_ordered_unique_and_sets_for_you(service):
    alice, _bob, carol, _dave, _ = _world(service)
    got = service.events_since(alice, 0)
    seqs = [e.seq for e in got]
    assert seqs == sorted(set(seqs))
    by_text = {e.text: e for e in got if e.kind == "msg"}
    assert by_text["pub-1"].for_you is False
    assert by_text["@alice for you"].for_you is True
    assert by_text["mine"].for_you is False
    assert any(e.kind == "join" and e.for_you for e in got)  # others' joins are notifications

    hush = {e.text: e for e in service.events_since(carol, 0)}["@carol hush"]
    assert hush.for_you is True and hush.private is True


def test_events_since_filters_by_seq_and_honours_limit(service):
    alice, *_ = _world(service)
    everything = service.events_since(alice, 0)
    assert len(everything) > 3

    mid = everything[1].seq
    assert service.events_since(alice, mid) == [e for e in everything if e.seq > mid]
    assert service.events_since(alice, everything[-1].seq) == []
    assert service.events_since(alice, 10**9) == []

    # ASSUMPTION: when truncated by `limit`, the OLDEST events after `since` are kept (so a client can
    # continue from the last id it received).
    assert service.events_since(alice, 0, limit=2) == everything[:2]
    assert service.events_since(alice, 0, limit=1) == everything[:1]


def test_events_since_paging_with_limit_reaches_every_event_once(service):
    alice, *_ = _world(service)
    everything = service.events_since(alice, 0)
    seen: list[Event] = []
    cursor = 0
    for _ in range(len(everything) + 2):
        page = service.events_since(alice, cursor, limit=2)
        if not page:
            break
        seen.extend(page)
        cursor = page[-1].seq
    assert seen == everything


def test_events_since_excludes_channels_the_user_left(service):
    _alice, bob, *_ = _world(service)
    assert "ops" in {e.channel for e in service.events_since(bob, 0)}
    service.leave(bob, "ops")
    assert {e.channel for e in service.events_since(bob, 0)} == {"build"}


def test_events_since_does_not_move_cursors(service):
    _alice, _bob, carol, *_ = _world(service)
    service.events_since(carol, 0)
    unread = service.read(carol)
    assert [e.text for e in unread.events if e.kind == "msg"] == [
        "pub-1",
        "@carol hush",
        "@alice for you",
        "mine",
    ]


def test_presence_of_reports_status_per_active_channel(service):
    alice = _user(service, "alice")
    service.join("ops", user=alice)
    bob = _user(service, "bob")  # only in #build

    def statuses(user):
        return {c.channel: c.status for c in service.presence_of(user.id)}

    assert statuses(alice) == {"build": "active", "ops": "active"}
    assert all(c.user == alice for c in service.presence_of(alice.id))
    assert statuses(bob) == {"build": "active"}

    service.presence.sse[alice.id] += 1
    assert statuses(alice) == {"build": "online", "ops": "online"}
    service.presence.waiting[alice.id] += 1
    assert statuses(alice) == {"build": "waiting", "ops": "waiting"}  # waiting beats online

    service.leave(alice, "ops")
    assert statuses(alice) == {"build": "waiting"}


# --- hub: subscribe / unsubscribe / publish / presence broadcast ------------------------------------


def _drain(queue: asyncio.Queue) -> list:
    items = []
    while True:
        try:
            items.append(queue.get_nowait())
        except asyncio.QueueEmpty:
            return items


async def test_hub_subscribe_and_unsubscribe_track_the_sse_counter(service):
    hub = Hub(service, service.config)
    alice = _user(service, "alice")
    q1, q2 = hub.subscribe(alice), hub.subscribe(alice)
    assert q1 is not q2
    assert service.presence.sse[alice.id] == 2 and service.presence.is_online(alice.id)

    hub.unsubscribe(alice, q1)
    assert service.presence.sse[alice.id] == 1 and service.presence.is_online(alice.id)
    hub.unsubscribe(alice, q2)
    assert alice.id not in service.presence.sse  # zero entries are deleted
    assert not service.presence.is_online(alice.id)


async def test_hub_broadcasts_presence_only_on_zero_one_transitions(service):
    hub = Hub(service, service.config)
    alice, bob = _user(service, "alice"), _user(service, "bob")
    watcher = hub.subscribe(alice)
    _drain(watcher)

    first = hub.subscribe(bob)
    assert PresenceChange("build", bob, "online") in _drain(watcher)

    second = hub.subscribe(bob)  # 1 -> 2: no status change
    assert [i for i in _drain(watcher) if isinstance(i, PresenceChange) and i.user == bob] == []
    hub.unsubscribe(bob, second)  # 2 -> 1: still online
    assert [i for i in _drain(watcher) if isinstance(i, PresenceChange) and i.user == bob] == []

    hub.unsubscribe(bob, first)  # 1 -> 0
    assert PresenceChange("build", bob, "active") in _drain(watcher)


async def test_hub_publish_reaches_active_members_of_the_channel_only(service):
    hub = Hub(service, service.config)
    alice, bob = _user(service, "alice"), _user(service, "bob")
    carol = _user(service, "carol", "ops")
    qa, qb, qc = hub.subscribe(alice), hub.subscribe(bob), hub.subscribe(carol)
    for q in (qa, qb, qc):
        _drain(q)

    ev = service.send(alice, "hi").event
    await hub.publish([ev])
    assert ev in _drain(qa) and ev in _drain(qb)
    assert _drain(qc) == []

    await hub.publish([])  # no-op
    assert _drain(qa) == _drain(qb) == []


# --- hub: bounded SSE queues (hardening) -------------------------------------------------------------
# Config.sse_queue_max (constructor-only knob, default 1000). A subscriber whose queue is full when the
# hub publishes (or broadcasts presence) is dropped: queue removed from hub.subscribers, sse counter
# decremented (presence broadcast on 1 -> 0) and a None sentinel delivered so its stream ends; the
# browser then reconnects with Last-Event-ID.


def test_config_sse_queue_max_defaults_to_1000(make_config):
    assert make_config().sse_queue_max == 1000
    assert make_config(sse_queue_max=5).sse_queue_max == 5
    assert Config.from_env({"CHAT_SSE_QUEUE_MAX": "5"}).sse_queue_max == 1000  # constructor-only


async def test_hub_drops_a_subscriber_whose_queue_is_full(make_service):
    service = make_service(sse_queue_max=5)
    hub = Hub(service, service.config)
    alice, bob = _user(service, "alice"), _user(service, "bob")
    slow = hub.subscribe(bob)  # never consumed
    watcher = hub.subscribe(alice)  # consumed after every publish
    _drain(watcher)

    seen = []  # everything the healthy watcher received
    for i in range(service.config.sse_queue_max + 3):
        await hub.publish([service.send(alice, f"flood {i}").event])
        if i < service.config.sse_queue_max - 2:
            assert slow in hub.subscribers.get(bob.id, set()), f"dropped too early, after {i + 1} events"
        seen += _drain(watcher)

    # the slow subscriber is gone and no longer counts as SSE-connected
    assert slow not in hub.subscribers.get(bob.id, set())
    assert bob.id not in hub.subscribers
    assert bob.id not in hub.sse
    assert not service.presence.is_online(bob.id)

    # its queue never grew past the bound and ends with the sentinel, so the stream closes
    items = _drain(slow)
    assert 0 < len(items) <= service.config.sse_queue_max
    assert items[-1] is None
    assert None not in items[:-1]

    # the other members saw bob's presence drop (1 -> 0 broadcast); the healthy subscriber stays
    assert watcher in hub.subscribers[alice.id]
    assert PresenceChange("build", bob, "active") in seen
    assert [e.text for e in seen if isinstance(e, Event)] == [
        f"flood {i}" for i in range(service.config.sse_queue_max + 3)
    ]

    # the stream's own `finally: unsubscribe` afterwards is a harmless no-op (no double decrement)
    hub.unsubscribe(bob, slow)
    assert bob.id not in hub.sse

    # later publishes no longer reach the dropped queue
    await hub.publish([service.send(alice, "after the drop").event])
    assert _drain(slow) == []


async def test_hub_drop_keeps_the_users_other_connections(make_service):
    service = make_service(sse_queue_max=3)
    hub = Hub(service, service.config)
    alice, bob = _user(service, "alice"), _user(service, "bob")
    slow, fast = hub.subscribe(bob), hub.subscribe(bob)  # two browser tabs, one stalled

    for i in range(service.config.sse_queue_max + 2):
        await hub.publish([service.send(alice, f"flood {i}").event])
        _drain(fast)

    assert hub.subscribers[bob.id] == {fast}
    assert hub.sse[bob.id] == 1  # still online through the other tab
    assert service.presence.is_online(bob.id)
    assert _drain(slow)[-1] is None


async def test_hub_presence_broadcast_also_drops_a_full_subscriber(make_service):
    service = make_service(sse_queue_max=3)
    hub = Hub(service, service.config)
    bob, carol = _user(service, "bob"), _user(service, "carol")
    slow = hub.subscribe(bob)  # never consumed

    for _ in range(service.config.sse_queue_max + 1):  # each round puts two presence frames in bob's queue
        q = hub.subscribe(carol)
        hub.unsubscribe(carol, q)

    assert bob.id not in hub.subscribers
    assert bob.id not in hub.sse
    items = _drain(slow)
    assert len(items) <= service.config.sse_queue_max
    assert items[-1] is None


async def test_hub_routes_delivery_through_the_public_is_active(service, monkeypatch):
    # the Hub asks Service.is_active (public API) whether a subscriber is an active member
    hub = Hub(service, service.config)
    alice, bob = _user(service, "alice"), _user(service, "bob")
    q = hub.subscribe(bob)
    _drain(q)
    calls = []
    real = service.is_active

    def spy(channel, user_id):
        calls.append((channel, user_id))
        return real(channel, user_id)

    monkeypatch.setattr(service, "is_active", spy)
    ev = service.send(alice, "hi").event
    await hub.publish([ev])
    assert ("build", bob.id) in calls
    assert ev in _drain(q)
