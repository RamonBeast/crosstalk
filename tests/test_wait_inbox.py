"""Notification pending-check, /inbox and /wait (PLAN.md §4.3, §4.6, §6.3, §7; docs/DECISIONS.md).

Part 1 drives ``Service.pending`` / ``Service.inbox`` directly (fake clock, temp DB).
Part 2 drives the live server over HTTP: ``/wait`` (long-poll) and ``/inbox``.

Conventions used below:
- "drain" = call read for every user so that earlier join events do not count as pending. A fresh
  join emits a ``join`` notification for every other member, which is the very thing under test elsewhere.
- Every HTTP call has an explicit client timeout and every background result is awaited with a timeout,
  so a broken implementation fails fast instead of hanging.
"""

from __future__ import annotations

import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

import httpx
import pytest

from agent_chat.service import INBOX_LIMIT

# =====================================================================================================
# Part 1: service level
# =====================================================================================================


def _team(service, names, channel="build"):
    """Join ``names`` in order to ``channel``, then drain everyone. Returns the User objects in order."""
    users = [service.join(channel, n).user for n in names]
    for u in users:
        service.read(u)
    return users


def _texts(events):
    return [e.text for e in events]


# --- pending -------------------------------------------------------------------------------------


def test_pending_false_with_nothing_new(service):
    alice, _bob = _team(service, ["alice", "bob"])
    assert service.pending(alice) is False
    assert service.pending(alice, all=True) is False


def test_pending_false_for_a_lone_user_after_own_join(service):
    alice = service.join("build", "alice").user
    assert service.pending(alice) is False
    assert service.pending(alice, all=True) is False


def test_pending_true_after_mention(service):
    alice, bob = _team(service, ["alice", "bob"])
    service.send(bob, "@alice can you look at this?")
    assert service.pending(alice) is True


def test_pending_true_for_mention_is_case_insensitive(service):
    alice, bob = _team(service, ["alice", "bob"])
    service.send(bob, "@ALICE ping")
    assert service.pending(alice) is True


def test_pending_true_after_private_message(service):
    alice, bob = _team(service, ["alice", "bob"])
    service.send(bob, "@alice the token is in the vault", private=True)
    assert service.pending(alice) is True


def test_pending_true_after_at_all_for_everyone_but_sender(service):
    alice, bob, carol = _team(service, ["alice", "bob", "carol"])
    service.send(carol, "@all standup in five")
    assert service.pending(alice) is True
    assert service.pending(bob) is True
    assert service.pending(carol) is False
    assert service.pending(carol, all=True) is False


# Owner decision "notify, don't wake": join/leave/rename events stay notifications (for_you, /inbox,
# catch-up, /read, SSE) but only wake a wait that opts in with events=True.


def test_pending_false_after_someone_joins_but_true_with_events(service):
    alice, _bob = _team(service, ["alice", "bob"])
    service.join("build", "carol")
    assert service.pending(alice) is False
    assert service.pending(alice, events=True) is True


def test_pending_false_after_someone_leaves_but_true_with_events(service):
    alice, bob = _team(service, ["alice", "bob"])
    service.leave(bob, "build")
    assert service.pending(alice) is False
    assert service.pending(alice, events=True) is True


def test_pending_false_after_someone_renames_but_true_with_events(service):
    alice, bob = _team(service, ["alice", "bob"])
    service.rename(bob, "bobby")
    assert service.pending(alice) is False
    assert service.pending(alice, events=True) is True


def test_pending_all_ignores_system_events(service):
    # all=True wakes on any unread *message*; join/leave/rename only count with events=True
    alice, bob = _team(service, ["alice", "bob"])
    service.join("build", "carol")
    service.rename(bob, "bobby")
    service.leave(bob, "build")
    assert service.pending(alice, all=True) is False
    assert service.pending(alice, all=True, events=True) is True


def test_pending_all_wakes_on_plain_message_after_a_join(service):
    alice, bob = _team(service, ["alice", "bob"])
    service.join("build", "carol")
    service.send(bob, "just chatting")
    assert service.pending(alice) is False
    assert service.pending(alice, all=True) is True


def test_pending_events_still_wakes_on_mentions_but_not_plain_messages(service):
    # events=True adds system events to the default rule; it does not imply all=True
    alice, bob = _team(service, ["alice", "bob"])
    service.send(bob, "just chatting")
    assert service.pending(alice, events=True) is False
    service.send(bob, "@alice ping")
    assert service.pending(alice, events=True) is True


def test_pending_events_counts_only_after_notify_seq(service):
    # /inbox delivered the join (notify_seq advanced): it no longer wakes even with events=True,
    # and all=True never counted it in the first place
    alice, _bob = _team(service, ["alice", "bob"])
    service.join("build", "carol")
    assert [e.kind for e in service.inbox(alice).notifications] == ["join"]
    assert service.pending(alice, events=True) is False
    assert service.pending(alice, all=True) is False
    assert service.pending(alice, all=True, events=True) is False


def test_pending_events_respects_channel_filter(service):
    alice, bob = _team(service, ["alice", "bob"], "build")
    service.join("ops", user=alice)
    service.read(alice)
    service.join("ops", user=bob)  # a join notification for alice, in #ops only
    assert service.pending(alice, channel="ops", events=True) is True
    assert service.pending(alice, channel="build", events=True) is False
    assert service.pending(alice, channel="ops") is False


def test_pending_false_for_plain_message_but_true_with_all(service):
    alice, bob = _team(service, ["alice", "bob"])
    service.send(bob, "just thinking out loud")
    assert service.pending(alice) is False
    assert service.pending(alice, all=True) is True


def test_pending_false_for_mention_of_someone_else(service):
    alice, bob, carol = _team(service, ["alice", "bob", "carol"])
    service.send(bob, "@carol can you review?")
    assert service.pending(alice) is False
    assert service.pending(carol) is True


def test_pending_false_for_own_messages(service):
    alice, _bob = _team(service, ["alice", "bob"])
    service.send(alice, "@bob I am done")
    service.send(alice, "@all and also this")
    service.send(alice, "plain note")
    assert service.pending(alice) is False
    assert service.pending(alice, all=True) is False


