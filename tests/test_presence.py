"""Presence, timeouts, return-from-timeout and /who (PLAN.md §4.3, §4.7, §4.8, §6.1 "Activity", §6.3 /who).

Service-level tests use the fake clock (``clock``) and ``presence_timeout=TIMEOUT``. The HTTP tests use real
time with tiny intervals (``presence_timeout=1``, ``sweep_interval=0.1``) except the ``/who`` formatting
tests that need minutes of idleness, which inject the fake clock into the server.
"""

from __future__ import annotations

import contextlib
import threading
import time
from collections.abc import Callable

import httpx
import pytest

from agent_chat.service import ChatError, Event, Member, PresenceChange, Service, User

TIMEOUT = 100  # presence_timeout (seconds) for the fake-clock service tests
HTTP_TIMEOUT = 5.0  # explicit client timeout for every short HTTP call


# =================================================================================================
# service-level helpers
# =================================================================================================


@pytest.fixture
def svc(make_service) -> Service:
    return make_service(presence_timeout=TIMEOUT)


def new_user(service: Service, name: str, channel: str = "build") -> User:
    return service.join(channel, name).user


def state_of(service: Service, user: User, channel: str = "build") -> str | None:
    """Membership state straight from the table (§5); None when there is no row."""
    row = service.conn.execute(
        "SELECT state FROM memberships WHERE channel = ? AND user_id = ?", (channel, user.id)
    ).fetchone()
    return row[0] if row else None


def go_idle(service: Service, clock, *keep: User) -> None:
    """Advance exactly ``TIMEOUT`` seconds; users in ``keep`` made a request 1 s before the end."""
    clock.advance(TIMEOUT - 1)
    for user in keep:
        service.touch(user)
    clock.advance(1)


def msgs(events: list[Event]) -> list[str | None]:
    return [e.text for e in events if e.kind == "msg"]


def members_by_name(service: Service, viewer: User, channel: str = "build") -> dict[str, Member]:
    """What the HTTP layer does for /who: touch the caller, then list the members."""
    service.touch(viewer)
    return {m.user.name: m for m in service.who(viewer, channel).members[channel]}


def status_of(service: Service, viewer: User, name: str, channel: str = "build") -> str:
    return members_by_name(service, viewer, channel)[name].status


# =================================================================================================
# sweep_presence
# =================================================================================================


def test_sweep_times_out_idle_user_in_every_active_channel(svc, clock):
    alice, bob = new_user(svc, "alice"), new_user(svc, "bob")
    svc.join("ops", user=alice)
    svc.join("ops", user=bob)

    go_idle(svc, clock, bob)
    emitted = svc.sweep_presence()

    assert state_of(svc, alice, "build") == "timeout"
    assert state_of(svc, alice, "ops") == "timeout"
    assert state_of(svc, bob, "build") == "active"
    assert state_of(svc, bob, "ops") == "active"
    assert sorted(e.channel for e in emitted) == ["build", "ops"]
    for e in emitted:
        assert (e.kind, e.detail, e.user_id, e.user_name) == ("leave", "timeout", alice.id, "alice")


def test_sweep_is_inclusive_at_exactly_presence_timeout(svc, clock):
    alice, bob = new_user(svc, "alice"), new_user(svc, "bob")
    clock.advance(TIMEOUT - 0.5)
    svc.touch(bob)
    assert svc.sweep_presence() == []  # alice idle for TIMEOUT - 0.5 s: still present
    assert state_of(svc, alice) == "active"

    clock.advance(0.5)  # alice has now been idle for exactly TIMEOUT seconds
    emitted = svc.sweep_presence()  # ASSUMPTION: "idle >= presence_timeout" is inclusive (task text, §4.7)
    assert [(e.kind, e.user_id) for e in emitted] == [("leave", alice.id)]
    assert state_of(svc, alice) == "timeout"
    assert state_of(svc, bob) == "active"


def test_sweep_leaves_recently_active_user_alone(svc, clock):
    alice, bob = new_user(svc, "alice"), new_user(svc, "bob")
    clock.advance(TIMEOUT * 0.8)
    svc.touch(bob)  # bob's last request is more recent than alice's
    clock.advance(TIMEOUT * 0.3)  # alice idle 1.1x timeout, bob only 0.3x

    emitted = svc.sweep_presence()

    assert state_of(svc, alice) == "timeout"
    assert state_of(svc, bob) == "active"
    assert [e.user_id for e in emitted] == [alice.id]


def test_new_user_is_not_timed_out_right_after_joining(svc, clock):
    # ASSUMPTION: creating a user sets last_seen_at to "now" (otherwise a fresh user would look idle).
    alice = new_user(svc, "alice")
    clock.advance(TIMEOUT - 1)
    assert svc.sweep_presence() == []
    assert state_of(svc, alice) == "active"


def test_sweep_never_times_out_a_waiting_user(svc, clock):
    alice = new_user(svc, "alice")
    svc.presence.waiting[alice.id] += 1
    clock.advance(10 * 24 * 3600)  # however idle

    assert svc.sweep_presence() == []
    assert state_of(svc, alice) == "active"


def test_sweep_never_times_out_an_sse_connected_user(svc, clock):
    alice = new_user(svc, "alice")
    svc.presence.sse[alice.id] += 1
    clock.advance(10 * 24 * 3600)

    assert svc.sweep_presence() == []
    assert state_of(svc, alice) == "active"


def test_waiting_protection_ends_with_the_wait(svc, clock):
    alice = new_user(svc, "alice")
    svc.presence.waiting[alice.id] += 1
    clock.advance(TIMEOUT * 5)
    assert svc.sweep_presence() == []

    svc.presence.waiting[alice.id] -= 1  # the /wait call ended without the HTTP layer touching the user
    emitted = svc.sweep_presence()
    assert [(e.kind, e.detail) for e in emitted] == [("leave", "timeout")]
    assert state_of(svc, alice) == "timeout"


