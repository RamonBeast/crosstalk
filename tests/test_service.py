"""Unit tests for the service layer (PLAN.md §4, §5, §6.3; docs/DECISIONS.md).

Written test-first: they define the behaviour the implementation must satisfy. Pending / inbox / touch /
sweep / presence statuses are covered in test_wait_inbox.py and test_presence.py.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime

import pytest

from agent_chat.service import (
    RESERVED_NAMES,
    ChannelInfo,
    ChatError,
    Event,
    can_see,
    hash_token,
    is_notification,
    normalize_channel,
    parse_mentions,
    validate_name,
)

# --- helpers ---------------------------------------------------------------------------------------


def expect_error(status, fn, *args, **kwargs) -> ChatError:
    """Call ``fn`` and assert it raises ChatError with ``status``; return the error."""
    with pytest.raises(ChatError) as ei:
        fn(*args, **kwargs)
    assert ei.value.status == status, f"expected {status}, got {ei.value!r}"
    return ei.value


def mk(svc, name, channel="build"):
    """Join (token-less) and return (user, token)."""
    r = svc.join(channel, name)
    assert r.token
    return r.user, r.token


def mk_in(svc, name, *channels):
    """New user joined to every channel in ``channels``; returns the User."""
    user, _ = mk(svc, name, channels[0])
    for ch in channels[1:]:
        svc.join(ch, user=user)
    return user


def drain(svc, *users):
    """Read everything pending for ``users`` so later assertions only see new events."""
    for u in users:
        svc.read(u, limit=500)


def msgs(events):
    """Texts of the ``msg`` events, in order."""
    return [e.text for e in events if e.kind == "msg"]


def seqs(events):
    return [e.seq for e in events]


def rows(svc, sql, *args):
    return svc.conn.execute(sql, args).fetchall()


def counts(svc, user):
    return [(c.channel, c.unread, c.for_you) for c in svc.unread_counts(user)]


def ev(**kw) -> Event:
    base = {
        "seq": 1,
        "channel": "build",
        "ts": datetime(2026, 10, 11, 14, 0, tzinfo=UTC),
        "kind": "msg",
        "user_id": 1,
        "user_name": "alice",
        "text": "hi",
    }
    base.update(kw)
    return Event(**base)


# =================================================================================================
# pure functions
# =================================================================================================


def test_hash_token_is_sha256_hex():
    assert hash_token("secret") == hashlib.sha256(b"secret").hexdigest()


def test_hash_token_is_deterministic_and_distinct():
    assert hash_token("abc") == hash_token("abc")
    assert hash_token("abc") != hash_token("abd")
    assert len(hash_token("abc")) == 64


@pytest.mark.parametrize("name", ["alice", "Bob_2", "a", "7up", "x-y_z", "A" * 24, "9", "user-1"])
def test_validate_name_accepts_valid_names(name):
    assert validate_name(name) == name


def test_validate_name_keeps_display_case():
    assert validate_name("AlIcE") == "AlIcE"


@pytest.mark.parametrize("raw", ["  alice", "alice  ", "\talice\n", "  alice  "])
def test_validate_name_strips_surrounding_whitespace(raw):
    assert validate_name(raw) == "alice"


def test_validate_name_rejects_25_chars():
    expect_error(400, validate_name, "a" * 25)


@pytest.mark.parametrize("name", ["al ice", "al!ce", "ålice", "a.b", "a@b", "#alice", "al/ice", "a\nb"])
def test_validate_name_rejects_bad_characters(name):
    expect_error(400, validate_name, name)


@pytest.mark.parametrize("name", ["-alice", "_alice", "-", "_"])
def test_validate_name_rejects_leading_dash_or_underscore(name):
    expect_error(400, validate_name, name)


@pytest.mark.parametrize("name", sorted(RESERVED_NAMES))
def test_validate_name_rejects_reserved_names(name):
    expect_error(400, validate_name, name)


@pytest.mark.parametrize("name", ["ALL", "Everyone", "SyStEm", "Me", "YOU", "Here", "CHANNEL", "Chat"])
def test_validate_name_rejects_reserved_names_in_any_case(name):
    expect_error(400, validate_name, name)


@pytest.mark.parametrize("name", [None, "", "   ", "\n"])
def test_validate_name_rejects_empty_or_none(name):
    expect_error(400, validate_name, name)


def test_validate_name_reserved_word_as_part_of_longer_name_is_fine():
    assert validate_name("all-hands") == "all-hands"
    assert validate_name("me2") == "me2"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("build", "build"),
        ("#build", "build"),
        ("#Build", "build"),
        ("BUILD", "build"),
        ("  #ops  ", "ops"),
        ("a", "a"),
        ("my_chan-1", "my_chan-1"),
        ("a" * 32, "a" * 32),
    ],
)
def test_normalize_channel_strips_hash_and_lowercases(raw, expected):
    assert normalize_channel(raw) == expected


@pytest.mark.parametrize(
    "raw", [None, "", "   ", "#", "*", "#*", "bad name", "-x", "_x", "a" * 33, "##build", "b!d", "é"]
)
def test_normalize_channel_rejects_invalid(raw):
    expect_error(400, normalize_channel, raw)


def test_parse_mentions_documented_example():
    assert parse_mentions("@bob hi @Alice, mail a@b.com; @BOB again") == ["bob", "Alice"]


def test_parse_mentions_keeps_first_appearance_order():
    assert parse_mentions("@zed @amy @mid") == ["zed", "amy", "mid"]


def test_parse_mentions_dedupes_case_insensitively_keeping_first_spelling():
    assert parse_mentions("@Bob @bob @BOB") == ["Bob"]


@pytest.mark.parametrize("text", ["a@b.com", "mail me at john@example.org please", "user@host"])
def test_parse_mentions_ignores_emails(text):
    assert parse_mentions(text) == []


def test_parse_mentions_all_is_returned_like_any_name():
    assert parse_mentions("@all heads up") == ["all"]
    assert parse_mentions("@bob @all") == ["bob", "all"]


def test_parse_mentions_at_start_of_text_and_of_lines():
    assert parse_mentions("@bob") == ["bob"]
    assert parse_mentions("hello\n@bob see this\n@carol too") == ["bob", "carol"]


@pytest.mark.parametrize("text", ["(@bob)", "hi,@bob", "hey: @bob", "ok;@bob", '"@bob"', "[@bob]", "x -@bob"])
def test_parse_mentions_after_punctuation_and_whitespace(text):
    assert parse_mentions(text) == ["bob"]


def test_parse_mentions_stops_at_punctuation_after_name():
    assert parse_mentions("@bob, @carol. @dave!") == ["bob", "carol", "dave"]


def test_parse_mentions_dot_before_at_is_not_a_mention():
    # lookbehind (?<![A-Za-z0-9_@.]) excludes a preceding "."
    assert parse_mentions("x.@bob") == []


@pytest.mark.parametrize("text", ["a@bob", "foo_@bob", "@@bob", "9@bob"])
def test_parse_mentions_requires_non_word_char_before_at(text):
    assert parse_mentions(text) == []


def test_parse_mentions_name_is_capped_at_24_chars():
    assert parse_mentions("@" + "a" * 30) == ["a" * 24]


def test_parse_mentions_name_must_start_with_alnum():
    assert parse_mentions("@_bob @-bob") == []


def test_parse_mentions_empty_and_no_mentions():
    assert parse_mentions("") == []
    assert parse_mentions("no mentions here") == []


# --- can_see (§4.5) --------------------------------------------------------------------------------


def test_can_see_public_event_by_anyone():
    assert can_see(ev(private=False), 99) is True


def test_can_see_private_event_by_sender():
    assert can_see(ev(private=True, user_id=1, targets=frozenset({2})), 1) is True


def test_can_see_private_event_by_target():
    assert can_see(ev(private=True, user_id=1, targets=frozenset({2, 3})), 3) is True


def test_can_see_private_event_hidden_from_third_party():
    assert can_see(ev(private=True, user_id=1, targets=frozenset({2})), 9) is False


def test_can_see_private_event_without_targets_hidden_from_others():
    assert can_see(ev(private=True, user_id=1, targets=frozenset()), 2) is False


def test_can_see_public_event_with_targets_is_visible_to_non_targets():
    assert can_see(ev(private=False, user_id=1, targets=frozenset({2})), 5) is True


# --- is_notification (§4.6) ------------------------------------------------------------------------


def test_is_notification_msg_targeting_user():
    assert is_notification(ev(targets=frozenset({2})), 2) is True


def test_is_notification_msg_targeting_someone_else_is_not():
    assert is_notification(ev(targets=frozenset({3})), 2) is False


def test_is_notification_plain_msg_is_not():
    assert is_notification(ev(), 2) is False


def test_is_notification_to_all_msg_for_others():
    assert is_notification(ev(to_all=True), 2) is True


def test_is_notification_own_msg_never():
    assert is_notification(ev(user_id=2, targets=frozenset({2})), 2) is False
    assert is_notification(ev(user_id=2, to_all=True), 2) is False


def test_is_notification_private_msg_targeting_user():
    assert is_notification(ev(private=True, targets=frozenset({2})), 2) is True


def test_is_notification_private_msg_to_others_is_not():
    assert is_notification(ev(private=True, targets=frozenset({3})), 2) is False


@pytest.mark.parametrize("kind", ["join", "leave", "rename"])
def test_is_notification_system_events_by_others(kind):
    assert is_notification(ev(kind=kind, text=None), 2) is True


@pytest.mark.parametrize("kind", ["join", "leave", "rename"])
def test_is_notification_own_system_events_never(kind):
    assert is_notification(ev(kind=kind, text=None, user_id=2), 2) is False


@pytest.mark.parametrize(("kind", "detail"), [("join", "back"), ("leave", "timeout"), ("rename", "old")])
def test_is_notification_system_events_with_detail(kind, detail):
    assert is_notification(ev(kind=kind, text=None, detail=detail), 2) is True


# =================================================================================================
# identity
# =================================================================================================


@pytest.mark.parametrize("token", [None, ""])
def test_authenticate_missing_token_is_401(service, token):
    err = expect_error(401, service.authenticate, token)
    assert err.message == "missing token"
    assert "POST /join" in (err.hint or "")


def test_authenticate_unknown_token_is_401(service):
    mk(service, "alice")
    err = expect_error(401, service.authenticate, "not-a-real-token")
    assert err.message == "unknown token"
    assert "POST /join" in (err.hint or "")


def test_authenticate_valid_token_returns_user(service):
    user, token = mk(service, "alice")
    assert service.authenticate(token) == user


def test_authenticate_picks_the_right_user(service):
    alice, ta = mk(service, "alice")
    bob, tb = mk(service, "bob")
    assert service.authenticate(ta).id == alice.id
    assert service.authenticate(tb).id == bob.id


def test_token_is_never_stored_in_plaintext(service):
    _, token = mk(service, "alice")
    for row in rows(service, "SELECT * FROM users"):
        assert all(token != v and token not in str(v) for v in tuple(row))
    assert rows(service, "SELECT token_hash FROM users")[0][0] == hash_token(token)


def test_token_format_is_token_urlsafe_18(service):
    _, token = mk(service, "alice")
    assert len(token) == 24
    assert all(c.isalnum() or c in "-_" for c in token)


def test_tokens_are_unique_per_user(service):
    _, t1 = mk(service, "alice")
    _, t2 = mk(service, "bob")
    assert t1 != t2


# =================================================================================================
# join
# =================================================================================================


def test_join_new_user_gets_id_name_token_and_channel(service):
    r = service.join("build", "alice")
    assert isinstance(r.user.id, int)
    assert r.user.name == "alice"
    assert r.token
    assert r.channel == "build"
    assert r.already_active is False
    assert r.note is None


def test_join_creates_channel(service):
    service.join("build", "alice")
    assert service.channels() == [ChannelInfo("build", 1)]


def test_join_normalizes_channel_name(service):
    r = service.join("#Build", "alice")
    assert r.channel == "build"
    assert [c.name for c in service.channels()] == ["build"]


def test_join_returned_token_authenticates_as_the_new_user(service):
    r = service.join("build", "alice")
    assert service.authenticate(r.token) == r.user


def test_join_assigns_distinct_ids(service):
    a, _ = mk(service, "alice")
    b, _ = mk(service, "bob")
    assert a.id != b.id


def test_join_keeps_display_case_and_stores_lowercase_key(service):
    r = service.join("build", "Alice")
    assert r.user.name == "Alice"
    assert rows(service, "SELECT name, name_key FROM users")[0][:2] == ("Alice", "alice")


def test_join_strips_whitespace_around_name(service):
    assert service.join("build", "  alice ").user.name == "alice"


def test_join_history_flag_is_true_on_first_join(service):
    assert service.join("build", "alice").history is True


def test_join_emits_one_join_event(service):
    r = service.join("build", "alice")
    assert len(r.emitted) == 1
    e = r.emitted[0]
    assert (e.kind, e.channel, e.user_id, e.user_name, e.detail) == (
        "join",
        "build",
        r.user.id,
        "alice",
        None,
    )
    assert e.seq > 0


def test_join_event_is_persisted_and_visible_to_others(service):
    alice, _ = mk(service, "alice")
    r = service.join("build", "bob")
    got = service.read(alice).events
    assert seqs(got) == seqs(r.emitted)
    assert got[0].kind == "join"
    assert got[0].user_name == "bob"


def test_join_members_include_caller_with_you_flag(service):
    r = service.join("build", "alice")
    assert [(m.user, m.you) for m in r.members] == [(r.user, True)]


def test_join_members_list_other_active_members_and_only_caller_is_you(service):
    alice, _ = mk(service, "alice")
    r = service.join("build", "bob")
    by_name = {m.user.name: m for m in r.members}
    assert set(by_name) == {"alice", "bob"}
    assert by_name["bob"].you is True
    assert by_name["alice"].you is False
    assert by_name["alice"].user == alice


def test_join_members_sorted_by_name_case_insensitively(service):
    mk(service, "zed")
    mk(service, "bob")
    r = service.join("build", "Alice")
    assert [m.user.name for m in r.members] == ["Alice", "bob", "zed"]


def test_join_members_exclude_users_who_left(service):
    alice, _ = mk(service, "alice")
    service.leave(alice, "build")
    r = service.join("build", "bob")
    assert [m.user.name for m in r.members] == ["bob"]


def test_join_history_returns_last_n_visible_messages(make_service):
    svc = make_service(history_on_join=3)
    alice, _ = mk(svc, "alice")
    for i in range(1, 6):
        svc.send(alice, f"m{i}")
    r = svc.join("build", "bob")
    assert r.history is True
    assert msgs(r.messages) == ["m3", "m4", "m5"]
    assert seqs(r.messages) == sorted(seqs(r.messages))


def test_join_history_excludes_the_callers_own_join_event(make_service):
    svc = make_service(history_on_join=3)
    alice, _ = mk(svc, "alice")
    svc.send(alice, "m1")
    r = svc.join("build", "bob")
    assert r.emitted[0].seq not in seqs(r.messages)
    assert not any(e.kind == "join" and e.user_id == r.user.id for e in r.messages)


def test_join_history_has_no_more_remaining(make_service):
    svc = make_service(history_on_join=3)
    alice, _ = mk(svc, "alice")
    for i in range(5):
        svc.send(alice, f"m{i}")
    assert svc.join("build", "bob").more == 0


def test_join_history_excludes_other_peoples_private_messages(service):
    alice, _ = mk(service, "alice")
    mk(service, "bob")
    service.send(alice, "public one")
    service.send(alice, "@bob top secret", private=True)
    r = service.join("build", "carol")
    assert msgs(r.messages) == ["public one"]


def test_join_history_does_not_move_other_users_cursors(service):
    alice, _ = mk(service, "alice")
    service.send(alice, "m1")
    bob, _ = mk(service, "bob")
    service.send(alice, "m2")
    assert msgs(service.read(bob).events) == ["m2"]


def test_join_first_join_cursors_start_at_channel_max_seq(service):
    alice, _ = mk(service, "alice")
    service.send(alice, "before 1")
    service.send(alice, "before 2")
    carol, _ = mk(service, "carol")
    assert service.read(carol).events == []
    service.send(alice, "after")
    assert msgs(service.read(carol).events) == ["after"]


def test_join_first_join_leaves_no_unread(service):
    alice, _ = mk(service, "alice")
    service.send(alice, "before")
    carol, _ = mk(service, "carol")
    assert service.unread_counts(carol) == []


def test_join_idempotent_rejoin_emits_no_event_and_is_marked_already_active(service):
    alice, _ = mk(service, "alice")
    r = service.join("build", user=alice)
    assert r.already_active is True
    assert r.emitted == []
    assert r.token is None
    assert r.user == alice
    joins = rows(service, "SELECT COUNT(*) FROM events WHERE kind='join' AND user_id=?", alice.id)
    assert joins[0][0] == 1


def test_join_idempotent_rejoin_returns_catchup_not_history(service):
    alice, _ = mk(service, "alice")
    bob, _ = mk(service, "bob")
    drain(service, alice)
    service.send(bob, "hello alice")
    r = service.join("build", user=alice)
    assert r.history is False
    assert msgs(r.messages) == ["hello alice"]
    assert service.read(alice).events == []  # catch-up advanced the cursors


def test_join_idempotent_rejoin_catchup_is_limited_with_more(make_service):
    svc = make_service(catchup_limit=2)
    alice, _ = mk(svc, "alice")
    bob, _ = mk(svc, "bob")
    drain(svc, alice)
    for i in range(1, 6):
        svc.send(bob, f"m{i}")
    r = svc.join("build", user=alice)
    assert msgs(r.messages) == ["m1", "m2"]
    assert r.more == 3
    assert msgs(svc.read(alice).events) == ["m3", "m4", "m5"]


def test_join_idempotent_rejoin_with_no_news_has_empty_messages(service):
    alice, _ = mk(service, "alice")
    assert service.join("build", user=alice).messages == []


def test_join_token_holder_joins_second_channel(service):
    alice, _ = mk(service, "alice")
    r = service.join("ops", user=alice)
    assert r.user == alice
    assert r.channel == "ops"
    assert r.token is None
    assert r.already_active is False
    assert r.history is True
    assert [e.kind for e in r.emitted] == ["join"]
    assert r.emitted[0].channel == "ops"
    assert service.channels() == [ChannelInfo("build", 1), ChannelInfo("ops", 1)]


def test_join_token_holder_second_channel_keeps_first_membership(service):
    alice, _ = mk(service, "alice")
    service.join("ops", user=alice)
    assert service.who(alice).channels == ["build", "ops"]


def test_join_token_holder_with_different_name_gets_note(service):
    alice, _ = mk(service, "alice")
    r = service.join("ops", "carol", user=alice)
    assert r.user.name == "alice"
    assert r.note == "you are alice; use POST /name to rename"
    assert rows(service, "SELECT COUNT(*) FROM users")[0][0] == 1


def test_join_token_holder_with_same_name_has_no_note(service):
    alice, _ = mk(service, "alice")
    assert service.join("ops", "alice", user=alice).note is None


def test_join_token_holder_with_same_name_other_case_has_no_note(service):
    alice, _ = mk(service, "alice")
    assert service.join("ops", "ALICE", user=alice).note is None


def test_join_token_holder_with_different_name_on_idempotent_join_has_note(service):
    alice, _ = mk(service, "alice")
    r = service.join("build", "other", user=alice)
    assert r.already_active is True
    assert r.note == "you are alice; use POST /name to rename"


@pytest.mark.parametrize("taken", ["alice", "ALICE", "Alice", "aLiCe"])
def test_join_name_taken_by_active_user_is_409(service, taken):
    mk(service, "alice")
    expect_error(409, service.join, "build", taken)


def test_join_name_taken_error_message_and_hint(service):
    mk(service, "alice")
    err = expect_error(409, service.join, "build", "alice")
    assert err.message == 'name "alice" is in use'
    assert err.hint == 'pick another, e.g. "alice-2"'


def test_join_name_taken_by_user_active_in_another_channel_is_409(service):
    mk(service, "alice", "build")
    expect_error(409, service.join, "ops", "alice")


def test_join_name_taken_does_not_create_a_user(service):
    mk(service, "alice")
    expect_error(409, service.join, "build", "alice")
    assert rows(service, "SELECT COUNT(*) FROM users")[0][0] == 1


def test_join_name_reclaim_after_owner_left_all_channels(service):
    alice, old_token = mk(service, "alice")
    service.leave(alice, "*")
    r = service.join("build", "alice")
    assert r.user.id == alice.id
    assert r.token
    assert r.token != old_token
    assert service.authenticate(r.token).id == alice.id
    assert r.history is True
    assert [e.kind for e in r.emitted] == ["join"]


def test_join_name_reclaim_invalidates_old_token(service):
    alice, old_token = mk(service, "alice")
    service.leave(alice, "*")
    service.join("build", "alice")
    err = expect_error(401, service.authenticate, old_token)
    assert err.message == "unknown token"


def test_join_name_reclaim_is_case_insensitive(service):
    alice, _ = mk(service, "alice")
    service.leave(alice, "*")
    r = service.join("ops", "ALICE")
    assert r.user.id == alice.id
    assert rows(service, "SELECT COUNT(*) FROM users")[0][0] == 1


def test_join_name_reclaim_stores_only_the_new_token_hash(service):
    alice, old_token = mk(service, "alice")
    service.leave(alice, "*")
    r = service.join("build", "alice")
    hashes = [row[0] for row in rows(service, "SELECT token_hash FROM users")]
    assert hashes == [hash_token(r.token)]
    assert hash_token(old_token) not in hashes


def test_join_name_reclaim_blocked_when_owner_active_in_another_channel(service):
    alice = mk_in(service, "alice", "build", "ops")
    service.leave(alice, "build")
    expect_error(409, service.join, "build", "alice")


def test_join_name_reclaim_blocked_when_owner_is_waiting(service):
    alice, token = mk(service, "alice")
    service.leave(alice, "*")
    service.presence.waiting[alice.id] += 1
    err = expect_error(409, service.join, "build", "alice")
    assert err.message == 'name "alice" is in use'
    assert service.authenticate(token).id == alice.id  # old token untouched


def test_join_name_reclaim_blocked_when_owner_has_sse_connection(service):
    alice, token = mk(service, "alice")
    service.leave(alice, "*")
    service.presence.sse[alice.id] += 1
    expect_error(409, service.join, "build", "alice")
    assert service.authenticate(token).id == alice.id


def test_join_key_required_when_configured(make_service):
    svc = make_service(join_key="k")
    err = expect_error(403, svc.join, "build", "alice")
    assert err.message == "join key required"
    assert err.hint == "add key=<key>"


def test_join_wrong_key_is_403(make_service):
    svc = make_service(join_key="k")
    err = expect_error(403, svc.join, "build", "alice", key="nope")
    assert err.message == "join key required"


def test_join_correct_key_succeeds(make_service):
    svc = make_service(join_key="k")
    r = svc.join("build", "alice", key="k")
    assert r.token
    assert svc.authenticate(r.token) == r.user


def test_join_key_failure_creates_nothing(make_service):
    svc = make_service(join_key="k")
    expect_error(403, svc.join, "build", "alice")
    assert rows(svc, "SELECT COUNT(*) FROM users")[0][0] == 0
    assert svc.join("build", "alice", key="k").user.name == "alice"  # name not burnt


def test_join_token_holder_joins_other_channel_without_key(make_service):
    svc = make_service(join_key="k")
    r = svc.join("build", "alice", key="k")
    r2 = svc.join("ops", user=r.user)
    assert r2.channel == "ops"


@pytest.mark.parametrize("channel", [None, "", "bad name", "*", "-x", "a" * 33])
def test_join_invalid_channel_is_400(service, channel):
    expect_error(400, service.join, channel, "alice")


@pytest.mark.parametrize("name", [None, "", "all", "bad name", "-a", "a" * 25, "System"])
def test_join_invalid_name_is_400(service, name):
    expect_error(400, service.join, "build", name)


def test_join_invalid_input_creates_no_user_or_channel(service):
    # ASSUMPTION: a rejected join must be atomic (no half-created user/channel).
    expect_error(400, service.join, "bad name", "alice")
    expect_error(400, service.join, "build", "all")
    assert rows(service, "SELECT COUNT(*) FROM users")[0][0] == 0
    assert rows(service, "SELECT COUNT(*) FROM channels")[0][0] == 0


def test_join_token_holder_without_channel_is_400(service):
    alice, _ = mk(service, "alice")
    expect_error(400, service.join, None, user=alice)
    expect_error(400, service.join, "bad name", user=alice)


def test_join_rejoin_after_explicit_leave_resets_cursors(service):
    alice, _ = mk(service, "alice")
    bob, _ = mk(service, "bob")
    drain(service, alice)
    service.send(bob, "unread before leaving")
    service.leave(alice, "build")
    service.send(bob, "while away 1")
    service.send(bob, "while away 2")
    r = service.join("build", user=alice)
    assert r.history is True
    assert r.already_active is False
    assert r.token is None
    assert [e.kind for e in r.emitted] == ["join"]
    assert msgs(r.messages)[-2:] == ["while away 1", "while away 2"]
    assert service.read(alice).events == []
    service.send(bob, "after rejoin")
    assert msgs(service.read(alice).events) == ["after rejoin"]


def test_join_rejoin_after_explicit_leave_shows_history_of_last_n(make_service):
    svc = make_service(history_on_join=2)
    alice, _ = mk(svc, "alice")
    bob, _ = mk(svc, "bob")
    svc.leave(alice, "build")
    for i in range(1, 5):
        svc.send(bob, f"m{i}")
    r = svc.join("build", user=alice)
    assert msgs(r.messages) == ["m3", "m4"]


def test_join_activates_membership_state(service):
    alice, _ = mk(service, "alice")
    service.leave(alice, "build")
    service.join("build", user=alice)
    assert rows(service, "SELECT state FROM memberships WHERE user_id=?", alice.id) == [("active",)]


# =================================================================================================
# send
# =================================================================================================


@pytest.mark.parametrize("text", ["", "   ", "\n", "\t \n", None])
def test_send_empty_or_blank_text_is_400(service, text):
    alice, _ = mk(service, "alice")
    expect_error(400, service.send, alice, text)
    assert rows(service, "SELECT COUNT(*) FROM events WHERE kind='msg'")[0][0] == 0


def test_send_over_max_message_is_413(make_service):
    svc = make_service(max_message=10)
    alice, _ = mk(svc, "alice")
    err = expect_error(413, svc.send, alice, "x" * 11)
    assert err.message == "message too long (11 > 10 chars)"
    assert err.hint == "post a file path instead"
    assert rows(svc, "SELECT COUNT(*) FROM events WHERE kind='msg'")[0][0] == 0


def test_send_exactly_max_message_is_ok(make_service):
    svc = make_service(max_message=10)
    alice, _ = mk(svc, "alice")
    assert svc.send(alice, "x" * 10).event.text == "x" * 10


def test_send_blank_text_longer_than_limit_is_400_not_413(make_service):
    # ASSUMPTION: the emptiness check runs before the length check (docstring "Checks in order").
    svc = make_service(max_message=10)
    alice, _ = mk(svc, "alice")
    expect_error(400, svc.send, alice, " " * 20)


def test_send_length_is_checked_before_channel_resolution(make_service):
    # ASSUMPTION: per the "Checks in order" docstring, 413 wins over an ambiguous channel (400).
    svc = make_service(max_message=10)
    alice = mk_in(svc, "alice", "build", "ops")
    expect_error(413, svc.send, alice, "x" * 11)


def test_send_creates_msg_event_with_sender_details(service, clock):
    alice, _ = mk(service, "alice")
    clock.advance(0.5)
    r = service.send(alice, "hello world")
    e = r.event
    assert (e.kind, e.channel, e.user_id, e.user_name, e.text) == (
        "msg",
        "build",
        alice.id,
        "alice",
        "hello world",
    )
    assert e.detail is None
    assert e.to_all is False
    assert e.private is False
    assert e.targets == frozenset()
    assert e.ts == clock()
    assert r.channel == "build"


def test_send_seq_is_monotonic(service):
    alice, _ = mk(service, "alice")
    a = service.send(alice, "one").event.seq
    b = service.send(alice, "two").event.seq
    assert b > a


def test_send_reports_event_in_emitted(service):
    alice, _ = mk(service, "alice")
    r = service.send(alice, "hi")
    assert seqs(r.emitted) == [r.event.seq]


def test_send_defaults_to_the_single_channel(service):
    alice, _ = mk(service, "alice", "ops")
    assert service.send(alice, "hi").channel == "ops"


def test_send_with_two_channels_and_no_channel_is_400(service):
    alice = mk_in(service, "alice", "build", "ops")
    err = expect_error(400, service.send, alice, "hi")
    assert err.message == "you are in #build, #ops"
    assert err.hint == "add channel=<name>"


def test_send_with_no_channels_and_no_channel_is_400(service):
    alice, _ = mk(service, "alice")
    service.leave(alice, "*")
    expect_error(400, service.send, alice, "hi")


def test_send_with_explicit_channel_among_several(service):
    alice = mk_in(service, "alice", "build", "ops")
    r = service.send(alice, "hi", channel="ops")
    assert r.channel == "ops"
    assert r.event.channel == "ops"


def test_send_channel_arg_accepts_hash_and_uppercase(service):
    alice = mk_in(service, "alice", "build", "ops")
    assert service.send(alice, "hi", channel="#OPS").channel == "ops"


def test_send_to_channel_not_a_member_of_is_403(service):
    alice, _ = mk(service, "alice")
    mk(service, "bob", "ops")
    err = expect_error(403, service.send, alice, "hi", channel="ops")
    assert err.message == "you are not in #ops"
    assert err.hint == "POST /join -d channel=ops first"


def test_send_to_nonexistent_channel_is_403(service):
    alice, _ = mk(service, "alice")
    expect_error(403, service.send, alice, "hi", channel="nowhere")


def test_send_to_channel_left_is_403(service):
    alice = mk_in(service, "alice", "build", "ops")
    service.leave(alice, "ops")
    expect_error(403, service.send, alice, "hi", channel="ops")


def test_send_to_invalid_channel_name_is_400(service):
    alice, _ = mk(service, "alice")
    expect_error(400, service.send, alice, "hi", channel="bad name")


def test_send_after_leaving_the_only_channel_with_explicit_channel_is_403(service):
    alice, _ = mk(service, "alice")
    service.leave(alice, "build")
    expect_error(403, service.send, alice, "hi", channel="build")


def test_send_mention_targets_member_case_insensitively(service):
    alice, _ = mk(service, "alice")
    bob, _ = mk(service, "Bob")
    # ASSUMPTION: Event.mentions holds the targets' display names (DECISIONS: "names of the target users").
    r = service.send(alice, "hey @bOB look")
    assert r.event.targets == frozenset({bob.id})
    assert r.event.mentions == ("Bob",)
    assert r.unknown_mentions == []


def test_send_multiple_mentions_become_targets(service):
    alice, _ = mk(service, "alice")
    bob, _ = mk(service, "bob")
    carol, _ = mk(service, "carol")
    r = service.send(alice, "@bob @carol @Bob please")
    assert r.event.targets == frozenset({bob.id, carol.id})
    assert sorted(r.event.mentions) == ["bob", "carol"]


def test_send_unknown_mention_still_sends_and_is_reported(service):
    alice, _ = mk(service, "alice")
    mk(service, "bob")
    r = service.send(alice, "@bobb hello")
    assert r.unknown_mentions == ["bobb"]
    assert r.event.targets == frozenset()
    assert sorted(m.lower() for m in r.members) == ["alice", "bob"]
    assert rows(service, "SELECT COUNT(*) FROM events WHERE kind='msg'")[0][0] == 1


def test_send_unknown_mentions_are_deduplicated(service):
    alice, _ = mk(service, "alice")
    r = service.send(alice, "@ghost and @Ghost and @phantom")
    assert r.unknown_mentions == ["ghost", "phantom"]


def test_send_mention_of_user_in_another_channel_only_is_unknown(service):
    alice, _ = mk(service, "alice")
    mk(service, "carol", "ops")
    r = service.send(alice, "@carol are you there?")
    assert r.unknown_mentions == ["carol"]
    assert r.event.targets == frozenset()


def test_send_mention_of_member_who_left_is_unknown(service):
    alice, _ = mk(service, "alice")
    bob, _ = mk(service, "bob")
    service.leave(bob, "build")
    r = service.send(alice, "@bob where did you go")
    assert r.unknown_mentions == ["bob"]
    assert r.event.targets == frozenset()


def test_send_mixed_known_and_unknown_mentions(service):
    alice, _ = mk(service, "alice")
    bob, _ = mk(service, "bob")
    r = service.send(alice, "@bob @nobody")
    assert r.event.targets == frozenset({bob.id})
    assert r.unknown_mentions == ["nobody"]


def test_send_email_address_is_not_a_mention(service):
    alice, _ = mk(service, "alice")
    mk(service, "bob")
    r = service.send(alice, "write to a@bob.com")
    assert r.event.targets == frozenset()
    assert r.unknown_mentions == []


def test_send_no_mentions_means_no_unknowns(service):
    alice, _ = mk(service, "alice")
    r = service.send(alice, "just talking")
    assert r.unknown_mentions == []


def test_send_at_all_sets_to_all_and_is_not_unknown(service):
    alice, _ = mk(service, "alice")
    mk(service, "bob")
    r = service.send(alice, "@all standup now")
    assert r.event.to_all is True
    assert r.unknown_mentions == []


def test_send_at_all_is_case_insensitive(service):
    alice, _ = mk(service, "alice")
    mk(service, "bob")
    assert service.send(alice, "@ALL hi").event.to_all is True


def test_send_without_at_all_is_not_to_all(service):
    alice, _ = mk(service, "alice")
    assert service.send(alice, "everyone hi").event.to_all is False


def test_send_at_all_notifies_others_but_not_sender(service):
    alice, _ = mk(service, "alice")
    bob, _ = mk(service, "bob")
    drain(service, alice, bob)
    service.send(alice, "@all hello")
    got = service.read(bob).events
    assert [(e.text, e.for_you) for e in got] == [("@all hello", True)]
    assert service.read(alice).events == []


def test_send_members_lists_active_member_names(service):
    alice, _ = mk(service, "alice")
    bob, _ = mk(service, "bob")
    mk(service, "carol")
    service.leave(bob, "build")
    r = service.send(alice, "hi")
    assert sorted(r.members) == ["alice", "carol"]


def test_send_private_without_mention_is_400(service):
    alice, _ = mk(service, "alice")
    mk(service, "bob")
    err = expect_error(400, service.send, alice, "no mention here", private=True)
    assert err.message == "private messages need at least one @name of a channel member"
    assert rows(service, "SELECT COUNT(*) FROM events WHERE kind='msg'")[0][0] == 0


def test_send_private_with_only_unknown_mention_is_400(service):
    alice, _ = mk(service, "alice")
    mk(service, "bob")
    expect_error(400, service.send, alice, "@ghost psst", private=True)


def test_send_private_to_user_of_another_channel_is_400(service):
    alice, _ = mk(service, "alice")
    mk(service, "carol", "ops")
    expect_error(400, service.send, alice, "@carol psst", private=True)


def test_send_private_with_at_all_is_400(service):
    alice, _ = mk(service, "alice")
    mk(service, "bob")
    expect_error(400, service.send, alice, "@all psst", private=True)
    expect_error(400, service.send, alice, "@all @bob psst", private=True)
    assert rows(service, "SELECT COUNT(*) FROM events WHERE kind='msg'")[0][0] == 0


def test_send_private_with_valid_mention_sets_private_and_targets(service):
    alice, _ = mk(service, "alice")
    bob, _ = mk(service, "bob")
    r = service.send(alice, "@bob psst", private=True)
    assert r.event.private is True
    assert r.event.targets == frozenset({bob.id})
    assert r.event.to_all is False


def test_send_private_with_one_valid_and_one_unknown_mention_is_sent(service):
    alice, _ = mk(service, "alice")
    bob, _ = mk(service, "bob")
    r = service.send(alice, "@bob @ghost psst", private=True)
    assert r.event.targets == frozenset({bob.id})
    assert r.unknown_mentions == ["ghost"]


def test_send_private_invisible_to_third_member_in_read(service):
    alice, _ = mk(service, "alice")
    bob, _ = mk(service, "bob")
    carol, _ = mk(service, "carol")
    drain(service, alice, bob, carol)
    service.send(alice, "@bob secret", private=True)
    assert msgs(service.read(carol).events) == []


def test_send_private_invisible_to_third_member_in_history(service):
    alice, _ = mk(service, "alice")
    _bob, _ = mk(service, "bob")
    carol, _ = mk(service, "carol")
    service.send(alice, "public")
    service.send(alice, "@bob secret", private=True)
    assert msgs(service.history(carol).events) == ["public"]


def test_send_private_invisible_to_third_member_in_inbox_and_counts(service):
    alice, _ = mk(service, "alice")
    _bob, _ = mk(service, "bob")
    carol, _ = mk(service, "carol")
    service.send(alice, "@bob secret", private=True)
    inbox = service.inbox(carol)
    assert inbox.notifications == []
    assert inbox.unread == {}
    assert service.unread_counts(carol) == []


def test_send_private_not_in_third_members_catchup(service):
    alice, _ = mk(service, "alice")
    _bob, _ = mk(service, "bob")
    carol, _ = mk(service, "carol")
    service.send(alice, "@bob secret", private=True)
    service.send(alice, "public")
    r = service.send(carol, "carol here")
    assert msgs(r.catchup.events) == ["public"]


def test_send_private_visible_to_target_in_read_and_is_for_them(service):
    alice, _ = mk(service, "alice")
    bob, _ = mk(service, "bob")
    drain(service, alice, bob)
    service.send(alice, "@bob secret", private=True)
    got = service.read(bob).events
    assert [(e.text, e.private, e.for_you) for e in got] == [("@bob secret", True, True)]


def test_send_private_visible_to_target_in_history_and_inbox(service):
    alice, _ = mk(service, "alice")
    bob, _ = mk(service, "bob")
    drain(service, alice, bob)
    service.send(alice, "@bob secret", private=True)
    assert msgs(service.history(bob).events) == ["@bob secret"]
    assert msgs(service.inbox(bob).notifications) == ["@bob secret"]


def test_send_private_visible_to_sender_in_history(service):
    alice, _ = mk(service, "alice")
    mk(service, "bob")
    service.send(alice, "@bob secret", private=True)
    assert msgs(service.history(alice).events) == ["@bob secret"]


def test_send_private_with_two_targets_visible_to_both_but_not_others(service):
    alice, _ = mk(service, "alice")
    bob, _ = mk(service, "bob")
    carol, _ = mk(service, "carol")
    dave, _ = mk(service, "dave")
    drain(service, alice, bob, carol, dave)
    service.send(alice, "@bob @carol secret", private=True)
    assert msgs(service.read(bob).events) == ["@bob @carol secret"]
    assert msgs(service.read(carol).events) == ["@bob @carol secret"]
    assert msgs(service.read(dave).events) == []


def test_send_public_mention_is_visible_to_everyone(service):
    alice, _ = mk(service, "alice")
    bob, _ = mk(service, "bob")
    carol, _ = mk(service, "carol")
    drain(service, alice, bob, carol)
    service.send(alice, "@bob public ping")
    assert msgs(service.read(carol).events) == ["@bob public ping"]
    assert [(e.text, e.for_you) for e in service.read(bob).events] == [("@bob public ping", True)]


def test_send_catchup_returns_other_users_unread_and_excludes_sent_message(service):
    alice, _ = mk(service, "alice")
    bob, _ = mk(service, "bob")
    drain(service, alice, bob)
    service.send(bob, "b1")
    service.send(bob, "b2")
    r = service.send(alice, "a1")
    assert msgs(r.catchup.events) == ["b1", "b2"]
    assert r.event.seq not in seqs(r.catchup.events)
    assert r.catchup.more == 0


def test_send_catchup_includes_system_events(service):
    alice, _ = mk(service, "alice")
    service.join("build", "bob")
    r = service.send(alice, "welcome")
    assert [(e.kind, e.user_name) for e in r.catchup.events] == [("join", "bob")]


def test_send_catchup_advances_cursors(service):
    alice, _ = mk(service, "alice")
    bob, _ = mk(service, "bob")
    drain(service, alice, bob)
    service.send(bob, "b1")
    service.send(alice, "a1")
    assert service.read(alice).events == []
    assert service.unread_counts(alice) == []


def test_send_catchup_empty_when_nothing_unread(service):
    alice, _ = mk(service, "alice")
    assert service.send(alice, "solo").catchup.events == []


def test_send_catchup_never_contains_senders_own_events(service):
    alice, _ = mk(service, "alice")
    service.send(alice, "mine 1")
    r = service.send(alice, "mine 2")
    assert r.catchup.events == []


def test_send_catchup_includes_unread_of_the_channel_sent_to(service):
    # ASSUMPTION: the spec does not say whether catch-up spans all of the sender's channels or only the
    # one sent to; it must at least include the target channel, and must not lose other-channel events
    # (they are either in the catch-up or still unread afterwards).
    alice = mk_in(service, "alice", "build", "ops")
    bob = mk_in(service, "bob", "build", "ops")
    drain(service, alice, bob)
    service.send(bob, "in build", channel="build")
    service.send(bob, "in ops", channel="ops")
    r = service.send(alice, "reply", channel="build")
    assert "in build" in msgs(r.catchup.events)
    leftover = msgs(service.read(alice).events)
    assert sorted(msgs(r.catchup.events) + leftover) == ["in build", "in ops"]


def test_send_truncated_catchup_does_not_skip_events(make_service):
    svc = make_service(catchup_limit=2)
    alice, _ = mk(svc, "alice")
    bob, _ = mk(svc, "bob")
    drain(svc, alice, bob)
    for i in range(1, 6):
        svc.send(bob, f"u{i}")
    r = svc.send(alice, "mine")
    assert msgs(r.catchup.events) == ["u1", "u2"]
    assert r.catchup.more == 3
    follow = svc.read(alice)
    assert msgs(follow.events) == ["u3", "u4", "u5"]
    assert follow.more == 0


def test_send_truncated_catchup_can_be_drained_across_several_sends(make_service):
    svc = make_service(catchup_limit=2)
    alice, _ = mk(svc, "alice")
    bob, _ = mk(svc, "bob")
    drain(svc, alice, bob)
    for i in range(1, 6):
        svc.send(bob, f"u{i}")
    got = []
    for i in range(3):
        got += msgs(svc.send(alice, f"mine {i}").catchup.events)
    assert got == ["u1", "u2", "u3", "u4", "u5"]


def test_send_does_not_notify_sender_of_own_message(service):
    alice, _ = mk(service, "alice")
    mk(service, "bob")
    service.send(alice, "@bob hi")
    assert service.unread_counts(alice) == []
    assert service.inbox(alice).notifications == []


# =================================================================================================
# read
# =================================================================================================


def test_read_returns_unread_oldest_first_excluding_own_events(service):
    alice, _ = mk(service, "alice")
    bob, _ = mk(service, "bob")
    drain(service, alice, bob)
    service.send(alice, "a1")
    service.send(bob, "b1")
    service.send(bob, "b2")
    r = service.read(alice)
    assert msgs(r.events) == ["b1", "b2"]
    assert seqs(r.events) == sorted(seqs(r.events))
    assert all(e.user_id != alice.id for e in r.events)
    assert r.more == 0


def test_read_advances_cursors_so_second_read_is_empty(service):
    alice, _ = mk(service, "alice")
    bob, _ = mk(service, "bob")
    drain(service, alice)
    service.send(bob, "b1")
    assert msgs(service.read(alice).events) == ["b1"]
    again = service.read(alice)
    assert again.events == []
    assert again.more == 0


def test_read_only_returns_new_events_after_previous_read(service):
    alice, _ = mk(service, "alice")
    bob, _ = mk(service, "bob")
    drain(service, alice)
    service.send(bob, "b1")
    service.read(alice)
    service.send(bob, "b2")
    assert msgs(service.read(alice).events) == ["b2"]


def test_read_includes_join_and_leave_events_marked_for_you(service):
    alice, _ = mk(service, "alice")
    bob, _ = mk(service, "bob")
    mk(service, "carol")
    service.leave(bob, "build")
    got = service.read(alice).events
    assert [(e.kind, e.user_name, e.for_you) for e in got] == [
        ("join", "bob", True),
        ("join", "carol", True),
        ("leave", "bob", True),
    ]


def test_read_marks_mentions_as_for_you_and_plain_messages_as_not(service):
    alice, _ = mk(service, "alice")
    bob, _ = mk(service, "bob")
    drain(service, alice, bob)
    service.send(bob, "plain")
    service.send(bob, "@alice mention")
    got = service.read(alice).events
    assert [(e.text, e.for_you) for e in got] == [("plain", False), ("@alice mention", True)]


def test_read_limit_and_more(service):
    alice, _ = mk(service, "alice")
    bob, _ = mk(service, "bob")
    drain(service, alice, bob)
    for i in range(1, 6):
        service.send(bob, f"m{i}")
    first = service.read(alice, limit=2)
    assert msgs(first.events) == ["m1", "m2"]
    assert first.more == 3
    second = service.read(alice, limit=2)
    assert msgs(second.events) == ["m3", "m4"]
    assert second.more == 1
    third = service.read(alice)
    assert msgs(third.events) == ["m5"]
    assert third.more == 0


def test_read_default_limit_is_100(service):
    alice, _ = mk(service, "alice")
    bob, _ = mk(service, "bob")
    drain(service, alice, bob)
    for i in range(105):
        service.send(bob, f"m{i}")
    r = service.read(alice)
    assert len(r.events) == 100
    assert r.more == 5


@pytest.mark.parametrize("limit", [0, -5])
def test_read_limit_below_one_is_clamped_to_one(service, limit):
    alice, _ = mk(service, "alice")
    bob, _ = mk(service, "bob")
    drain(service, alice, bob)
    for i in range(3):
        service.send(bob, f"m{i}")
    r = service.read(alice, limit=limit)
    assert msgs(r.events) == ["m0"]
    assert r.more == 2


def test_read_limit_above_500_is_clamped_to_500(service):
    alice, _ = mk(service, "alice")
    bob, _ = mk(service, "bob")
    drain(service, alice, bob)
    for i in range(505):
        service.send(bob, f"m{i}")
    r = service.read(alice, limit=1000)
    assert len(r.events) == 500
    assert r.more == 5


def test_read_partial_read_does_not_skip_remaining_events(service):
    alice, _ = mk(service, "alice")
    bob, _ = mk(service, "bob")
    drain(service, alice, bob)
    for i in range(1, 4):
        service.send(bob, f"m{i}")
    service.read(alice, limit=1)
    assert msgs(service.read(alice).events) == ["m2", "m3"]


def test_read_without_channel_spans_all_channels(service):
    alice = mk_in(service, "alice", "build", "ops")
    bob = mk_in(service, "bob", "build", "ops")
    drain(service, alice, bob)
    service.send(bob, "b-build", channel="build")
    service.send(bob, "b-ops", channel="ops")
    got = service.read(alice).events
    assert [(e.channel, e.text) for e in got] == [("build", "b-build"), ("ops", "b-ops")]


def test_read_with_channel_returns_only_that_channel(service):
    alice = mk_in(service, "alice", "build", "ops")
    bob = mk_in(service, "bob", "build", "ops")
    drain(service, alice, bob)
    service.send(bob, "b-build", channel="build")
    service.send(bob, "b-ops", channel="ops")
    assert msgs(service.read(alice, channel="ops").events) == ["b-ops"]
    # the other channel's cursor was left alone
    assert msgs(service.read(alice).events) == ["b-build"]


def test_read_channel_arg_accepts_hash_and_case(service):
    alice = mk_in(service, "alice", "build", "ops")
    bob = mk_in(service, "bob", "build", "ops")
    drain(service, alice, bob)
    service.send(bob, "b-ops", channel="ops")
    assert msgs(service.read(alice, channel="#OPS").events) == ["b-ops"]


def test_read_channel_not_a_member_of_is_403(service):
    alice, _ = mk(service, "alice")
    mk(service, "bob", "ops")
    err = expect_error(403, service.read, alice, channel="ops")
    assert err.message == "you are not in #ops"
    assert err.hint == "POST /join -d channel=ops first"


def test_read_channel_after_leaving_is_403(service):
    alice, _ = mk(service, "alice")
    service.leave(alice, "build")
    expect_error(403, service.read, alice, channel="build")


def test_read_limit_applies_across_channels(service):
    alice = mk_in(service, "alice", "build", "ops")
    bob = mk_in(service, "bob", "build", "ops")
    drain(service, alice, bob)
    service.send(bob, "1", channel="build")
    service.send(bob, "2", channel="ops")
    service.send(bob, "3", channel="build")
    r = service.read(alice, limit=2)
    assert msgs(r.events) == ["1", "2"]
    assert r.more == 1
    assert msgs(service.read(alice).events) == ["3"]


def test_read_does_not_return_messages_from_before_joining(service):
    alice, _ = mk(service, "alice")
    service.send(alice, "old")
    bob, _ = mk(service, "bob")
    assert service.read(bob).events == []


def test_read_shows_public_history_via_history_but_not_via_read(service):
    alice, _ = mk(service, "alice")
    service.send(alice, "old public")
    bob, _ = mk(service, "bob")
    assert "old public" in msgs(service.history(bob).events)
    assert service.read(bob).events == []


def test_read_with_no_unread_returns_empty_result(service):
    alice, _ = mk(service, "alice")
    r = service.read(alice)
    assert r.events == []
    assert r.more == 0


# =================================================================================================
# history
# =================================================================================================


def test_history_includes_own_events(service):
    alice, _ = mk(service, "alice")
    bob, _ = mk(service, "bob")
    service.send(alice, "a1")
    service.send(bob, "b1")
    got = service.history(alice).events
    assert msgs(got) == ["a1", "b1"]
    assert any(e.kind == "join" for e in got)


def test_history_result_carries_channel(service):
    alice, _ = mk(service, "alice")
    assert service.history(alice).channel == "build"


def test_history_is_oldest_first(service):
    alice, _ = mk(service, "alice")
    for i in range(5):
        service.send(alice, f"m{i}")
    got = service.history(alice).events
    assert seqs(got) == sorted(seqs(got))
    assert msgs(got) == [f"m{i}" for i in range(5)]


def test_history_limit_returns_the_latest_events_oldest_first(service):
    alice, _ = mk(service, "alice")
    for i in range(1, 7):
        service.send(alice, f"m{i}")
    assert msgs(service.history(alice, limit=3).events) == ["m4", "m5", "m6"]


def test_history_before_pages_backwards(service):
    alice, _ = mk(service, "alice")
    sent = [service.send(alice, f"m{i}").event.seq for i in range(1, 7)]
    page1 = service.history(alice, limit=3)
    assert msgs(page1.events) == ["m4", "m5", "m6"]
    page2 = service.history(alice, before=page1.events[0].seq, limit=3)
    assert msgs(page2.events) == ["m1", "m2", "m3"]
    assert all(e.seq < sent[3] for e in page2.events)


def test_history_before_is_exclusive_and_limit_picks_latest_before_it(service):
    alice, _ = mk(service, "alice")
    sent = [service.send(alice, f"m{i}").event.seq for i in range(1, 7)]
    got = service.history(alice, before=sent[5], limit=2)
    assert msgs(got.events) == ["m4", "m5"]


def test_history_before_with_fewer_events_than_limit(service):
    alice, _ = mk(service, "alice")
    first = service.send(alice, "m1").event.seq
    got = service.history(alice, before=first, limit=50).events
    assert [e.kind for e in got] == ["join"]


def test_history_before_earliest_event_is_empty(service):
    alice, _ = mk(service, "alice")
    join_seq = rows(service, "SELECT MIN(seq) FROM events")[0][0]
    assert service.history(alice, before=join_seq).events == []


def test_history_default_returns_everything_up_to_50(service):
    alice, _ = mk(service, "alice")
    for i in range(60):
        service.send(alice, f"m{i}")
    got = service.history(alice)
    assert len(got.events) == 50
    assert msgs(got.events)[-1] == "m59"


@pytest.mark.parametrize("limit", [0, -3])
def test_history_limit_below_one_is_clamped_to_one(service, limit):
    alice, _ = mk(service, "alice")
    service.send(alice, "m1")
    service.send(alice, "m2")
    assert msgs(service.history(alice, limit=limit).events) == ["m2"]


def test_history_limit_above_500_is_accepted(service):
    alice, _ = mk(service, "alice")
    service.send(alice, "m1")
    assert msgs(service.history(alice, limit=1000).events) == ["m1"]


def test_history_does_not_move_cursors(service):
    alice, _ = mk(service, "alice")
    bob, _ = mk(service, "bob")
    drain(service, alice, bob)
    service.send(bob, "b1")
    service.send(bob, "b2")
    assert msgs(service.history(alice).events) == ["b1", "b2"]
    assert counts(service, alice) == [("build", 2, 0)]
    assert msgs(service.read(alice).events) == ["b1", "b2"]


def test_history_shows_messages_from_before_joining(service):
    alice, _ = mk(service, "alice")
    service.send(alice, "before bob")
    bob, _ = mk(service, "bob")
    assert msgs(service.history(bob).events) == ["before bob"]


def test_history_hides_private_messages_of_others_but_shows_own_and_addressed(service):
    alice, _ = mk(service, "alice")
    bob, _ = mk(service, "bob")
    carol, _ = mk(service, "carol")
    service.send(alice, "@bob p1", private=True)
    service.send(bob, "@alice p2", private=True)
    service.send(carol, "public")
    assert msgs(service.history(alice).events) == ["@bob p1", "@alice p2", "public"]
    assert msgs(service.history(bob).events) == ["@bob p1", "@alice p2", "public"]
    assert msgs(service.history(carol).events) == ["public"]


def test_history_without_channel_in_two_channels_is_400(service):
    alice = mk_in(service, "alice", "build", "ops")
    expect_error(400, service.history, alice)


def test_history_with_channel_among_several(service):
    alice = mk_in(service, "alice", "build", "ops")
    service.send(alice, "in ops", channel="ops")
    service.send(alice, "in build", channel="build")
    assert msgs(service.history(alice, channel="ops").events) == ["in ops"]


def test_history_for_channel_not_a_member_of_is_403(service):
    alice, _ = mk(service, "alice")
    mk(service, "bob", "ops")
    expect_error(403, service.history, alice, channel="ops")


def test_history_after_leaving_is_403(service):
    alice, _ = mk(service, "alice")
    service.leave(alice, "build")
    expect_error(403, service.history, alice, channel="build")


def test_history_with_no_channels_and_no_channel_is_400(service):
    alice, _ = mk(service, "alice")
    service.leave(alice, "*")
    expect_error(400, service.history, alice)


def test_history_events_keep_their_name_snapshot(service):
    alice, _ = mk(service, "alice")
    bob, _ = mk(service, "bob")
    service.send(alice, "m1")
    service.rename(alice, "alicia")
    service.send(alice, "m2")
    got = [(e.text, e.user_name) for e in service.history(bob).events if e.kind == "msg"]
    assert got == [("m1", "alice"), ("m2", "alicia")]


# =================================================================================================
# leave
# =================================================================================================


def test_leave_emits_leave_event_with_no_detail(service):
    alice, _ = mk(service, "alice")
    r = service.leave(alice, "build")
    assert r.channels == ["build"]
    assert len(r.emitted) == 1
    e = r.emitted[0]
    assert (e.kind, e.channel, e.user_id, e.user_name, e.detail) == (
        "leave",
        "build",
        alice.id,
        "alice",
        None,
    )


def test_leave_sets_membership_state_left(service):
    alice, _ = mk(service, "alice")
    service.leave(alice, "build")
    assert rows(service, "SELECT state FROM memberships WHERE user_id=?", alice.id) == [("left",)]


def test_leave_then_read_is_403(service):
    alice, _ = mk(service, "alice")
    service.leave(alice, "build")
    expect_error(403, service.read, alice, channel="build")


def test_leave_keeps_user_record_and_token(service):
    alice, token = mk(service, "alice")
    service.leave(alice, "build")
    assert service.authenticate(token) == alice


def test_leave_event_is_seen_by_other_members(service):
    alice, _ = mk(service, "alice")
    bob, _ = mk(service, "bob")
    drain(service, alice, bob)
    service.leave(bob, "build")
    got = service.read(alice).events
    assert [(e.kind, e.user_name, e.for_you) for e in got] == [("leave", "bob", True)]


def test_leave_updates_channel_member_count(service):
    alice, _ = mk(service, "alice")
    mk(service, "bob")
    service.leave(alice, "build")
    assert service.channels() == [ChannelInfo("build", 1)]


def test_leave_omitted_channel_when_in_one_leaves_it(service):
    alice, _ = mk(service, "alice")
    r = service.leave(alice)
    assert r.channels == ["build"]
    assert [e.kind for e in r.emitted] == ["leave"]


def test_leave_omitted_channel_when_in_two_is_400(service):
    alice = mk_in(service, "alice", "build", "ops")
    err = expect_error(400, service.leave, alice)
    assert "channel=*" in f"{err.message} {err.hint}"
    assert service.who(alice).channels == ["build", "ops"]  # nothing was left


def test_leave_omitted_channel_when_in_none_is_400(service):
    alice, _ = mk(service, "alice")
    service.leave(alice, "build")
    expect_error(400, service.leave, alice)


def test_leave_star_leaves_all_channels(service):
    alice = mk_in(service, "alice", "build", "ops", "dev")
    r = service.leave(alice, "*")
    assert r.channels == ["build", "dev", "ops"]
    assert sorted(e.channel for e in r.emitted) == ["build", "dev", "ops"]
    assert all(e.kind == "leave" and e.detail is None for e in r.emitted)
    assert service.who(alice).channels == []
    assert {row[0] for row in rows(service, "SELECT state FROM memberships")} == {"left"}


def test_leave_star_with_no_channels_is_400(service):
    alice, _ = mk(service, "alice")
    service.leave(alice, "*")
    expect_error(400, service.leave, alice, "*")


def test_leave_named_channel_among_several_keeps_the_others(service):
    alice = mk_in(service, "alice", "build", "ops")
    r = service.leave(alice, "ops")
    assert r.channels == ["ops"]
    assert service.who(alice).channels == ["build"]


def test_leave_channel_arg_accepts_hash_and_case(service):
    alice = mk_in(service, "alice", "build", "ops")
    assert service.leave(alice, "#OPS").channels == ["ops"]


def test_leave_channel_not_a_member_of_is_403(service):
    alice, _ = mk(service, "alice")
    mk(service, "bob", "ops")
    expect_error(403, service.leave, alice, "ops")


def test_leave_twice_is_403_the_second_time(service):
    alice, _ = mk(service, "alice")
    service.leave(alice, "build")
    expect_error(403, service.leave, alice, "build")
    assert rows(service, "SELECT COUNT(*) FROM events WHERE kind='leave'")[0][0] == 1


def test_leave_stops_event_delivery_for_that_channel_only(service):
    alice = mk_in(service, "alice", "build", "ops")
    bob = mk_in(service, "bob", "build", "ops")
    drain(service, alice, bob)
    service.leave(alice, "build")
    service.send(bob, "in build", channel="build")
    service.send(bob, "in ops", channel="ops")
    assert msgs(service.read(alice).events) == ["in ops"]
    assert counts(service, alice) == []


def test_leave_excludes_user_from_later_mention_targets(service):
    alice, _ = mk(service, "alice")
    bob, _ = mk(service, "bob")
    service.leave(bob, "build")
    r = service.send(alice, "@bob?")
    assert r.event.targets == frozenset()
    assert r.unknown_mentions == ["bob"]


def test_is_active_is_public_and_follows_membership_state(make_service, clock):
    # public replacement for the Hub's use of the private helper (delivery follows membership, §7)
    svc = make_service(presence_timeout=100)
    alice = mk_in(svc, "alice", "build", "ops")
    bob = mk_in(svc, "bob", "build")
    assert svc.is_active("build", alice.id) is True
    assert svc.is_active("ops", alice.id) is True
    assert svc.is_active("ops", bob.id) is False  # never joined
    assert svc.is_active("nowhere", alice.id) is False  # unknown channel
    assert svc.is_active("build", 10**6) is False  # unknown user

    svc.leave(alice, "ops")
    assert svc.is_active("ops", alice.id) is False  # left
    assert svc.is_active("build", alice.id) is True

    clock.advance(99)
    svc.touch(bob)
    clock.advance(1)
    svc.sweep_presence()
    assert svc.is_active("build", alice.id) is False  # timed out
    assert svc.is_active("build", bob.id) is True


# =================================================================================================
# rename
# =================================================================================================


def test_rename_emits_one_event_per_active_channel(service):
    alice = mk_in(service, "alice", "build", "ops")
    r = service.rename(alice, "alicia")
    assert r.user.id == alice.id
    assert r.user.name == "alicia"
    assert r.old_name == "alice"
    assert sorted(e.channel for e in r.emitted) == ["build", "ops"]
    for e in r.emitted:
        assert (e.kind, e.detail, e.user_name, e.user_id) == ("rename", "alice", "alicia", alice.id)


def test_rename_skips_channels_the_user_left(service):
    alice = mk_in(service, "alice", "build", "ops")
    service.leave(alice, "ops")
    r = service.rename(alice, "alicia")
    assert [e.channel for e in r.emitted] == ["build"]


def test_rename_with_no_active_channel_emits_nothing_but_renames(service):
    alice, token = mk(service, "alice")
    service.leave(alice, "*")
    r = service.rename(alice, "alicia")
    assert r.emitted == []
    assert service.authenticate(token).name == "alicia"


def test_rename_persists_for_authentication(service):
    alice, token = mk(service, "alice")
    service.rename(alice, "alicia")
    after = service.authenticate(token)
    assert (after.id, after.name) == (alice.id, "alicia")


def test_rename_updates_name_key(service):
    alice, _ = mk(service, "alice")
    service.rename(alice, "Alicia")
    assert rows(service, "SELECT name, name_key FROM users")[0][:2] == ("Alicia", "alicia")


def test_rename_event_is_seen_by_others_as_notification(service):
    alice, _ = mk(service, "alice")
    bob, _ = mk(service, "bob")
    drain(service, alice, bob)
    service.rename(alice, "alicia")
    got = service.read(bob).events
    assert [(e.kind, e.detail, e.user_name, e.for_you) for e in got] == [("rename", "alice", "alicia", True)]


def test_rename_event_is_not_unread_for_the_renamer(service):
    alice, _ = mk(service, "alice")
    mk(service, "bob")
    drain(service, alice)
    service.rename(alice, "alicia")
    assert service.read(alice).events == []


@pytest.mark.parametrize("taken", ["bob", "BOB", "Bob"])
def test_rename_to_taken_name_is_409(service, taken):
    alice, _ = mk(service, "alice")
    mk(service, "bob")
    err = expect_error(409, service.rename, alice, taken)
    assert "in use" in err.message


def test_rename_conflict_changes_nothing(service):
    alice, token = mk(service, "alice")
    mk(service, "bob")
    expect_error(409, service.rename, alice, "bob")
    assert service.authenticate(token).name == "alice"
    assert rows(service, "SELECT COUNT(*) FROM events WHERE kind='rename'")[0][0] == 0


def test_rename_to_name_of_inactive_user_is_still_409(service):
    # ASSUMPTION: only POST /join can reclaim a name (§4.8); /name just checks uniqueness (§6.3).
    alice, _ = mk(service, "alice")
    bob, _ = mk(service, "bob")
    service.leave(bob, "*")
    expect_error(409, service.rename, alice, "bob")


def test_rename_case_only_change_of_own_name_is_allowed(service):
    alice, token = mk(service, "alice")
    r = service.rename(alice, "Alice")
    assert r.user.name == "Alice"
    assert r.old_name == "alice"
    assert [(e.detail, e.user_name) for e in r.emitted] == [("alice", "Alice")]
    assert service.authenticate(token).name == "Alice"


@pytest.mark.parametrize("name", [None, "", "   ", "bad name", "all", "System", "-x", "a" * 25])
def test_rename_invalid_name_is_400(service, name):
    alice, token = mk(service, "alice")
    expect_error(400, service.rename, alice, name)
    assert service.authenticate(token).name == "alice"


def test_rename_strips_whitespace(service):
    alice, _ = mk(service, "alice")
    assert service.rename(alice, "  alicia ").user.name == "alicia"


def test_rename_mentions_resolve_by_new_name(service):
    alice, _ = mk(service, "alice")
    bob, _ = mk(service, "bob")
    service.rename(alice, "alicia")
    r = service.send(bob, "@alicia hello")
    assert r.event.targets == frozenset({alice.id})
    assert r.unknown_mentions == []


def test_rename_old_name_no_longer_resolves(service):
    alice, _ = mk(service, "alice")
    bob, _ = mk(service, "bob")
    service.rename(alice, "alicia")
    r = service.send(bob, "@alice hello")
    assert r.event.targets == frozenset()
    assert r.unknown_mentions == ["alice"]


def test_rename_frees_the_old_name(service):
    alice, _ = mk(service, "alice")
    service.rename(alice, "alicia")
    carol, _ = mk(service, "alice", "ops")
    assert carol.id != alice.id


def test_rename_new_messages_carry_new_name(service):
    alice, _ = mk(service, "alice")
    service.rename(alice, "alicia")
    assert service.send(alice, "hi").event.user_name == "alicia"


def test_rename_members_list_shows_new_name(service):
    alice, _ = mk(service, "alice")
    service.rename(alice, "alicia")
    r = service.join("build", "bob")
    assert sorted(m.user.name for m in r.members) == ["alicia", "bob"]


# =================================================================================================
# unread_counts / channels
# =================================================================================================


def test_unread_counts_empty_when_nothing_unread(service):
    alice, _ = mk(service, "alice")
    assert service.unread_counts(alice) == []


def test_unread_counts_unread_and_for_you(service):
    alice, _ = mk(service, "alice")
    bob, _ = mk(service, "bob")
    drain(service, alice, bob)
    service.send(bob, "plain")
    service.send(bob, "@alice ping")
    assert counts(service, alice) == [("build", 2, 1)]


def test_unread_counts_include_system_events_as_notifications(service):
    alice, _ = mk(service, "alice")
    mk(service, "bob")
    assert counts(service, alice) == [("build", 1, 1)]


def test_unread_counts_at_all_counts_for_you(service):
    alice, _ = mk(service, "alice")
    bob, _ = mk(service, "bob")
    drain(service, alice, bob)
    service.send(bob, "@all hi")
    assert counts(service, alice) == [("build", 1, 1)]


def test_unread_counts_are_sorted_by_channel_and_skip_empty_channels(service):
    alice = mk_in(service, "alice", "zeta", "alpha", "mid")
    bob = mk_in(service, "bob", "zeta", "alpha", "mid")
    drain(service, alice, bob)
    service.send(bob, "z1", channel="zeta")
    service.send(bob, "z2", channel="zeta")
    service.send(bob, "a1", channel="alpha")
    assert counts(service, alice) == [("alpha", 1, 0), ("zeta", 2, 0)]


def test_unread_counts_exclude_own_events(service):
    alice, _ = mk(service, "alice")
    bob, _ = mk(service, "bob")
    drain(service, alice, bob)
    service.send(bob, "b1")
    service.send(alice, "a1")  # catch-up consumes b1 for alice
    assert counts(service, alice) == []
    assert counts(service, bob) == [("build", 1, 0)]


def test_unread_counts_drop_to_empty_after_read(service):
    alice, _ = mk(service, "alice")
    bob, _ = mk(service, "bob")
    drain(service, alice, bob)
    service.send(bob, "b1")
    service.read(alice)
    assert service.unread_counts(alice) == []


def test_unread_counts_only_cover_active_channels(service):
    alice = mk_in(service, "alice", "build", "ops")
    bob = mk_in(service, "bob", "build", "ops")
    drain(service, alice, bob)
    service.leave(alice, "ops")
    service.send(bob, "x", channel="ops")
    assert counts(service, alice) == []


def test_unread_counts_do_not_include_hidden_private_messages(service):
    alice, _ = mk(service, "alice")
    bob, _ = mk(service, "bob")
    carol, _ = mk(service, "carol")
    drain(service, alice, bob, carol)
    service.send(alice, "@bob psst", private=True)
    assert counts(service, carol) == []
    assert counts(service, bob) == [("build", 1, 1)]


def test_channels_empty_initially(service):
    assert service.channels() == []


def test_channels_lists_active_member_counts_sorted(service):
    mk(service, "alice", "ops")
    mk(service, "bob", "build")
    carol, _ = mk(service, "carol", "build")
    assert service.channels() == [ChannelInfo("build", 2), ChannelInfo("ops", 1)]
    service.leave(carol, "build")
    assert service.channels() == [ChannelInfo("build", 1), ChannelInfo("ops", 1)]


def test_channels_keeps_empty_channels_with_zero_members(service):
    alice, _ = mk(service, "alice")
    service.leave(alice, "build")
    assert service.channels() == [ChannelInfo("build", 0)]


def test_channels_counts_one_user_in_several_channels_in_each(service):
    mk_in(service, "alice", "build", "ops")
    assert service.channels() == [ChannelInfo("build", 1), ChannelInfo("ops", 1)]