def test_pending_false_for_own_join_leave_and_rename(service):
    alice, bob = _team(service, ["alice", "bob"])
    service.rename(alice, "alicia")
    service.leave(alice, "build")
    service.join("build", user=alice)  # explicit rejoin after leave
    service.read(bob)
    # everything above was caused by alice herself; none of it is a notification for her
    assert service.pending(alice) is False
    assert service.pending(alice, all=True) is False
    assert service.pending(alice, events=True) is False
    assert service.pending(alice, all=True, events=True) is False


def test_pending_false_for_private_message_between_others(service):
    alice, bob, carol = _team(service, ["alice", "bob", "carol"])
    service.send(bob, "@carol the password is hunter2", private=True)
    assert service.pending(alice) is False
    assert service.pending(alice, all=True) is False  # not visible, so not even "any unread"
    assert service.pending(carol) is True


def test_pending_respects_channel_filter(service):
    alice, bob = _team(service, ["alice", "bob"], "build")
    service.join("ops", user=alice)
    service.join("ops", user=bob)
    service.read(alice)
    service.read(bob)
    service.send(bob, "@alice disk is full", channel="ops")
    assert service.pending(alice, channel="ops") is True
    assert service.pending(alice, channel="build") is False
    assert service.pending(alice) is True  # no filter: all active channels


def test_pending_channel_filter_with_all(service):
    alice, bob = _team(service, ["alice", "bob"], "build")
    service.join("ops", user=alice)
    service.join("ops", user=bob)
    service.read(alice)
    service.read(bob)
    service.send(bob, "chatter", channel="ops")
    assert service.pending(alice, channel="ops", all=True) is True
    assert service.pending(alice, channel="build", all=True) is False
    assert service.pending(alice, channel="ops") is False


def test_pending_is_read_only(service):
    alice, bob = _team(service, ["alice", "bob"])
    service.send(bob, "@alice ping")
    for _ in range(3):
        assert service.pending(alice) is True
        assert service.pending(alice, all=True) is True
    # no cursor moved: the inbox still has the notification and read still has the message
    assert _texts(service.inbox(alice).notifications) == ["@alice ping"]
    assert _texts(service.read(alice).events) == ["@alice ping"]


def test_pending_false_after_read(service):
    alice, bob = _team(service, ["alice", "bob"])
    service.send(bob, "@alice ping")
    service.read(alice)  # read raises notify_seq as well (§4.3)
    assert service.pending(alice) is False
    assert service.pending(alice, all=True) is False


def test_pending_after_inbox_is_false_but_all_still_true(service):
    # inbox moves notify_seq only; read_seq stays, so an `all` wait still sees the unread message
    alice, bob = _team(service, ["alice", "bob"])
    service.send(bob, "@alice ping")
    service.inbox(alice)
    assert service.pending(alice) is False
    assert service.pending(alice, all=True) is True


# --- inbox ---------------------------------------------------------------------------------------


def test_inbox_empty_for_fresh_member(service):
    alice = service.join("build", "alice").user
    result = service.inbox(alice)
    assert result.notifications == []
    assert result.unread == {}


def test_inbox_returns_only_notifications(service):
    alice, bob, carol = _team(service, ["alice", "bob", "carol"])
    service.send(bob, "hello everyone")
    service.send(bob, "@alice ping")
    service.send(carol, "just chatting")
    result = service.inbox(alice)
    assert _texts(result.notifications) == ["@alice ping"]
    assert all(e.for_you for e in result.notifications)


def test_inbox_includes_join_leave_rename_events(service):
    alice, bob = _team(service, ["alice", "bob"])
    carol = service.join("build", "carol").user
    service.rename(bob, "bobby")
    service.leave(carol, "build")
    notifications = service.inbox(alice).notifications
    assert [e.kind for e in notifications] == ["join", "rename", "leave"]
    assert all(e.for_you for e in notifications)  # still notifications, they just don't wake a wait


def test_system_events_are_notifications_that_do_not_wake(service):
    # "notify, don't wake": no default wake, yet counted in for_you and returned by /inbox and /read
    alice, bob = _team(service, ["alice", "bob"])
    service.join("build", "carol")
    service.leave(bob, "build")
    assert service.pending(alice) is False
    assert [(c.channel, c.unread, c.for_you) for c in service.unread_counts(alice)] == [("build", 2, 2)]
    notes = service.inbox(alice).notifications
    assert [(e.kind, e.for_you) for e in notes] == [("join", True), ("leave", True)]
    assert [(e.kind, e.for_you) for e in service.read(alice).events] == [("join", True), ("leave", True)]


def test_inbox_includes_at_all_and_private(service):
    alice, bob, carol = _team(service, ["alice", "bob", "carol"])
    service.send(bob, "@all heads up")
    service.send(carol, "@alice psst", private=True)
    assert _texts(service.inbox(alice).notifications) == ["@all heads up", "@alice psst"]


def test_inbox_delivers_each_notification_exactly_once(service):
    alice, bob = _team(service, ["alice", "bob"])
    service.send(bob, "@alice one")
    assert _texts(service.inbox(alice).notifications) == ["@alice one"]
    assert service.inbox(alice).notifications == []
    service.send(bob, "@alice two")
    assert _texts(service.inbox(alice).notifications) == ["@alice two"]
    assert service.inbox(alice).notifications == []


def test_inbox_does_not_advance_read_seq(service):
    alice, bob, carol = _team(service, ["alice", "bob", "carol"])
    service.send(bob, "hello everyone")
    service.send(bob, "@alice ping")
    service.send(carol, "just chatting")
    assert _texts(service.inbox(alice).notifications) == ["@alice ping"]
    # read still returns the notification plus the non-notification messages, in order
    assert _texts(service.read(alice).events) == ["hello everyone", "@alice ping", "just chatting"]


def test_inbox_delivered_join_event_is_still_in_a_later_read(service):
    alice, _bob = _team(service, ["alice", "bob"])
    service.join("build", "carol")
    assert [e.kind for e in service.inbox(alice).notifications] == ["join"]
    assert [e.kind for e in service.read(alice).events] == ["join"]