def test_sse_protection_ends_with_the_connection(svc, clock):
    alice = new_user(svc, "alice")
    svc.presence.sse[alice.id] += 1
    clock.advance(TIMEOUT * 5)
    assert svc.sweep_presence() == []

    svc.presence.sse[alice.id] -= 1
    assert len(svc.sweep_presence()) == 1
    assert state_of(svc, alice) == "timeout"


def test_sweep_waiting_and_idle_users_are_judged_separately(svc, clock):
    alice, bob, carol = (new_user(svc, n) for n in ("alice", "bob", "carol"))
    svc.presence.waiting[alice.id] += 1
    svc.presence.sse[bob.id] += 1
    clock.advance(TIMEOUT * 2)

    emitted = svc.sweep_presence()

    assert [e.user_id for e in emitted] == [carol.id]
    assert state_of(svc, alice) == "active"
    assert state_of(svc, bob) == "active"
    assert state_of(svc, carol) == "timeout"


def test_presence_timeout_zero_disables_sweeping(make_service, clock):
    service = make_service(presence_timeout=0)
    alice = new_user(service, "alice")
    clock.advance(365 * 24 * 3600)

    assert service.sweep_presence() == []
    assert state_of(service, alice) == "active"


def test_sweep_does_not_touch_explicitly_left_memberships(svc, clock):
    alice, bob = new_user(svc, "alice"), new_user(svc, "bob")
    svc.join("ops", user=alice)
    svc.leave(alice, "ops")

    go_idle(svc, clock, bob)
    emitted = svc.sweep_presence()

    assert state_of(svc, alice, "ops") == "left"  # stays left: only an explicit join reactivates it
    assert state_of(svc, alice, "build") == "timeout"
    assert [e.channel for e in emitted] == ["build"]


def test_sweep_ignores_a_user_with_no_active_membership(svc, clock):
    alice, bob = new_user(svc, "alice"), new_user(svc, "bob")
    svc.leave(alice, "build")

    go_idle(svc, clock, bob)

    assert svc.sweep_presence() == []
    assert state_of(svc, alice) == "left"


def test_sweep_twice_does_not_repeat_the_leave_event(svc, clock):
    alice, bob = new_user(svc, "alice"), new_user(svc, "bob")
    go_idle(svc, clock, bob)
    assert len(svc.sweep_presence()) == 1

    clock.advance(TIMEOUT * 3)
    svc.touch(bob)
    assert svc.sweep_presence() == []
    leaves = [e for e in svc.history(bob, "build").events if e.kind == "leave"]
    assert len(leaves) == 1
    assert state_of(svc, alice) == "timeout"


def test_sweep_returns_exactly_the_emitted_events(svc, clock):
    alice, bob, carol = (new_user(svc, n) for n in ("alice", "bob", "carol"))
    svc.join("ops", user=alice)
    svc.join("ops", user=carol)

    go_idle(svc, clock, bob)
    emitted = svc.sweep_presence()

    rows = svc.conn.execute(
        "SELECT seq, channel, user_id, detail FROM events WHERE kind = 'leave'"
    ).fetchall()
    assert sorted(e.seq for e in emitted) == sorted(r["seq"] for r in rows)  # nothing missing, nothing extra
    assert sorted((e.channel, e.user_id) for e in emitted) == sorted(
        [("build", alice.id), ("build", carol.id), ("ops", alice.id), ("ops", carol.id)]
    )
    assert all(e.detail == "timeout" for e in emitted)
    assert [e.seq for e in emitted] == sorted(e.seq for e in emitted)  # oldest first
    seen_by_bob = [e.seq for e in svc.history(bob, "build").events if e.kind == "leave"]
    assert seen_by_bob == [e.seq for e in emitted if e.channel == "build"]


def test_sweep_leave_events_are_visible_notifications_to_others(svc, clock):
    alice, bob = new_user(svc, "alice"), new_user(svc, "bob")
    go_idle(svc, clock, bob)
    svc.sweep_presence()

    inbox = svc.inbox(bob)

    assert [(e.kind, e.detail, e.user_id) for e in inbox.notifications] == [("leave", "timeout", alice.id)]


# =================================================================================================
# touch
# =================================================================================================


def test_touch_refreshes_last_seen_so_a_later_sweep_spares_the_user(svc, clock):
    alice, bob = new_user(svc, "alice"), new_user(svc, "bob")
    clock.advance(TIMEOUT - 10)
    svc.touch(alice)
    svc.touch(bob)
    clock.advance(TIMEOUT - 10)  # 2*TIMEOUT-20 since the join, only TIMEOUT-10 since the touch

    assert svc.sweep_presence() == []
    assert state_of(svc, alice) == "active"

    clock.advance(10)  # now exactly TIMEOUT since the touch
    assert len(svc.sweep_presence()) == 2


def test_touch_reactivates_timeout_memberships_with_back_events(svc, clock):
    alice, bob = new_user(svc, "alice"), new_user(svc, "bob")
    svc.join("ops", user=alice)
    go_idle(svc, clock, bob)
    svc.sweep_presence()
    assert state_of(svc, alice, "build") == state_of(svc, alice, "ops") == "timeout"

    emitted = svc.touch(alice)

    assert state_of(svc, alice, "build") == "active"
    assert state_of(svc, alice, "ops") == "active"
    assert sorted(e.channel for e in emitted) == ["build", "ops"]
    for e in emitted:
        assert (e.kind, e.detail, e.user_id, e.user_name) == ("join", "back", alice.id, "alice")
    assert svc.touch(alice) == []  # a second request has nothing left to reactivate


def test_touch_back_events_are_stored_and_reach_other_members(svc, clock):
    alice, bob = new_user(svc, "alice"), new_user(svc, "bob")
    go_idle(svc, clock, bob)
    svc.sweep_presence()
    svc.read(bob)  # bob consumes alice's leave(timeout)

    emitted = svc.touch(alice)
    seen_by_bob = svc.read(bob).events

    assert [e.seq for e in seen_by_bob] == [e.seq for e in emitted]
    assert [(e.kind, e.detail) for e in seen_by_bob] == [("join", "back")]


def test_timeout_leave_and_back_events_notify_but_do_not_wake(svc, clock):
    # owner decision "notify, don't wake": `left (timed out)` and `is back` are for_you notifications
    # (counted, returned by inbox), but only a wait with events=True wakes on them
    alice, bob = new_user(svc, "alice"), new_user(svc, "bob")
    go_idle(svc, clock, bob)
    svc.sweep_presence()
    assert svc.pending(bob) is False
    assert svc.pending(bob, all=True) is False
    assert svc.pending(bob, events=True) is True
    assert [(c.unread, c.for_you) for c in svc.unread_counts(bob)] == [(1, 1)]
    leave = svc.inbox(bob).notifications
    assert [(e.kind, e.detail, e.for_you) for e in leave] == [("leave", "timeout", True)]

    svc.touch(alice)  # alice is back
    assert svc.pending(bob) is False
    assert svc.pending(bob, events=True) is True
    back = svc.inbox(bob).notifications
    assert [(e.kind, e.detail, e.for_you) for e in back] == [("join", "back", True)]


def test_touch_does_not_reactivate_left_memberships(svc, clock):
    alice, bob = new_user(svc, "alice"), new_user(svc, "bob")
    svc.join("ops", user=alice)
    svc.leave(alice, "ops")
    go_idle(svc, clock, bob)
    svc.sweep_presence()  # build -> timeout, ops stays left

    emitted = svc.touch(alice)

    assert state_of(svc, alice, "build") == "active"
    assert state_of(svc, alice, "ops") == "left"
    assert [(e.channel, e.detail) for e in emitted] == [("build", "back")]


def test_touch_on_a_user_who_only_has_left_memberships_does_nothing(svc):
    alice = new_user(svc, "alice")
    svc.leave(alice, "build")

    assert svc.touch(alice) == []
    assert state_of(svc, alice) == "left"


def test_touch_returns_empty_list_when_nothing_changed(svc, clock):
    alice = new_user(svc, "alice")
    clock.advance(5)

    assert svc.touch(alice) == []
    assert svc.touch(alice) == []
    assert state_of(svc, alice) == "active"


def test_touch_without_any_membership_returns_empty_list(svc):
    alice = new_user(svc, "alice")
    svc.leave(alice, "*")
    assert svc.touch(alice) == []


# =================================================================================================
# return from timeout keeps the cursors; explicit leave + rejoin resets them
# =================================================================================================


def test_return_from_timeout_keeps_cursors_and_read_returns_missed_messages(svc, clock):
    alice, bob = new_user(svc, "alice"), new_user(svc, "bob")
    svc.send(bob, "seen")
    assert msgs(svc.read(alice).events) == ["seen"]  # alice's cursor moves past "seen"
    svc.send(bob, "unread-before-timeout")

    go_idle(svc, clock, bob)
    svc.sweep_presence()
    svc.send(bob, "posted-while-timed-out")
    svc.touch(alice)

    assert msgs(svc.read(alice).events) == ["unread-before-timeout", "posted-while-timed-out"]
    assert svc.read(alice).events == []  # and they are consumed


def test_explicit_leave_and_rejoin_resets_cursors_unlike_timeout(svc):
    alice, bob = new_user(svc, "alice"), new_user(svc, "bob")
    svc.leave(alice, "build")
    svc.send(bob, "posted-while-left")

    result = svc.join("build", user=alice)

    assert result.history is True
    assert "posted-while-left" in msgs(result.messages)  # shown as history on rejoin ...
    assert msgs(svc.read(alice).events) == []  # ... but not as unread: the cursors jumped to the max seq


def test_nothing_is_delivered_while_timed_out_and_all_of_it_after_touch(svc, clock):
    # ASSUMPTION: read() before touch() on a timed-out user either raises ChatError or returns nothing.
    alice, bob = new_user(svc, "alice"), new_user(svc, "bob")
    go_idle(svc, clock, bob)
    svc.sweep_presence()
    svc.send(bob, "hello?")
    try:
        delivered = svc.read(alice).events
    except ChatError:
        delivered = []
    assert msgs(delivered) == []
    svc.touch(alice)
    assert msgs(svc.read(alice).events) == ["hello?"]


# =================================================================================================
# a timed-out user does not count as active
# =================================================================================================


def test_timed_out_user_is_not_counted_in_channels_and_member_lists(svc, clock):
    alice, bob = new_user(svc, "alice"), new_user(svc, "bob")
    assert {c.name: c.members for c in svc.channels()} == {"build": 2}

    go_idle(svc, clock, bob)
    svc.sweep_presence()

    assert {c.name: c.members for c in svc.channels()} == {"build": 1}
    assert [m.user.name for m in svc.who(bob, "build").members["build"]] == ["bob"]
    carol_join = svc.join("build", "carol")
    assert [m.user.name for m in carol_join.members] == ["bob", "carol"]

    svc.touch(alice)
    assert {c.name: c.members for c in svc.channels()} == {"build": 3}
    assert [m.user.name for m in svc.who(bob, "build").members["build"]] == ["alice", "bob", "carol"]


def test_mention_of_a_timed_out_user_is_reported_as_unknown(svc, clock):
    alice, bob = new_user(svc, "alice"), new_user(svc, "bob")
    go_idle(svc, clock, bob)
    svc.sweep_presence()

    result = svc.send(bob, "@alice are you there?")

    assert result.unknown_mentions == ["alice"]
    assert "alice" not in [m.lower() for m in result.members]
    assert result.event.targets == frozenset()  # she is not a target: nothing to notify her about

    svc.touch(alice)
    again = svc.send(bob, "@alice welcome back")
    assert again.unknown_mentions == []
    assert again.event.targets == frozenset({alice.id})