def test_inbox_unread_counts_non_notification_events_and_omits_zero_channels(service):
    alice, bob = _team(service, ["alice", "bob"], "build")
    service.join("ops", user=alice)
    service.join("ops", user=bob)
    service.read(alice)
    service.read(bob)
    service.send(bob, "chatter one", channel="build")
    service.send(bob, "@alice ping", channel="build")
    service.send(bob, "chatter two", channel="build")
    result = service.inbox(alice)
    assert _texts(result.notifications) == ["@alice ping"]
    assert result.unread == {"build": 2}  # #ops has nothing unread, so it is omitted
    assert "ops" not in result.unread


def test_inbox_unread_counts_per_channel(service):
    alice, bob = _team(service, ["alice", "bob"], "build")
    service.join("ops", user=alice)
    service.join("ops", user=bob)
    service.read(alice)
    service.read(bob)
    service.send(bob, "one", channel="build")
    service.send(bob, "two", channel="ops")
    service.send(bob, "three", channel="ops")
    result = service.inbox(alice)
    assert result.notifications == []
    assert result.unread == {"build": 1, "ops": 2}


def test_inbox_unread_ignores_own_messages(service):
    alice, _bob = _team(service, ["alice", "bob"])
    service.send(alice, "my own words")
    result = service.inbox(alice)
    assert result.notifications == []
    assert result.unread == {}


def test_inbox_never_shows_private_messages_to_a_third_party(service):
    alice, bob, carol = _team(service, ["alice", "bob", "carol"])
    service.send(bob, "@carol keep this between us", private=True)
    result = service.inbox(alice)
    assert result.notifications == []
    assert result.unread == {}
    assert service.read(alice).events == []
    assert _texts(service.inbox(carol).notifications) == ["@carol keep this between us"]


def test_inbox_is_empty_after_read(service):
    alice, bob = _team(service, ["alice", "bob"])
    service.send(bob, "@alice ping")
    service.send(bob, "@all everyone")
    service.read(alice)  # raises notify_seq to read_seq
    result = service.inbox(alice)
    assert result.notifications == []
    assert result.unread == {}


def test_inbox_service_channel_filter(service):
    alice, bob = _team(service, ["alice", "bob"], "build")
    service.join("ops", user=alice)
    service.join("ops", user=bob)
    service.read(alice)
    service.read(bob)
    service.send(bob, "@alice in build", channel="build")
    service.send(bob, "@alice in ops", channel="ops")
    assert _texts(service.inbox(alice, channel="ops").notifications) == ["@alice in ops"]
    # the other channel's notification is untouched by the filtered call
    assert _texts(service.inbox(alice).notifications) == ["@alice in build"]


def test_inbox_returns_at_most_inbox_limit_and_the_rest_next_time(service):
    alice, bob = _team(service, ["alice", "bob"])
    total = INBOX_LIMIT + 5
    for i in range(total):
        service.send(bob, f"@alice n{i}")
    first = service.inbox(alice).notifications
    second = service.inbox(alice).notifications
    assert len(first) == INBOX_LIMIT
    assert len(second) == 5
    # oldest-first, no gaps, no duplicates
    assert _texts(first + second) == [f"@alice n{i}" for i in range(total)]
    assert service.inbox(alice).notifications == []


# =====================================================================================================
# Part 2: HTTP (live server)
# =====================================================================================================

HTTP_TIMEOUT = 5.0  # client-side cap for ordinary calls
FAST = 1.0  # a "returns immediately" call must finish well under this many seconds
WAKE_LATENCY = 1.0  # PLAN §14 phase 4: wakes "within under 1 s"


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _get(base, token, path, **params):
    return httpx.get(f"{base}{path}", headers=_bearer(token), params=params, timeout=HTTP_TIMEOUT)


def _post(base, token, path, **data):
    return httpx.post(f"{base}{path}", headers=_bearer(token), data=data, timeout=HTTP_TIMEOUT)


def _send(base, token, text, **params):
    r = httpx.post(
        f"{base}/send", headers=_bearer(token), params=params, data={"text": text}, timeout=HTTP_TIMEOUT
    )
    assert r.status_code == 200, f"send failed: {r.status_code} {r.text}"
    return r


def _team_http(base, join, names, channel="build", *, drain=True):
    """Join ``names`` in order; optionally drain everyone via /read. Returns {name: token}."""
    tokens = {n: join(base, n, channel)["token"] for n in names}
    if drain:
        for tok in tokens.values():
            r = _get(base, tok, "/read")
            assert r.status_code == 200, f"drain failed: {r.status_code} {r.text}"
    return tokens


def _member_status(base, token, channel, name):
    """Presence status of ``name`` as seen in /who by ``token`` (None when not listed)."""
    r = _get(base, token, "/who", format="json", channel=channel)
    assert r.status_code == 200, r.text
    for m in r.json()["members"][channel]:
        if m["name"] == name:
            return m["status"]
    return None


@dataclass
class Waited:
    response: httpx.Response
    started: float
    finished: float

    @property
    def elapsed(self) -> float:
        return self.finished - self.started


@pytest.fixture
def bg():
    """``bg(base, token, path="/wait", **params) -> Future[Waited]``: run a GET in a worker thread."""
    pool = ThreadPoolExecutor(max_workers=8)

    def submit(base, token, path="/wait", *, client_timeout=8.0, **params):
        def run():
            t0 = time.monotonic()
            r = httpx.get(f"{base}{path}", headers=_bearer(token), params=params, timeout=client_timeout)
            return Waited(r, t0, time.monotonic())

        return pool.submit(run)

    yield submit
    pool.shutdown(wait=False, cancel_futures=True)


def _result(fut, within=6.0) -> Waited:
    return fut.result(timeout=within)  # raises concurrent.futures.TimeoutError -> test fails, no hang


NOTHING_1S = "(nothing for you in 1s)"


# --- /wait: immediate return ---------------------------------------------------------------------