# =================================================================================================
# name reclaim interplay (§4.8)
# =================================================================================================


def test_user_timed_out_of_all_channels_can_be_reclaimed_by_name(svc, clock):
    alice, bob = new_user(svc, "alice"), new_user(svc, "bob")
    svc.join("ops", user=alice)
    go_idle(svc, clock, bob)
    svc.sweep_presence()
    assert state_of(svc, alice, "build") == state_of(svc, alice, "ops") == "timeout"

    reclaimed = svc.join("build", "alice")  # token-less join with the same name

    assert reclaimed.user.id == alice.id  # same id: history stays coherent
    assert reclaimed.token  # a new token is issued
    assert svc.authenticate(reclaimed.token).id == alice.id
    assert reclaimed.channel == "build"


def test_reclaim_rotates_the_token_and_invalidates_the_old_one(svc, clock):
    created = svc.join("build", "alice")
    alice, old_token = created.user, created.token
    assert old_token
    bob = new_user(svc, "bob")
    go_idle(svc, clock, bob)
    svc.sweep_presence()

    reclaimed = svc.join("build", "alice")

    assert reclaimed.token and reclaimed.token != old_token
    assert svc.authenticate(reclaimed.token) == alice
    with pytest.raises(ChatError) as exc:
        svc.authenticate(old_token)
    assert exc.value.status == 401


def test_reclaim_matches_the_name_case_insensitively(svc, clock):
    alice, bob = new_user(svc, "Alice"), new_user(svc, "bob")
    go_idle(svc, clock, bob)
    svc.sweep_presence()

    reclaimed = svc.join("build", "ALICE")

    assert reclaimed.user.id == alice.id


@pytest.mark.parametrize("counter", ["waiting", "sse"])
def test_timed_out_but_waiting_or_online_user_is_not_reclaimable(svc, clock, counter):
    alice, bob = new_user(svc, "alice"), new_user(svc, "bob")
    go_idle(svc, clock, bob)
    svc.sweep_presence()
    assert state_of(svc, alice) == "timeout"
    getattr(svc.presence, counter)[alice.id] += 1

    with pytest.raises(ChatError) as exc:
        svc.join("build", "alice")

    assert exc.value.status == 409
    assert 'name "alice" is in use' in exc.value.message
    assert exc.value.hint is not None
    assert "alice-2" in exc.value.hint


def test_active_idle_user_is_not_reclaimable(svc, clock):
    new_user(svc, "alice")
    clock.advance(TIMEOUT - 1)  # idle, but not yet timed out: still an active member

    with pytest.raises(ChatError) as exc:
        svc.join("build", "alice")

    assert exc.value.status == 409


# =================================================================================================
# who: statuses, precedence, ordering
# =================================================================================================


@pytest.mark.parametrize(
    ("idle_seconds", "status", "minutes"),
    [
        (0, "active", None),
        (59, "active", None),
        (60, "idle", 1),
        (119, "idle", 1),
        (120, "idle", 2),
        (12 * 60 + 30, "idle", 12),
    ],
)
def test_who_idle_threshold_and_whole_minutes(make_service, clock, idle_seconds, status, minutes):
    service = make_service()  # default 30 min presence timeout: nobody times out in these cases
    alice, bob = new_user(service, "alice"), new_user(service, "bob")
    clock.advance(idle_seconds)

    bob_member = members_by_name(service, alice)["bob"]  # alice makes a request now, bob does not

    assert bob_member.status == status
    assert bob_member.idle_minutes == minutes
    assert bob_member.you is False
    assert bob_member.user == bob


def test_who_you_flag_marks_only_the_caller(svc):
    alice, bob, carol = (new_user(svc, n) for n in ("alice", "bob", "carol"))

    members = members_by_name(svc, bob)

    assert {name: m.you for name, m in members.items()} == {"alice": False, "bob": True, "carol": False}
    assert members["bob"].user == bob
    assert alice.id != carol.id


def test_who_caller_is_active_even_if_idle_before_the_request(make_service, clock):
    service = make_service()
    alice = new_user(service, "alice")
    clock.advance(600)

    me = members_by_name(service, alice)["alice"]  # the request itself is activity

    assert (me.status, me.idle_minutes, me.you) == ("active", None, True)


def test_who_status_precedence_waiting_online_idle_active(make_service, clock):
    service = make_service()
    alice, bob = new_user(service, "alice"), new_user(service, "bob")
    assert status_of(service, alice, "bob") == "active"

    clock.advance(5 * 60)
    bob_member = members_by_name(service, alice)["bob"]
    assert (bob_member.status, bob_member.idle_minutes) == ("idle", 5)

    service.presence.sse[bob.id] += 1  # online beats idle
    assert status_of(service, alice, "bob") == "online"

    service.presence.waiting[bob.id] += 1  # waiting beats online
    assert status_of(service, alice, "bob") == "waiting"

    service.presence.sse[bob.id] -= 1  # waiting beats idle too
    assert status_of(service, alice, "bob") == "waiting"

    service.presence.waiting[bob.id] -= 1
    assert status_of(service, alice, "bob") == "idle"

    service.touch(bob)  # a fresh request: active again ...
    assert status_of(service, alice, "bob") == "active"
    service.presence.sse[bob.id] += 1  # ... and online beats active
    assert status_of(service, alice, "bob") == "online"
    service.presence.waiting[bob.id] += 1
    assert status_of(service, alice, "bob") == "waiting"  # waiting beats active as well


def test_who_waiting_beats_online_when_both_hold(svc):
    alice, bob = new_user(svc, "alice"), new_user(svc, "bob")
    svc.presence.sse[bob.id] += 1
    svc.presence.waiting[bob.id] += 1

    assert status_of(svc, alice, "bob") == "waiting"