def test_wait_returns_immediately_when_notification_pending(server, join, bg):
    alice = join(server, "alice", "build")["token"]
    bob = join(server, "bob", "build")["token"]  # alice now has an unread "bob joined" notification
    _send(server, bob, "FYI plain message")
    _send(server, bob, "@alice hello")

    t0 = time.monotonic()
    r = _get(server, alice, "/wait", timeout=30)
    assert time.monotonic() - t0 < FAST
    assert r.status_code == 200
    # behaves exactly like /read: *all* unread events, oldest first (not just the notification)
    text = r.text
    assert "bob joined" in text
    assert "bob: FYI plain message" in text
    assert "bob: @alice hello" in text
    assert text.index("bob joined") < text.index("FYI plain message") < text.index("@alice hello")
    assert "nothing for you" not in text


def test_wait_return_advances_cursors(server, join):
    alice = join(server, "alice", "build")["token"]
    bob = join(server, "bob", "build")["token"]
    _send(server, bob, "@alice hello")
    assert "@alice hello" in _get(server, alice, "/wait", timeout=30).text
    assert _get(server, alice, "/read").text.strip() == "(no new messages)"
    inbox = _get(server, alice, "/inbox")
    assert inbox.status_code == 200
    assert inbox.content == b""


def test_wait_json_shape_on_wake(server, join):
    alice = join(server, "alice", "build")["token"]
    bob = join(server, "bob", "build")["token"]
    _send(server, bob, "@alice hello")
    r = _get(server, alice, "/wait", timeout=30, format="json")
    assert r.status_code == 200
    data = r.json()
    assert data["timeout"] is False
    assert data["more"] == 0
    assert "@alice hello" in [m["text"] for m in data["messages"]]


def test_wait_all_returns_immediately_when_any_unread(server, join):
    toks = _team_http(server, join, ["alice", "bob"])
    _send(server, toks["bob"], "plain, no mention")
    t0 = time.monotonic()
    r = _get(server, toks["alice"], "/wait", timeout=30, all=1)
    assert time.monotonic() - t0 < FAST
    assert "bob: plain, no mention" in r.text


# --- /wait: blocking and waking ------------------------------------------------------------------


def test_wait_blocks_then_wakes_on_mention(server, join, bg):
    toks = _team_http(server, join, ["alice", "bob"])
    fut = bg(server, toks["alice"], timeout=10)
    time.sleep(0.3)
    assert not fut.done(), "wait returned although nothing was pending"
    t_send = time.monotonic()
    _send(server, toks["bob"], "@alice build is green")
    w = _result(fut)
    assert w.finished - t_send < WAKE_LATENCY
    assert w.elapsed >= 0.25  # it really did block until the mention
    assert w.response.status_code == 200
    assert "bob: @alice build is green" in w.response.text


def test_wait_wakes_on_private_message(server, join, bg):
    toks = _team_http(server, join, ["alice", "bob"])
    fut = bg(server, toks["alice"], timeout=10)
    time.sleep(0.3)
    t_send = time.monotonic()
    _send(server, toks["bob"], "@alice the token is in the vault", private="1")
    w = _result(fut)
    assert w.finished - t_send < WAKE_LATENCY
    assert "bob (private): @alice the token is in the vault" in w.response.text


def test_wait_does_not_wake_on_plain_message_and_times_out(server, join, bg):
    toks = _team_http(server, join, ["alice", "bob"])
    fut = bg(server, toks["alice"], timeout=1)
    time.sleep(0.3)
    _send(server, toks["bob"], "just chatting")
    w = _result(fut)
    assert 0.9 <= w.elapsed < 3.0, f"should time out after ~1s, took {w.elapsed:.2f}s"
    assert w.response.status_code == 200
    lines = w.response.text.strip().splitlines()
    assert lines[0] == NOTHING_1S
    # ASSUMPTION: the status line goes on its own line after the timeout line; exact wording of the
    # status line is §6.1 ("(N unread in #chan, ... — GET /read)"), so only its essentials are asserted.
    assert len(lines) == 2
    assert "1 unread in #build" in lines[1]
    assert "GET /read" in lines[1]
    # the timed-out wait did not consume the unread message
    assert "bob: just chatting" in _get(server, toks["alice"], "/read").text


def test_wait_all_wakes_on_plain_message(server, join, bg):
    toks = _team_http(server, join, ["alice", "bob"])
    fut = bg(server, toks["alice"], timeout=10, all=1)
    time.sleep(0.3)
    assert not fut.done()
    t_send = time.monotonic()
    _send(server, toks["bob"], "no mention here")
    w = _result(fut)
    assert w.finished - t_send < WAKE_LATENCY
    assert "bob: no mention here" in w.response.text


def test_wait_all_accepts_true_as_boolean(server, join, bg):
    toks = _team_http(server, join, ["alice", "bob"])
    fut = bg(server, toks["alice"], timeout=10, all="true")
    time.sleep(0.3)
    t_send = time.monotonic()
    _send(server, toks["bob"], "no mention here")
    w = _result(fut)
    assert w.finished - t_send < WAKE_LATENCY


# --- /wait: system events notify but don't wake (owner decision), unless events=1 -------------------


def _assert_timed_out_with_unread(w: Waited, unread: int, for_you: int) -> None:
    """A 1 s wait that ran out: timeout header, timeout line, and a status line with the counts."""
    assert w.elapsed >= 0.9, f"returned after {w.elapsed:.2f}s instead of timing out"
    assert w.response.status_code == 200
    assert w.response.headers.get("X-Chat-Timeout") == "1"
    lines = w.response.text.strip().splitlines()
    assert lines[0] == NOTHING_1S
    assert len(lines) == 2, w.response.text
    assert f"{unread} unread in #build" in lines[1]
    if for_you:
        assert f"{for_you} for you" in lines[1]
    else:
        assert "for you" not in lines[1]  # omitted when 0 (DECISIONS: status line)


def test_wait_does_not_wake_on_join_by_default(server, join, bg):
    toks = _team_http(server, join, ["alice", "bob"])
    fut = bg(server, toks["alice"], timeout=1)
    time.sleep(0.3)
    join(server, "carol", "build")
    _assert_timed_out_with_unread(_result(fut), unread=1, for_you=1)
    # the timed-out wait consumed nothing: the join is still there for /read
    assert "carol joined" in _get(server, toks["alice"], "/read").text