def test_who_members_sorted_case_insensitively(svc):
    names = ["bob", "Alice", "Dave", "carol", "eve"]
    users = [new_user(svc, n) for n in names]

    listed = [m.user.name for m in svc.who(users[0], "build").members["build"]]

    assert listed == ["Alice", "bob", "carol", "Dave", "eve"]  # plain ASCII order would put Alice, Dave first


def test_who_lists_channels_sorted_and_scopes_to_the_requested_one(svc):
    alice = new_user(svc, "alice", "zeta")
    svc.join("alpha", user=alice)
    svc.join("mid", user=alice)
    bob = new_user(svc, "bob", "alpha")

    everything = svc.who(alice)
    assert everything.user == alice
    assert everything.channels == ["alpha", "mid", "zeta"]
    assert set(everything.members) == {"alpha", "mid", "zeta"}
    assert [m.user.name for m in everything.members["alpha"]] == ["alice", "bob"]

    only = svc.who(alice, "alpha")
    assert only.channels == ["alpha", "mid", "zeta"]  # ASSUMPTION: `channels` is always all of the caller's
    assert set(only.members) == {"alpha"}
    assert bob.id != alice.id


def test_who_does_not_list_timed_out_members(svc, clock):
    alice, bob = new_user(svc, "alice"), new_user(svc, "bob")
    go_idle(svc, clock, bob)
    svc.sweep_presence()

    assert list(members_by_name(svc, bob)) == ["bob"]
    assert alice.id != bob.id


# =================================================================================================
# presence_of
# =================================================================================================


def test_presence_of_reports_status_in_each_active_channel(svc, clock):
    alice = new_user(svc, "alice", "build")
    svc.join("ops", user=alice)
    svc.join("lab", user=alice)

    plain = svc.presence_of(alice.id)
    assert {p.channel: p.status for p in plain} == {"build": "active", "lab": "active", "ops": "active"}
    assert all(isinstance(p, PresenceChange) and p.user == alice for p in plain)

    svc.presence.waiting[alice.id] += 1
    assert {p.status for p in svc.presence_of(alice.id)} == {"waiting"}
    svc.presence.waiting[alice.id] -= 1

    svc.presence.sse[alice.id] += 1
    assert {p.status for p in svc.presence_of(alice.id)} == {"online"}
    svc.presence.sse[alice.id] -= 1

    clock.advance(10 * 60)
    assert {p.status for p in svc.presence_of(alice.id)} == {"idle"}


def test_presence_of_skips_left_and_timed_out_channels(svc, clock):
    alice, bob = new_user(svc, "alice", "build"), new_user(svc, "bob", "build")
    svc.join("ops", user=alice)
    svc.join("lab", user=alice)
    svc.leave(alice, "lab")
    assert {p.channel for p in svc.presence_of(alice.id)} == {"build", "ops"}

    go_idle(svc, clock, bob)
    svc.sweep_presence()

    assert svc.presence_of(alice.id) == []
    assert {p.channel for p in svc.presence_of(bob.id)} == {"build"}


# =================================================================================================
# HTTP helpers (real time)
# =================================================================================================


def wait_until(predicate: Callable[[], object], timeout: float = 5.0, interval: float = 0.05, what: str = ""):
    """Poll ``predicate`` until truthy (returned) or fail after ``timeout`` seconds."""
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value:
            return value
        if time.monotonic() >= deadline:
            raise AssertionError(f"timed out after {timeout}s waiting for: {what or predicate}")
        time.sleep(interval)


def bearer(user: dict) -> dict[str, str]:
    return {"Authorization": f"Bearer {user['token']}"}


def call(base: str, method: str, path: str, user: dict, **params) -> httpx.Response:
    if method == "GET":
        return httpx.get(f"{base}{path}", params=params, headers=bearer(user), timeout=HTTP_TIMEOUT)
    return httpx.post(f"{base}{path}", data=params, headers=bearer(user), timeout=HTTP_TIMEOUT)


def get(base: str, path: str, user: dict, **params) -> httpx.Response:
    return call(base, "GET", path, user, **params)


def post(base: str, path: str, user: dict, **params) -> httpx.Response:
    return call(base, "POST", path, user, **params)


class TextReader:
    """Accumulates the text of repeated ``GET /read`` calls (each call consumes what it returns)."""

    def __init__(self, base: str, user: dict) -> None:
        self.base, self.user, self.text = base, user, ""

    def pump(self) -> str:
        r = get(self.base, "/read", self.user)
        assert r.status_code == 200, r.text
        self.text += r.text + "\n"
        return self.text

    def wait_for(self, needle: str, timeout: float = 5.0) -> str:
        wait_until(lambda: needle in self.pump(), timeout, what=f"{needle!r} in /read output")
        return self.text


class JsonReader:
    """Accumulates the events of repeated ``GET /read?format=json`` calls."""

    def __init__(self, base: str, user: dict) -> None:
        self.base, self.user, self.events = base, user, []

    def pump(self) -> list[dict]:
        r = get(self.base, "/read", self.user, format="json")
        assert r.status_code == 200, r.text
        self.events += r.json()["messages"]
        return self.events

    def wait_for(self, predicate: Callable[[dict], bool], what: str, timeout: float = 5.0) -> dict:
        def find():
            return next((e for e in self.pump() if predicate(e)), None)

        return wait_until(find, timeout, what=what)