def test_wait_events_wakes_on_join(server, join, bg):
    toks = _team_http(server, join, ["alice", "bob"])
    fut = bg(server, toks["alice"], timeout=10, events=1)
    time.sleep(0.3)
    assert not fut.done()
    t_join = time.monotonic()
    join(server, "carol", "build")
    w = _result(fut)
    assert w.finished - t_join < WAKE_LATENCY
    assert "X-Chat-Timeout" not in w.response.headers
    assert "carol joined" in w.response.text


def test_wait_does_not_wake_on_leave_by_default(server, join, bg):
    toks = _team_http(server, join, ["alice", "bob"])
    fut = bg(server, toks["alice"], timeout=1)
    time.sleep(0.3)
    r = _post(server, toks["bob"], "/leave", channel="build")
    assert r.status_code == 200, r.text
    _assert_timed_out_with_unread(_result(fut), unread=1, for_you=1)
    assert "bob left" in _get(server, toks["alice"], "/read").text


def test_wait_events_wakes_on_leave(server, join, bg):
    toks = _team_http(server, join, ["alice", "bob"])
    fut = bg(server, toks["alice"], timeout=10, events=1)
    time.sleep(0.3)
    assert not fut.done()
    t_leave = time.monotonic()
    r = _post(server, toks["bob"], "/leave", channel="build")
    assert r.status_code == 200, r.text
    w = _result(fut)
    assert w.finished - t_leave < WAKE_LATENCY
    assert "bob left" in w.response.text


def test_wait_does_not_wake_on_rename_by_default(server, join, bg):
    toks = _team_http(server, join, ["alice", "bob"])
    fut = bg(server, toks["alice"], timeout=1)
    time.sleep(0.3)
    r = _post(server, toks["bob"], "/name", name="bobby")
    assert r.status_code == 200, r.text
    _assert_timed_out_with_unread(_result(fut), unread=1, for_you=1)
    assert "bob is now bobby" in _get(server, toks["alice"], "/read").text


def test_wait_events_wakes_on_rename(server, join, bg):
    toks = _team_http(server, join, ["alice", "bob"])
    fut = bg(server, toks["alice"], timeout=10, events=1)
    time.sleep(0.3)
    t0 = time.monotonic()
    r = _post(server, toks["bob"], "/name", name="bobby")
    assert r.status_code == 200, r.text
    w = _result(fut)
    assert w.finished - t0 < WAKE_LATENCY
    assert "bob is now bobby" in w.response.text


def test_wait_events_accepts_true_as_boolean(server, join, bg):
    toks = _team_http(server, join, ["alice", "bob"])
    fut = bg(server, toks["alice"], timeout=10, events="true")
    time.sleep(0.3)
    t_join = time.monotonic()
    join(server, "carol", "build")
    w = _result(fut)
    assert w.finished - t_join < WAKE_LATENCY
    assert "carol joined" in w.response.text


def test_wait_blocks_despite_pending_join_then_returns_everything_on_mention(server, join, bg):
    toks = _team_http(server, join, ["alice", "bob"])
    join(server, "carol", "build")  # pending join notification for alice: no longer an immediate return
    fut = bg(server, toks["alice"], timeout=10)
    time.sleep(0.4)
    assert not fut.done(), "a pending join alone must not make /wait return"
    t_send = time.monotonic()
    _send(server, toks["bob"], "@alice build is green")
    w = _result(fut)
    assert w.finished - t_send < WAKE_LATENCY
    assert w.response.status_code == 200
    assert "X-Chat-Timeout" not in w.response.headers
    # once woken it returns ALL unread like /read, the join included, oldest first
    text = w.response.text
    assert "carol joined" in text
    assert "bob: @alice build is green" in text
    assert text.index("carol joined") < text.index("@alice build is green")
    assert _get(server, toks["alice"], "/read").text.strip() == "(no new messages)"


def test_wait_with_only_a_pending_join_times_out(server, join, bg):
    toks = _team_http(server, join, ["alice", "bob"])
    join(server, "carol", "build")
    _assert_timed_out_with_unread(_result(bg(server, toks["alice"], timeout=1)), unread=1, for_you=1)


def test_wait_events_returns_immediately_when_join_pending(server, join):
    toks = _team_http(server, join, ["alice", "bob"])
    join(server, "carol", "build")
    t0 = time.monotonic()
    r = _get(server, toks["alice"], "/wait", timeout=30, events=1)
    assert time.monotonic() - t0 < FAST
    assert r.status_code == 200
    assert "X-Chat-Timeout" not in r.headers
    assert "carol joined" in r.text


def test_wait_events_does_not_wake_on_plain_message(server, join, bg):
    # events=1 adds system events to the default rule; it does not turn into all=1
    toks = _team_http(server, join, ["alice", "bob"])
    fut = bg(server, toks["alice"], timeout=1, events=1)
    time.sleep(0.3)
    _send(server, toks["bob"], "just chatting")
    _assert_timed_out_with_unread(_result(fut), unread=1, for_you=0)


def test_wait_events_still_wakes_on_mention(server, join, bg):
    toks = _team_http(server, join, ["alice", "bob"])
    fut = bg(server, toks["alice"], timeout=10, events=1)
    time.sleep(0.3)
    t_send = time.monotonic()
    _send(server, toks["bob"], "@alice ping")
    w = _result(fut)
    assert w.finished - t_send < WAKE_LATENCY
    assert "bob: @alice ping" in w.response.text


def test_wait_all_wakes_on_plain_message_but_not_on_join(server, join, bg):
    toks = _team_http(server, join, ["alice", "bob"])
    fut = bg(server, toks["alice"], timeout=10, all=1)
    time.sleep(0.3)
    join(server, "carol", "build")
    time.sleep(0.5)
    assert not fut.done(), "all=1 woke on a join; only messages should wake it"
    t_send = time.monotonic()
    _send(server, toks["bob"], "no mention here")
    w = _result(fut)
    assert w.finished - t_send < WAKE_LATENCY
    text = w.response.text
    assert "carol joined" in text
    assert "bob: no mention here" in text
    assert text.index("carol joined") < text.index("no mention here")


def test_wait_all_does_not_wake_on_join_and_times_out(server, join, bg):
    toks = _team_http(server, join, ["alice", "bob"])
    fut = bg(server, toks["alice"], timeout=1, all=1)
    time.sleep(0.3)
    join(server, "carol", "build")
    _assert_timed_out_with_unread(_result(fut), unread=1, for_you=1)


def test_wait_all_and_events_together_wake_on_join(server, join, bg):
    toks = _team_http(server, join, ["alice", "bob"])
    fut = bg(server, toks["alice"], timeout=10, all=1, events=1)
    time.sleep(0.3)
    assert not fut.done()
    t_join = time.monotonic()
    join(server, "carol", "build")
    w = _result(fut)
    assert w.finished - t_join < WAKE_LATENCY
    assert "carol joined" in w.response.text


def test_wait_all_does_not_wake_on_private_message_between_others(server, join, bg):
    toks = _team_http(server, join, ["alice", "bob", "carol"])
    fut = bg(server, toks["alice"], timeout=1, all=1)
    time.sleep(0.3)
    _send(server, toks["bob"], "@carol the password is hunter2", private="1")
    w = _result(fut)
    assert w.elapsed >= 0.9
    assert w.response.text.strip() == NOTHING_1S  # nothing visible to alice, so no status line either


# --- /wait: timeout, caps, defaults --------------------------------------------------------------


def test_wait_timeout_text(server, join, bg):
    toks = _team_http(server, join, ["alice", "bob"])
    w = _result(bg(server, toks["alice"], timeout=1))
    assert w.response.status_code == 200
    assert 0.9 <= w.elapsed < 3.0
    assert w.response.text.strip() == NOTHING_1S  # nothing unread, so no status line


def test_wait_timeout_json(server, join, bg):
    # DECISIONS: on timeout {"messages": [], "more": 0, "timeout": true, "unread", "for_you"}
    toks = _team_http(server, join, ["alice", "bob"])
    _send(server, toks["bob"], "plain, so it does not wake us")
    w = _result(bg(server, toks["alice"], timeout=1, format="json"))
    assert w.elapsed >= 0.9
    data = w.response.json()
    assert data["timeout"] is True
    assert data["messages"] == []
    assert data["more"] == 0
    assert data["unread"] == {"build": 1}
    assert data["for_you"] == 0


def test_wait_timeout_json_with_nothing_unread(server, join, bg):
    # ASSUMPTION: `unread` is an empty object and `for_you` is 0 when nothing is unread
    # (DECISIONS: "`unread` is {channel: count}, and `for_you` is a total").
    toks = _team_http(server, join, ["alice", "bob"])
    w = _result(bg(server, toks["alice"], timeout=1, format="json"))
    data = w.response.json()
    assert data["timeout"] is True
    assert data["messages"] == []
    assert data["unread"] == {}
    assert data["for_you"] == 0


def test_wait_timeout_is_capped_at_max_wait(make_server, join, bg):
    base = make_server(max_wait=1)
    toks = _team_http(base, join, ["alice", "bob"])
    w = _result(bg(base, toks["alice"], timeout=100, client_timeout=6.0))
    assert 0.9 <= w.elapsed < 3.0, f"timeout=100 should be capped to max_wait=1, took {w.elapsed:.2f}s"
    assert w.response.text.strip() == NOTHING_1S


def test_wait_uses_default_wait_when_timeout_omitted(make_server, join, bg):
    base = make_server(default_wait=1)
    toks = _team_http(base, join, ["alice", "bob"])
    w = _result(bg(base, toks["alice"], client_timeout=6.0))
    assert 0.9 <= w.elapsed < 3.0, f"default_wait=1 should apply, took {w.elapsed:.2f}s"
    assert w.response.text.strip() == NOTHING_1S


# --- /wait: channel filter -----------------------------------------------------------------------


def _two_channels(base, join):
    """alice and bob in #build and #ops, everyone drained. Returns {name: token}."""
    toks = _team_http(base, join, ["alice", "bob"], "build")
    for tok in toks.values():
        join(base, None, "ops", token=tok)
    for tok in toks.values():
        assert _get(base, tok, "/read").status_code == 200
    return toks


def test_wait_channel_filter_ignores_other_channels(server, join, bg):
    toks = _two_channels(server, join)
    fut = bg(server, toks["alice"], channel="ops", timeout=1)
    time.sleep(0.3)
    _send(server, toks["bob"], "@alice mention in build", channel="build")
    w = _result(fut)
    assert w.elapsed >= 0.9, "a mention in #build must not wake a wait filtered to #ops"
    assert w.response.text.lstrip().startswith(NOTHING_1S)


def test_wait_channel_filter_wakes_on_that_channel(server, join, bg):
    toks = _two_channels(server, join)
    fut = bg(server, toks["alice"], channel="ops", timeout=10)
    time.sleep(0.3)
    assert not fut.done()
    t_send = time.monotonic()
    _send(server, toks["bob"], "@alice mention in ops", channel="ops")
    w = _result(fut)
    assert w.finished - t_send < WAKE_LATENCY
    assert "#ops" in w.response.text
    assert "@alice mention in ops" in w.response.text


def test_wait_without_filter_wakes_on_any_channel(server, join, bg):
    toks = _two_channels(server, join)
    fut = bg(server, toks["alice"], timeout=10)
    time.sleep(0.3)
    t_send = time.monotonic()
    _send(server, toks["bob"], "@alice mention in ops", channel="ops")
    w = _result(fut)
    assert w.finished - t_send < WAKE_LATENCY
    assert "#ops" in w.response.text


# --- /wait: presence, disconnects, concurrency ---------------------------------------------------