class Waiter:
    """A ``GET /wait`` running in a background thread."""

    def __init__(self, base: str, user: dict, timeout: float, **params) -> None:
        self.response: httpx.Response | None = None
        self.error: Exception | None = None
        self.started = time.monotonic()
        self.finished: float | None = None
        self._args = (base, user, timeout, params)
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self) -> None:
        base, user, timeout, params = self._args
        try:
            self.response = httpx.get(
                f"{base}/wait",
                params={"timeout": timeout, **params},
                headers=bearer(user),
                timeout=timeout + HTTP_TIMEOUT,
            )
        except Exception as exc:  # reported by result()
            self.error = exc
        self.finished = time.monotonic()

    def result(self, timeout: float = 8.0) -> httpx.Response:
        self.thread.join(timeout)
        assert not self.thread.is_alive(), "GET /wait did not return in time"
        assert self.error is None, repr(self.error)
        assert self.response is not None
        return self.response


@pytest.fixture
def heartbeat():
    """``start(base, user)``: make a /who request every 0.25 s in the background (keeps the user present)."""
    running: list[tuple[threading.Event, threading.Thread]] = []

    def start(base: str, user: dict, period: float = 0.25) -> None:
        stop = threading.Event()

        def run() -> None:
            with httpx.Client(timeout=3.0) as client:
                while not stop.wait(period):
                    with contextlib.suppress(httpx.HTTPError):
                        client.get(f"{base}/who", headers=bearer(user))

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        running.append((stop, thread))

    yield start
    for stop, thread in running:
        stop.set()
        thread.join(2)


@pytest.fixture
def fast(make_server, join) -> Callable[..., tuple[str, dict[str, dict]]]:
    """``fast("alice", "bob")`` -> (base_url, {name: join-json}); presence_timeout=1 s, sweep every 0.1 s.

    Users join #build in the given order, so later users' join events are unread for earlier ones.
    """

    def build(*names: str, channel: str = "build") -> tuple[str, dict[str, dict]]:
        base = make_server(presence_timeout=1, sweep_interval=0.1)
        users = {}
        for name in names:
            users[name] = join(base, name, channel)
        return base, users

    return build


def idle_out(base: str, observer: dict, name: str) -> TextReader:
    """Wait (via the observer's /read) until ``name`` has been auto-left; returns the observer's reader."""
    reader = TextReader(base, observer)
    reader.wait_for(f"* {name} left (timed out)")
    return reader


# =================================================================================================
# HTTP: auto-leave after inactivity
# =================================================================================================


def test_idle_user_is_auto_left_and_others_see_it_in_text(fast, heartbeat):
    base, u = fast("alice", "bob")
    heartbeat(base, u["bob"])
    reader = TextReader(base, u["bob"])

    time.sleep(0.3)  # alice has been silent for far less than presence_timeout: nothing yet
    assert "timed out" not in reader.pump()

    text = reader.wait_for("* alice left (timed out)", timeout=5.0)
    assert "alice left (timed out)" in text
    assert "* bob left" not in text  # bob kept making requests


def test_idle_user_auto_left_json_event(fast, heartbeat):
    base, u = fast("alice", "bob")
    heartbeat(base, u["bob"])
    reader = JsonReader(base, u["bob"])

    event = reader.wait_for(lambda e: e["kind"] == "leave", what="a leave event for alice")

    assert event["detail"] == "timeout"
    assert event["channel"] == "build"
    assert event["user"] == {"id": u["alice"]["user"]["id"], "name": "alice"}
    assert event["for_you"] is True  # leave events are notifications for the other members (§4.6)
    assert event["kind"] == "leave"
    assert [e for e in reader.events if e["kind"] == "leave"] == [event]  # exactly one


def test_auto_left_user_is_gone_from_who_and_channels(fast, heartbeat):
    base, u = fast("alice", "bob")
    heartbeat(base, u["bob"])
    idle_out(base, u["bob"], "alice")

    who = get(base, "/who", u["bob"], format="json").json()
    assert [m["name"] for m in who["members"]["build"]] == ["bob"]
    channels = httpx.get(f"{base}/channels", params={"format": "json"}, timeout=HTTP_TIMEOUT).json()
    assert channels["channels"] == [{"name": "build", "members": 1}]


REACTIVATING_REQUESTS = [
    pytest.param("GET", "/who", {}, id="who"),
    pytest.param("GET", "/inbox", {}, id="inbox"),
    pytest.param("GET", "/read", {}, id="read"),
    pytest.param("GET", "/history", {"channel": "build"}, id="history"),
    pytest.param("POST", "/send", {"text": "first thing after the pause"}, id="send"),
]


@pytest.mark.parametrize(("method", "path", "params"), REACTIVATING_REQUESTS)
def test_any_authenticated_request_reactivates_a_timed_out_user(fast, heartbeat, method, path, params):
    base, u = fast("alice", "bob")
    heartbeat(base, u["bob"])
    reader = idle_out(base, u["bob"], "alice")

    r = call(base, method, path, u["alice"], **params)
    assert r.status_code == 200, r.text

    text = reader.wait_for("* alice is back")
    assert "alice is back" in text
    who = get(base, "/who", u["alice"])
    assert "in #build" in who.text.splitlines()[0]


def test_reactivated_user_can_send_again_without_rejoining(fast, heartbeat):
    base, u = fast("alice", "bob")
    heartbeat(base, u["bob"])
    reader = JsonReader(base, u["bob"])
    reader.wait_for(lambda e: e["kind"] == "leave", what="alice's timeout")

    assert get(base, "/who", u["alice"]).status_code == 200  # any request brings her back ...
    sent = post(base, "/send", u["alice"], text="I am back, hello")  # ... and she can send, no /join
    assert sent.status_code == 200, sent.text

    back = reader.wait_for(lambda e: e["kind"] == "join", what="alice's back event")
    assert back["detail"] == "back"
    assert back["user"]["name"] == "alice"
    message = reader.wait_for(lambda e: e["kind"] == "msg", what="alice's message")
    assert message["text"] == "I am back, hello"
    assert message["user"]["name"] == "alice"
    assert back["seq"] < message["seq"]