def test_wait_marks_user_waiting_while_blocked_and_clears_it_after(server, join, bg):
    toks = _team_http(server, join, ["alice", "bob"])
    fut = bg(server, toks["alice"], timeout=10)
    time.sleep(0.3)
    assert _member_status(server, toks["bob"], "build", "alice") == "waiting"
    _send(server, toks["bob"], "@alice wake up")
    _result(fut)
    assert _member_status(server, toks["bob"], "build", "alice") != "waiting"


def _wait_until_not_waiting(base, token, channel, name, within=3.0) -> bool:
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        if _member_status(base, token, channel, name) != "waiting":
            return True
        time.sleep(0.1)
    return False


def test_wait_survives_client_disconnect(server, join):
    toks = _team_http(server, join, ["alice", "bob"])
    # the client gives up after 0.3 s and closes the connection mid-wait
    with pytest.raises(httpx.ReadTimeout):
        httpx.get(f"{server}/wait", headers=_bearer(toks["alice"]), params={"timeout": 30}, timeout=0.3)
    # ASSUMPTION: the server notices the disconnect and drops the abandoned waiter; if it kept waiting it
    # would later wake on the mention below and swallow it (cursors advanced, response sent nowhere).
    _wait_until_not_waiting(server, toks["bob"], "build", "alice")
    _send(server, toks["bob"], "@alice are you there?")
    t0 = time.monotonic()
    r = _get(server, toks["alice"], "/wait", timeout=5)
    assert time.monotonic() - t0 < FAST
    assert "bob: @alice are you there?" in r.text
    # the server is still healthy for other calls
    assert httpx.get(f"{server}/health", timeout=HTTP_TIMEOUT).status_code == 200


def test_wait_disconnect_removes_waiting_presence(server, join):
    # PLAN §6.3 /wait step 4: "Handle client disconnects gracefully: cancel the wait, register nothing."
    toks = _team_http(server, join, ["alice", "bob"])
    with pytest.raises(httpx.ReadTimeout):
        httpx.get(f"{server}/wait", headers=_bearer(toks["alice"]), params={"timeout": 30}, timeout=0.3)
    assert _wait_until_not_waiting(server, toks["bob"], "build", "alice"), (
        "alice still shows as waiting after her client disconnected"
    )


def test_wait_new_wait_works_after_disconnect(server, join, bg):
    toks = _team_http(server, join, ["alice", "bob"])
    with pytest.raises(httpx.ReadTimeout):
        httpx.get(f"{server}/wait", headers=_bearer(toks["alice"]), params={"timeout": 30}, timeout=0.3)
    _wait_until_not_waiting(server, toks["bob"], "build", "alice")
    fut = bg(server, toks["alice"], timeout=10)
    time.sleep(0.3)
    assert not fut.done()
    t_send = time.monotonic()
    _send(server, toks["bob"], "@alice welcome back")
    w = _result(fut)
    assert w.finished - t_send < WAKE_LATENCY
    assert "bob: @alice welcome back" in w.response.text


def test_two_waiters_wake_only_for_their_own_mentions(server, join, bg):
    toks = _team_http(server, join, ["alice", "bob", "carol"])
    fut_alice = bg(server, toks["alice"], timeout=10)
    fut_bob = bg(server, toks["bob"], timeout=10)
    time.sleep(0.3)
    assert not fut_alice.done()
    assert not fut_bob.done()

    t1 = time.monotonic()
    _send(server, toks["carol"], "@alice please review")
    wa = _result(fut_alice)
    assert wa.finished - t1 < WAKE_LATENCY
    assert "carol: @alice please review" in wa.response.text
    time.sleep(0.4)
    assert not fut_bob.done(), "bob woke up for a mention of alice"

    t2 = time.monotonic()
    _send(server, toks["carol"], "@bob and you too")
    wb = _result(fut_bob)
    assert wb.finished - t2 < WAKE_LATENCY
    assert "carol: @bob and you too" in wb.response.text


def test_at_all_wakes_every_waiter_except_the_sender(server, join, bg):
    toks = _team_http(server, join, ["alice", "bob", "carol"])
    fut_alice = bg(server, toks["alice"], timeout=10)
    fut_bob = bg(server, toks["bob"], timeout=10)
    fut_carol = bg(server, toks["carol"], timeout=1)  # the sender is waiting too
    time.sleep(0.3)
    assert not any(f.done() for f in (fut_alice, fut_bob, fut_carol))

    t_send = time.monotonic()
    _send(server, toks["carol"], "@all standup in five")
    wa, wb = _result(fut_alice), _result(fut_bob)
    assert wa.finished - t_send < WAKE_LATENCY
    assert wb.finished - t_send < WAKE_LATENCY
    assert "carol: @all standup in five" in wa.response.text
    assert "carol: @all standup in five" in wb.response.text

    # the sender's own @all is not a notification for her: her wait runs out its full second
    wc = _result(fut_carol)
    assert wc.elapsed >= 0.9
    assert wc.response.text.strip() == NOTHING_1S


# --- /inbox --------------------------------------------------------------------------------------


def test_inbox_body_is_exactly_empty_without_notifications(server, join):
    toks = _team_http(server, join, ["alice", "bob"])
    r = _get(server, toks["alice"], "/inbox")
    assert r.status_code == 200
    assert r.content == b""


def test_inbox_body_is_empty_even_with_non_notification_unread(server, join):
    toks = _team_http(server, join, ["alice", "bob"])
    _send(server, toks["bob"], "just chatting")
    _send(server, toks["bob"], "still chatting")
    r = _get(server, toks["alice"], "/inbox")
    assert r.status_code == 200
    assert r.content == b""  # no "(+2 more unread)" footer without a notification


def test_inbox_lines_then_more_unread_footer(server, join):
    toks = _team_http(server, join, ["alice", "bob"])
    _send(server, toks["bob"], "@alice first")
    _send(server, toks["bob"], "chatter one")
    _send(server, toks["bob"], "@alice second")
    _send(server, toks["bob"], "chatter two")
    r = _get(server, toks["alice"], "/inbox")
    assert r.status_code == 200
    lines = r.text.splitlines()
    assert len(lines) == 3, r.text
    assert re.fullmatch(r"#build \d\d:\d\d m-\d{6} bob: @alice first", lines[0])
    assert re.fullmatch(r"#build \d\d:\d\d m-\d{6} bob: @alice second", lines[1])
    assert lines[2] == "(+2 more unread in #build)"