def test_timed_out_user_returns_to_unread_cursors_over_http(fast, heartbeat):
    base, u = fast("alice", "bob")
    heartbeat(base, u["bob"])
    idle_out(base, u["bob"], "alice")
    sent = post(base, "/send", u["bob"], text="posted while alice was timed out")
    assert sent.status_code == 200, sent.text

    r = get(base, "/read", u["alice"])  # first request after the timeout

    assert r.status_code == 200
    assert "bob: posted while alice was timed out" in r.text  # cursors were kept (§4.3)


def test_blocked_wait_longer_than_presence_timeout_is_not_timed_out(fast, heartbeat):
    base, u = fast("alice", "bob")
    heartbeat(base, u["bob"])
    assert get(base, "/read", u["alice"]).status_code == 200  # consume bob's join so /wait really blocks
    waiter = Waiter(base, u["alice"], timeout=3)

    time.sleep(1.8)  # > presence_timeout (1 s) plus a few sweeps
    who = get(base, "/who", u["bob"])
    history = get(base, "/history", u["bob"], channel="build")

    assert "alice (waiting)" in who.text
    assert "timed out" not in history.text
    response = waiter.result()
    assert response.status_code == 200
    assert "nothing for you in 3s" in response.text
    after = get(base, "/who", u["alice"])
    assert "#build" in after.text.splitlines()[0]  # still a member once the wait returned


def test_timeout_leave_event_does_not_wake_a_default_waiter(fast):
    base, u = fast("alice", "bob")  # bob's own /wait keeps him present
    waiter = Waiter(base, u["bob"], timeout=3)

    # /history touches no cursors, so it can watch for the timeout without consuming it
    wait_until(
        lambda: "* alice left (timed out)" in get(base, "/history", u["bob"], channel="build").text,
        timeout=3,
        what="alice's timeout leave",
    )
    time.sleep(0.3)
    assert waiter.thread.is_alive(), "a timeout leave woke a default /wait"

    response = waiter.result(timeout=7)
    assert response.status_code == 200
    assert response.headers.get("X-Chat-Timeout") == "1"
    assert "nothing for you in 3s" in response.text
    assert "1 for you" in response.text  # still a notification, just not a wake-up
    assert "* alice left (timed out)" in get(base, "/read", u["bob"]).text


def test_timeout_leave_event_wakes_a_member_waiting_with_events(fast):
    base, u = fast("alice", "bob")  # bob's own /wait keeps him present
    waiter = Waiter(base, u["bob"], timeout=5, events=1)

    response = waiter.result(timeout=7)

    assert response.status_code == 200
    assert "* alice left (timed out)" in response.text
    assert waiter.finished is not None
    assert waiter.finished - waiter.started < 4.5  # woken by the event, not by the 5 s wait timeout


def test_back_event_does_not_wake_a_default_waiter(fast, heartbeat):
    base, u = fast("alice", "bob")
    heartbeat(base, u["bob"])
    idle_out(base, u["bob"], "alice")  # bob's /read consumes the timeout leave: a quiet baseline
    waiter = Waiter(base, u["bob"], timeout=1)
    time.sleep(0.2)  # let bob block

    assert get(base, "/who", u["alice"]).status_code == 200  # alice is back

    response = waiter.result(timeout=5)
    assert waiter.finished is not None
    assert waiter.finished - waiter.started >= 0.9
    assert response.headers.get("X-Chat-Timeout") == "1"
    assert "nothing for you in 1s" in response.text
    assert "* alice is back" in get(base, "/read", u["bob"]).text


def test_back_event_wakes_a_member_waiting_with_events(fast):
    base, u = fast("alice", "bob")
    first = Waiter(base, u["bob"], timeout=5, events=1).result(timeout=7)
    assert "alice left (timed out)" in first.text
    second = Waiter(base, u["bob"], timeout=5, events=1)
    time.sleep(0.2)  # let bob block

    assert get(base, "/who", u["alice"]).status_code == 200

    response = second.result(timeout=7)
    assert "* alice is back" in response.text
    assert second.finished is not None
    assert second.finished - second.started < 4.5


# =================================================================================================
# HTTP: explicit leave is final
# =================================================================================================


def test_explicit_leave_is_not_reversed_by_later_requests(fast, heartbeat):
    base, u = fast("alice", "bob")
    heartbeat(base, u["bob"])
    assert post(base, "/leave", u["alice"], channel="build").status_code == 200

    deadline = time.monotonic() + 1.5  # cross presence_timeout while staying active as a user
    while time.monotonic() < deadline:
        assert get(base, "/who", u["alice"]).status_code == 200
        assert get(base, "/inbox", u["alice"]).status_code == 200
        time.sleep(0.2)

    denied = get(base, "/read", u["alice"], channel="build")
    assert denied.status_code == 403
    assert denied.text.startswith("error: you are not in #build")
    history = get(base, "/history", u["bob"], channel="build").text
    assert "* alice left" in history
    assert "is back" not in history
    assert "timed out" not in history  # `left` memberships are never swept either

    rejoined = httpx.post(
        f"{base}/join", data={"channel": "build"}, headers=bearer(u["alice"]), timeout=HTTP_TIMEOUT
    )
    assert rejoined.status_code == 200, rejoined.text
    assert get(base, "/read", u["alice"], channel="build").status_code == 200
    assert "* alice joined" in get(base, "/history", u["bob"], channel="build").text


# =================================================================================================
# HTTP: /who text and JSON
# =================================================================================================


def test_who_text_format_with_two_channels(make_server, join):
    base = make_server()
    alice = join(base, "alice", "build")
    bob = join(base, "bob", "build")
    join(base, None, "ops", token=alice["token"])
    erin = join(base, "erin", "ops")
    assert get(base, "/read", alice).status_code == 200  # clear unread so no status line follows
    aid = alice["user"]["id"]

    r = get(base, "/who", alice)

    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/plain")
    assert r.text.strip().splitlines() == [
        f"you: alice ({aid}) in #build, #ops",
        "#build: alice (you), bob (active)",
        "#ops: alice (you), erin (active)",
    ]
    assert bob["user"]["id"] != erin["user"]["id"]


def test_who_text_single_channel_and_channel_filter(make_server, join):
    base = make_server()
    alice = join(base, "alice", "build")
    join(base, "bob", "build")
    join(base, None, "ops", token=alice["token"])
    get(base, "/read", alice)

    one = get(base, "/who", alice, channel="build")

    assert one.text.strip().splitlines()[1:] == ["#build: alice (you), bob (active)"]
    assert "#ops:" not in one.text


def test_who_text_shows_waiting_for_a_user_blocked_in_wait(make_server, join):
    base = make_server()
    alice = join(base, "alice", "build")
    bob = join(base, "bob", "build")
    carol = join(base, "carol", "build")
    get(base, "/read", alice)
    get(base, "/read", carol)  # nothing pending: carol's /wait will really block
    waiter = Waiter(base, carol, timeout=5)

    try:
        text = wait_until(
            lambda: (t := get(base, "/who", alice).text) and "carol (waiting)" in t and t,
            timeout=3,
            what="carol shown as waiting",
        )
        assert text.strip().splitlines() == [
            f"you: alice ({alice['user']['id']}) in #build",
            "#build: alice (you), bob (active), carol (waiting)",
        ]
    finally:
        post(base, "/send", bob, text="@carol release")  # a mention wakes carol's wait
        waiter.result(timeout=7)

    # once the wait has returned she is just active again
    assert "carol (active)" in get(base, "/who", alice).text


def test_who_text_shows_idle_minutes(make_server, join, clock):
    base = make_server(now=clock)
    alice = join(base, "alice", "build")
    dave = join(base, "dave", "build")
    assert dave["user"]["name"] == "dave"
    get(base, "/read", alice)
    clock.advance(12 * 60 + 30)  # presence_timeout defaults to 30 min, so nobody times out

    r = get(base, "/who", alice)

    lines = r.text.strip().splitlines()
    assert lines[0] == f"you: alice ({alice['user']['id']}) in #build"
    assert lines[1] == "#build: alice (you), dave (idle 12m)"


def test_who_json_shape(make_server, join, clock):
    base = make_server(now=clock)
    alice = join(base, "alice", "build")
    dave = join(base, "dave", "build")
    get(base, "/read", alice)
    clock.advance(12 * 60 + 30)

    r = get(base, "/who", alice, format="json")

    assert r.status_code == 200
    data = r.json()
    assert data["user"] == alice["user"]
    assert data["channels"] == ["build"]
    assert data["members"] == {
        "build": [
            {
                "id": alice["user"]["id"],
                "name": "alice",
                "status": "active",
                "idle_minutes": None,
                "you": True,
            },
            {"id": dave["user"]["id"], "name": "dave", "status": "idle", "idle_minutes": 12, "you": False},
        ]
    }
    assert isinstance(data["unread"], dict)
    assert isinstance(data["for_you"], int)


def test_who_json_accept_header_gives_the_same_shape(make_server, join):
    base = make_server()
    alice = join(base, "alice", "build")

    r = httpx.get(
        f"{base}/who", headers={**bearer(alice), "Accept": "application/json"}, timeout=HTTP_TIMEOUT
    )

    member = r.json()["members"]["build"][0]
    assert set(member) == {"id", "name", "status", "idle_minutes", "you"}
    assert member["you"] is True


def test_who_json_reports_waiting_status(make_server, join):
    base = make_server()
    alice = join(base, "alice", "build")
    bob = join(base, "bob", "build")
    get(base, "/read", alice)
    waiter = Waiter(base, bob, timeout=5)

    try:

        def bob_member():
            members = get(base, "/who", alice, format="json").json()["members"]["build"]
            return next(m for m in members if m["name"] == "bob")

        member = wait_until(
            lambda: (m := bob_member())["status"] == "waiting" and m, timeout=3, what="bob waiting"
        )
        assert member["you"] is False
    finally:
        post(base, "/send", alice, text="@bob release")
        waiter.result(timeout=7)


def test_who_shows_online_for_an_sse_connected_user(make_server, join):
    base = make_server(sse_ping_interval=0.2)
    alice = join(base, "alice", "build")
    erin = join(base, "erin", "build")
    get(base, "/read", alice)
    stop = threading.Event()

    def stream() -> None:
        try:
            with httpx.stream(
                "GET",
                f"{base}/events",
                params={"token": erin["token"]},
                timeout=httpx.Timeout(5.0, read=2.0),
            ) as r:
                for _ in r.iter_lines():
                    if stop.is_set():
                        break
        except httpx.HTTPError:
            pass

    thread = threading.Thread(target=stream, daemon=True)
    thread.start()
    try:
        wait_until(
            lambda: "erin (online)" in get(base, "/who", alice).text, timeout=3, what="erin shown as online"
        )
    finally:
        stop.set()
        thread.join(3)


# =================================================================================================
# HTTP: /inbox is the heartbeat
# =================================================================================================


def test_inbox_polling_keeps_a_user_present_past_presence_timeout(fast, heartbeat):
    base, u = fast("alice", "bob")
    heartbeat(base, u["bob"])

    deadline = time.monotonic() + 2.2  # more than twice presence_timeout (1 s)
    calls = 0
    while time.monotonic() < deadline:
        r = get(base, "/inbox", u["alice"])
        assert r.status_code == 200, r.text
        calls += 1
        time.sleep(0.3)

    assert calls >= 6
    history = get(base, "/history", u["bob"], channel="build").text
    assert "timed out" not in history
    assert "alice is back" not in history  # she never went away
    members = get(base, "/who", u["bob"], format="json").json()["members"]["build"]
    assert [m["name"] for m in members] == ["alice", "bob"]