def test_inbox_without_other_unread_has_no_footer(server, join):
    toks = _team_http(server, join, ["alice", "bob"])
    _send(server, toks["bob"], "@alice only this")
    r = _get(server, toks["alice"], "/inbox")
    lines = r.text.splitlines()
    assert len(lines) == 1, r.text
    assert re.fullmatch(r"#build \d\d:\d\d m-\d{6} bob: @alice only this", lines[0])
    assert "more unread" not in r.text


def test_inbox_json_returns_join_and_leave_events_as_for_you(server, join):
    # they no longer wake /wait by default, but they are still notifications for the harness hook
    toks = _team_http(server, join, ["alice", "bob"])
    join(server, "carol", "build")
    assert _post(server, toks["bob"], "/leave", channel="build").status_code == 200
    r = _get(server, toks["alice"], "/inbox", format="json")
    assert r.status_code == 200
    notes = r.json()["notifications"]
    assert [(n["kind"], n["user"]["name"], n["for_you"]) for n in notes] == [
        ("join", "carol", True),
        ("leave", "bob", True),
    ]


def test_inbox_renders_system_events(server, join):
    toks = _team_http(server, join, ["alice", "bob"])
    join(server, "carol", "build")
    r = _get(server, toks["alice"], "/inbox")
    lines = r.text.splitlines()
    assert len(lines) == 1, r.text
    assert re.fullmatch(r"#build \d\d:\d\d \* carol joined", lines[0])


def test_inbox_delivers_each_notification_once(server, join):
    toks = _team_http(server, join, ["alice", "bob"])
    _send(server, toks["bob"], "@alice one")
    assert "@alice one" in _get(server, toks["alice"], "/inbox").text
    assert _get(server, toks["alice"], "/inbox").content == b""
    _send(server, toks["bob"], "@alice two")
    second = _get(server, toks["alice"], "/inbox").text
    assert "@alice two" in second
    assert "@alice one" not in second


def test_inbox_does_not_consume_unread_for_read(server, join):
    toks = _team_http(server, join, ["alice", "bob"])
    _send(server, toks["bob"], "plain one")
    _send(server, toks["bob"], "@alice ping")
    _get(server, toks["alice"], "/inbox")
    text = _get(server, toks["alice"], "/read").text
    # duplication is intentional (§6.3): /read still gives the full chronological context
    assert "bob: plain one" in text
    assert "bob: @alice ping" in text
    assert text.index("plain one") < text.index("@alice ping")


def test_inbox_after_read_is_empty(server, join):
    toks = _team_http(server, join, ["alice", "bob"])
    _send(server, toks["bob"], "@alice ping")
    _get(server, toks["alice"], "/read")
    assert _get(server, toks["alice"], "/inbox").content == b""


def test_inbox_json_shape(server, join):
    toks = _team_http(server, join, ["alice", "bob"])
    _send(server, toks["bob"], "@alice first")
    _send(server, toks["bob"], "chatter one")
    _send(server, toks["bob"], "chatter two")
    r = _get(server, toks["alice"], "/inbox", format="json")
    assert r.status_code == 200
    data = r.json()
    assert set(data) == {"notifications", "unread", "text"}
    assert data["unread"] == {"build": 2}
    assert data["text"].startswith("#build ") and "bob" in data["text"]
    assert len(data["notifications"]) == 1
    note = data["notifications"][0]
    assert note["kind"] == "msg"
    assert note["channel"] == "build"
    assert note["text"] == "@alice first"
    assert note["user"]["name"] == "bob"
    assert "bob" not in note["mentions"] and "alice" in note["mentions"]
    # ASSUMPTION: notifications delivered by /inbox carry for_you=true (§6.3 /events defines for_you
    # as "this event is a notification for this user")
    assert note["for_you"] is True


def test_inbox_json_empty(server, join):
    toks = _team_http(server, join, ["alice", "bob"])
    r = _get(server, toks["alice"], "/inbox", format="json")
    assert r.status_code == 200
    assert r.json() == {"notifications": [], "unread": {}, "text": ""}


def test_inbox_json_via_accept_header(server, join):
    toks = _team_http(server, join, ["alice", "bob"])
    _send(server, toks["bob"], "@alice ping")
    r = httpx.get(
        f"{server}/inbox",
        headers={**_bearer(toks["alice"]), "Accept": "application/json"},
        timeout=HTTP_TIMEOUT,
    )
    assert [n["text"] for n in r.json()["notifications"]] == ["@alice ping"]


def test_inbox_channel_filter(server, join):
    toks = _two_channels(server, join)
    _send(server, toks["bob"], "@alice in build", channel="build")
    _send(server, toks["bob"], "@alice in ops", channel="ops")
    ops_only = _get(server, toks["alice"], "/inbox", channel="ops").text
    assert "@alice in ops" in ops_only
    assert "@alice in build" not in ops_only
    rest = _get(server, toks["alice"], "/inbox").text
    assert "@alice in build" in rest
    assert "@alice in ops" not in rest


def test_inbox_counts_as_activity_for_presence(make_server, join, clock):
    # ASSUMPTION: "Calling /inbox updates presence or activity" (every authenticated request touches
    # last_seen_at, §6.1 Activity). Observable through the sweeper: alice only ever calls /inbox after the
    # join, yet must survive 160 simulated seconds with a 100 s presence timeout.
    base = make_server(now=clock, presence_timeout=100, sweep_interval=0.1)
    toks = _team_http(base, join, ["alice", "bob"])
    clock.advance(80)
    assert _get(base, toks["alice"], "/inbox").status_code == 200
    assert _get(base, toks["bob"], "/who").status_code == 200  # bob stays alive too
    clock.advance(80)  # 160 s since alice's join, only 80 s since her /inbox
    time.sleep(0.5)  # several sweeper ticks
    status = _member_status(base, toks["bob"], "build", "alice")
    assert status is not None, "alice was timed out although she called /inbox 80 s ago"
