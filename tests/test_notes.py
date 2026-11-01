"""Notes, the hidden operator flag and kick (PLAN.md §4.9-§4.11, §6.3, §9.3; phase 10).

Service tests drive ``Service`` directly; HTTP, SSE and client tests use the live server fixture.
"""

from __future__ import annotations

import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from crosstalk import db, render
from crosstalk.client import ChatClient
from crosstalk.service import ChatError, Service
from test_sse import SSEReader  # the SSE frame reader of test_sse.py (tests/ is on sys.path)

OPK = "op-key"  # CHAT_OPERATOR_KEY used by these tests


def err(fn, *args, **kwargs) -> ChatError:
    with pytest.raises(ChatError) as info:
        fn(*args, **kwargs)
    return info.value


@pytest.fixture
def svc(make_service) -> Service:
    return make_service(operator_key=OPK, notes_max=100)


def team(svc: Service, *names: str, channel: str = "build"):
    return [svc.join(channel, name).user for name in names]


# --- notes: service --------------------------------------------------------------------------------


def test_add_replace_delete_and_every_reply_lists_all_notes(svc, clock):
    (alice,) = team(svc, "alice")
    r1 = svc.change_note(alice, "parser done")
    assert (r1.action, r1.note_id) == ("saved", 1)
    r2 = svc.change_note(alice, "next: tests")
    assert [n.text for n in r2.notes] == ["parser done", "next: tests"]
    clock.advance(60)
    r3 = svc.change_note(alice, "parser and lexer done", "n1")
    assert (r3.action, r3.note_id) == ("replaced", 1)
    assert [(n.id, n.text) for n in r3.notes] == [(1, "parser and lexer done"), (2, "next: tests")]
    assert r3.notes[0].ts > r3.notes[1].ts  # the time of the last change
    r4 = svc.change_note(alice, "", "N2")
    assert (r4.action, r4.note_id) == ("deleted", 2)
    assert [n.id for n in r4.notes] == [1]
    assert r4.chars == len("parser and lexer done") and r4.max == 100


def test_ids_are_never_reused(svc):
    (alice,) = team(svc, "alice")
    svc.change_note(alice, "a")
    svc.change_note(alice, "", "n1")
    assert svc.change_note(alice, "b").note_id == 2


def test_id_forms_and_missing_or_whitespace_text_deletes(svc):
    (alice,) = team(svc, "alice")
    for _ in range(3):
        svc.change_note(alice, "x")
    assert svc.change_note(alice, None, "1").action == "deleted"
    assert svc.change_note(alice, "  \n", " n2 ").action == "deleted"
    assert [n.id for n in svc.notes(alice).notes] == [3]


def test_note_errors(svc):
    (alice,) = team(svc, "alice")
    e = err(svc.change_note, alice, "  ")
    assert (e.status, e.message) == (400, "empty note")
    assert e.hint == "send some text (to delete a note, add id=<id>)"
    e = err(svc.change_note, alice, "x", "bogus")
    assert (e.status, e.message, e.hint) == (400, 'invalid id "bogus"', "use a note id such as n3")
    e = err(svc.change_note, alice, "x", "n9")
    assert (e.status, e.message, e.hint) == (404, "no note n9", "you have no notes")
    svc.change_note(alice, "a")
    assert err(svc.change_note, alice, "", "n9").hint == "your notes are n1"


def test_someone_elses_note_reads_like_an_unknown_one(svc):
    alice, bob = team(svc, "alice", "bob")
    svc.change_note(bob, "bob's")
    e = err(svc.change_note, alice, "", "n1")
    assert (e.status, e.message, e.hint) == (404, "no note n1", "you have no notes")
    assert [n.text for n in svc.notes(bob).notes] == ["bob's"]


def test_cap_counts_total_characters(svc):
    (alice,) = team(svc, "alice")
    svc.change_note(alice, "a" * 60)
    e = err(svc.change_note, alice, "b" * 41)
    assert (e.status, e.message) == (413, "notes full (101 > 100 chars)")
    assert e.hint == "merge or shorten notes, or delete one with id=<id> and empty text"
    svc.change_note(alice, "b" * 40)  # exactly at the cap is fine
    svc.change_note(alice, "c" * 20, "n1")  # a replace counts the old text out
    assert svc.notes(alice).chars == 60
    assert err(svc.change_note, alice, "c" * 61, "n1").status == 413
    assert svc.notes(alice).chars == 60  # nothing written


def test_notes_are_not_events(svc):
    alice, _bob = team(svc, "alice", "bob")
    head = svc._head()
    svc.change_note(alice, "a")
    svc.change_note(alice, "b", "n1")
    svc.change_note(alice, "", "n1")
    assert svc._head() == head  # no seq taken: message ids don't shift


def test_others_cannot_read_or_change_notes(svc):
    alice, bob = team(svc, "alice", "bob")
    svc.change_note(alice, "secret plan")
    e = err(svc.notes, bob, "alice")
    assert (e.status, e.message, e.hint) == (403, "you can only read your own notes", "drop user=")
    assert err(svc.notes, bob, "nobody").status == 403  # decided before the lookup: no name probing
    assert err(svc.all_notes, bob).status == 403
    e = err(svc.change_note, bob, "x", None, "alice")
    assert (e.status, e.message) == (403, "you can only change your own notes")
    assert svc.notes(bob, "BOB").user == bob
    assert svc.notes(bob, f"u{bob.id}").user == bob


def test_operator_reads_anyone(svc):
    alice, bob = team(svc, "alice", "bob")
    op = svc.join("build", "op", operator_key=OPK).user
    svc.change_note(alice, "a1")
    svc.change_note(bob, "b1")
    assert [n.text for n in svc.notes(op, "alice").notes] == ["a1"]
    assert [n.text for n in svc.notes(op, f"u{bob.id}").notes] == ["b1"]
    assert [r.user.name for r in svc.all_notes(op)] == ["alice", "bob"]
    e = err(svc.notes, op, "nobody")
    assert (e.status, e.message) == (404, 'no user "nobody"')


def test_operator_replaces_and_deletes_anyones_notes(svc, clock):
    alice, _bob = team(svc, "alice", "bob")
    op = svc.join("build", "op", operator_key=OPK).user
    svc.change_note(alice, "a1")
    svc.change_note(alice, "a2")
    clock.advance(60)
    r = svc.change_note(op, "fixed", "n1", "alice")
    assert (r.user, r.action, r.note_id) == (alice, "replaced", 1)
    assert [(n.id, n.text) for n in r.notes] == [(1, "fixed"), (2, "a2")]
    assert r.notes[0].ts > r.notes[1].ts
    r = svc.change_note(op, "", "n2", f"u{alice.id}")
    assert (r.user, r.action, r.note_id) == (alice, "deleted", 2)
    assert [n.text for n in svc.notes(alice).notes] == ["fixed"]
    assert svc.notes(op).notes == []  # the notes stay alice's


def test_operator_changes_are_limited_to_replace_and_delete(svc):
    alice, bob = team(svc, "alice", "bob")
    op = svc.join("build", "op", operator_key=OPK).user
    svc.change_note(alice, "a" * 90)
    e = err(svc.change_note, op, "x", None, "alice")
    assert (e.status, e.message) == (400, "note id required")
    assert e.hint == "add id=<id> to replace or delete one of alice's notes"
    assert err(svc.change_note, op, "", "n1").hint == "you have no notes"  # no user=: only your own
    e = err(svc.change_note, op, "x", "n9", "alice")
    assert (e.status, e.message, e.hint) == (404, "no note n9", "alice's notes are n1")
    e = err(svc.change_note, op, "x", "n1", "bob")
    assert (e.status, e.message, e.hint) == (404, "no note n1", "bob has no notes")
    assert err(svc.change_note, op, "x", "n1", "nobody").status == 404
    assert err(svc.change_note, op, "b" * 101, "n1", "alice").status == 413  # the owner's cap
    assert [n.text for n in svc.notes(alice).notes] == ["a" * 90]
    assert err(svc.change_note, bob, "x", "n1", "alice").status == 403
    assert err(svc.change_note, bob, "", "n1", "nobody").status == 403  # no name probing


def test_operator_changes_stop_with_the_kill_switch(make_service, tmp_path):
    path = str(tmp_path / "kill.db")
    svc = make_service(db_path=path, operator_key=OPK)
    alice = svc.join("build", "alice").user
    op = svc.join("build", "op", operator_key=OPK).user
    svc.change_note(alice, "a1")
    off = make_service(db_path=path, operator_key=None)
    e = err(off.change_note, op, "x", "n1", "alice")
    assert (e.status, e.message) == (403, "you can only change your own notes")


def test_join_reply_carries_notes_and_a_reclaimed_name_gets_them_back(svc, clock):
    (alice,) = team(svc, "alice")
    svc.change_note(alice, "remember the port: 8080")
    svc.leave(alice, "*")
    again = svc.join("build", "alice")  # reclaim: same user id, new token
    assert again.user.id == alice.id and again.token
    assert [n.text for n in again.notes.notes] == ["remember the port: 8080"]
    text = render.join_text(again, clock())
    assert "--- your notes (1 note · 23/100 chars) ---\nn1 " in text
    assert render.join_json(again)["notes"][0]["text"] == "remember the port: 8080"


def test_join_without_notes_has_no_block_and_an_empty_list(svc, clock):
    result = svc.join("build", "alice")
    assert "notes" not in render.join_text(result, clock())
    assert render.join_json(result)["notes"] == []


# --- operator flag: service ------------------------------------------------------------------------


def test_wrong_operator_key_writes_nothing(svc):
    e = err(svc.join, "build", "mallory", operator_key="guess")
    assert (e.status, e.message, e.hint) == (403, "wrong operator key", None)
    assert svc.conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0


def test_operator_key_is_refused_when_none_is_configured(make_service):
    service = make_service()
    assert err(service.join, "build", "op", operator_key="").status == 403


def test_token_holder_becomes_operator_with_an_idempotent_join(svc):
    alice, _bob = team(svc, "alice", "bob")
    assert not svc.is_operator(alice.id)
    result = svc.join("build", user=alice, operator_key=OPK)
    assert result.already_active and not result.emitted
    assert svc.is_operator(alice.id)


def test_operator_flag_is_hidden_from_everyone_else(svc, clock):
    _alice, bob = team(svc, "alice", "bob")
    op = svc.join("build", "op", operator_key=OPK).user
    svc.send(op, "hello")
    assert render.who_json(svc.who(op), [])["operator"] is True
    assert "(u3, operator)" in render.who_text(svc.who(op), [])
    seen_by_bob = render.who_json(svc.who(bob), [])
    assert "operator" not in seen_by_bob
    member_keys = {"id", "name", "status", "idle_minutes", "you"}
    assert all(set(m) == member_keys for m in seen_by_bob["members"]["build"])
    assert "operator" not in render.who_text(svc.who(bob), [])
    events = svc.read(bob).events
    assert "operator" not in repr([render.event_json(e) for e in events])


def test_operator_name_needs_the_key_to_be_reclaimed(svc):
    op = svc.join("build", "op", operator_key=OPK).user
    svc.leave(op, "*")
    e = err(svc.join, "build", "op")
    assert (e.status, e.message, e.hint) == (409, 'name "op" is in use', 'pick another, e.g. "op-2"')
    again = svc.join("build", "op", operator_key=OPK)
    assert again.user.id == op.id and again.token


def test_unsetting_the_key_disables_operators_and_setting_it_restores_them(make_service, tmp_path):
    path = str(tmp_path / "shared.db")
    first = make_service(db_path=path, operator_key=OPK)
    alice = first.join("build", "alice").user
    op = first.join("build", "op", operator_key=OPK).user
    first.change_note(alice, "a1")
    off = make_service(db_path=path)  # same DB, CHAT_OPERATOR_KEY unset
    assert not off.is_operator(op.id)
    assert err(off.notes, op, "alice").status == 403
    assert err(off.kick, op, "alice").status == 403
    assert "operator" not in render.who_json(off.who(op), [])
    on = make_service(db_path=path, operator_key="rotated")
    assert on.is_operator(op.id)


# --- operators see private messages (§4.10) -------------------------------------------------------


def test_operator_sees_others_private_messages_everywhere_but_is_not_notified(svc):
    alice, _bob, carol = team(svc, "alice", "bob", "carol")
    op = svc.join("build", "op", operator_key=OPK).user
    sent = svc.send(alice, "@bob the token is in the vault", private=True).emitted[0]
    assert svc.pending(op, all=True) and not svc.pending(op)  # unread, but it doesn't wake a default wait
    assert [c.for_you for c in svc.unread_counts(op)] == [0]
    assert svc.inbox(op).notifications == []
    (seen,) = svc.read(op).events
    assert (seen.seq, seen.private, seen.for_you, seen.mentions) == (sent.seq, True, False, ("bob",))
    assert [e.seq for e in svc.history(op).events if e.kind == "msg"] == [sent.seq]
    assert [e.seq for e in svc.events_since(op, 0) if e.kind == "msg"] == [sent.seq]
    assert svc.view(sent, op.id) is not None and not svc.view(sent, op.id).for_you
    # everyone else keeps §4.5: carol (not addressed) sees nothing
    assert svc.view(sent, carol.id) is None
    assert not [e for e in svc.history(carol).events if e.kind == "msg"]
    assert not [e for e in svc.read(carol).events if e.kind == "msg"]


def test_operator_sees_private_messages_only_in_channels_they_are_in(svc):
    alice, _bob = team(svc, "alice", "bob", channel="ops")
    op = svc.join("build", "op", operator_key=OPK).user
    sent = svc.send(alice, "@bob psst", private=True).emitted[0]
    assert svc.view(sent, op.id) is None
    assert not [e for e in svc.events_since(op, 0) if e.kind == "msg"]
    assert err(svc.history, op, "ops").status == 403


def test_operator_private_view_follows_the_kill_switch(make_service, tmp_path):
    path = str(tmp_path / "shared.db")
    on = make_service(db_path=path, operator_key=OPK)
    alice, _bob = (on.join("build", n).user for n in ("alice", "bob"))
    op = on.join("build", "op", operator_key=OPK).user
    sent = on.send(alice, "@bob psst", private=True).emitted[0]
    off = make_service(db_path=path)  # same DB, CHAT_OPERATOR_KEY unset
    assert off.view(sent, op.id) is None
    assert not [e for e in off.history(op).events if e.kind == "msg"]
    assert on.view(sent, op.id) is not None


# --- kick: service ---------------------------------------------------------------------------------


def test_kick_looks_exactly_like_a_presence_timeout(make_service, clock):
    def scenario(service: Service, kick: bool):
        alice, bob = (service.join(c, n).user for c, n in (("build", "alice"), ("build", "bob")))
        service.join("ops", user=bob)
        op = service.join("build", "op", operator_key=OPK).user
        if kick:
            return service.kick(op, "bob").emitted
        clock.advance(service.config.presence_timeout + 1)
        service.touch(alice)
        service.touch(op)
        assert bob.id not in (alice.id, op.id)
        return service.sweep_presence()

    kicked = scenario(make_service(operator_key=OPK), kick=True)
    swept = scenario(make_service(operator_key=OPK), kick=False)

    def shape(events):
        return [{k: v for k, v in render.event_json(e).items() if k not in ("seq", "ts")} for e in events]

    assert shape(kicked) == shape(swept)
    assert [e.channel for e in kicked] == ["build", "ops"]
    assert all(e.kind == "leave" and e.detail == "timeout" for e in kicked)


def test_kick_revokes_the_token_but_is_no_ban(svc):
    alice = svc.join("build", "alice")
    bob = svc.join("build", "bob")
    op = svc.join("build", "op", operator_key=OPK).user
    result = svc.kick(op, "bob")
    assert result.channels == ["build"] and result.user == bob.user
    assert not svc.is_active("build", bob.user.id)
    e = err(svc.authenticate, bob.token)
    assert (e.status, e.message) == (401, "unknown token")  # what a reclaimed name's old token gets
    again = svc.join("build", "bob")  # rejoining by name works at once
    assert again.user.id == bob.user.id and again.token != bob.token
    assert svc.authenticate(alice.token) == alice.user  # nobody else is affected


def test_kicked_crashed_agent_can_reclaim_its_name_at_once(svc):
    (bob,) = team(svc, "bob")
    svc.change_note(bob, "where I was")
    op = svc.join("build", "op", operator_key=OPK).user
    assert err(svc.join, "build", "bob").status == 409  # still "active" after the crash
    svc.kick(op, "bob")
    again = svc.join("build", "bob")
    assert again.user.id == bob.id and [n.text for n in again.notes.notes] == ["where I was"]


def test_kick_ignores_presence_exemptions(svc):
    (bob,) = team(svc, "bob")
    op = svc.join("build", "op", operator_key=OPK).user
    svc.presence.waiting[bob.id] += 1
    assert svc.kick(op, "bob").channels == ["build"]


def test_kick_errors(svc):
    alice, _bob = team(svc, "alice", "bob")
    op = svc.join("build", "op", operator_key=OPK).user
    assert (err(svc.kick, alice, "bob").status, err(svc.kick, alice, "bob").message) == (403, "not allowed")
    assert err(svc.kick, alice, "nobody").status == 403  # decided first: no name probing
    assert (err(svc.kick, op, None).status, err(svc.kick, op, " ").hint) == (400, "add user=<name>")
    assert err(svc.kick, op, "nobody").status == 404
    e = err(svc.kick, op, "OP")
    assert (e.status, e.message, e.hint) == (400, "that's you", "use POST /leave")
    svc.leave(alice, "*")
    e = err(svc.kick, op, "alice")
    assert (e.status, e.message) == (400, "alice is not in any channel")
    svc.presence.sse[alice.id] += 1  # in no channel, but a UI tab still holds the name
    result = svc.kick(op, "alice")
    assert (result.channels, result.emitted) == ([], [])
    assert render.kick_text(result) == "alice signed out — they can rejoin"


# --- migration -------------------------------------------------------------------------------------

V1_USERS = """CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT NOT NULL, name_key TEXT NOT NULL UNIQUE,
  token_hash TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL, last_seen_at TEXT NOT NULL)"""


def test_a_version_1_database_migrates(tmp_path):
    path = tmp_path / "v1.db"
    old = sqlite3.connect(path)
    old.execute(V1_USERS)
    old.execute("INSERT INTO users VALUES (1, 'alice', 'alice', 'h', 't', 't')")
    old.execute("PRAGMA user_version = 1")
    old.commit()
    old.close()
    conn = db.connect(path)
    db.init_schema(conn)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
    assert conn.execute("SELECT operator FROM users WHERE id = 1").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM notes").fetchone()[0] == 0
    db.init_schema(conn)  # idempotent
    conn.close()


# --- HTTP ------------------------------------------------------------------------------------------


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def live(make_server):
    return make_server(operator_key=OPK)


def signup(base, name, channel="build", **extra) -> str:
    r = httpx.post(f"{base}/join", data={"name": name, "channel": channel, **extra})
    assert r.status_code == 200, r.text
    return r.headers["x-chat-token"]


def test_curl_heredoc_add_query_id_replace_and_empty_body_delete(live):
    t = signup(live, "ada")
    r = httpx.post(f"{live}/notes", headers=_bearer(t), content=b"parser done\n  two spaces kept\n")
    assert r.status_code == 200
    first, header, line1, line2, footer = r.text.rstrip("\n").split("\n")
    assert (first, footer) == ("saved as n1", "--- end ---")
    chars = len("parser done\n  two spaces kept")  # one trailing newline stripped, as for /send
    assert header == f"--- your notes (1 note · {chars}/4000 chars) ---"
    assert line1.startswith("n1 ") and line1.endswith(" parser done")
    assert line2 == "    two spaces kept"
    r = httpx.post(f"{live}/notes", params={"id": "n1"}, headers=_bearer(t), content=b"replaced\n")
    assert r.text.startswith("replaced n1\n--- your notes (1 note · 8/4000 chars) ---\n")
    r = httpx.post(f"{live}/notes", params={"id": "n1"}, headers=_bearer(t))
    assert r.text == "deleted n1\n(no notes)\n"
    assert httpx.get(f"{live}/notes", headers=_bearer(t)).text == "(no notes)\n"


def test_form_id_alone_deletes_and_form_text_adds(live):
    t = signup(live, "ada")
    assert httpx.post(f"{live}/notes", headers=_bearer(t), data={"text": "a"}).text.startswith("saved as n1")
    r = httpx.post(f"{live}/notes", headers=_bearer(t), data={"id": "n1"})  # curl -d id=n1
    assert r.text == "deleted n1\n(no notes)\n"
    r = httpx.post(f"{live}/notes", headers=_bearer(t), data={"id": "n2", "text": "x"})
    assert r.status_code == 404 and r.text.startswith("error: no note n2")


def test_notes_json_shapes(live):
    t = signup(live, "ada")
    r = httpx.post(f"{live}/notes", params={"format": "json"}, headers=_bearer(t), json={"text": "a"})
    data = r.json()
    assert set(data) == {"user", "notes", "chars", "max", "action", "id", "text"}
    assert (data["action"], data["id"], data["chars"], data["max"]) == ("saved", "n1", 1, 4000)
    assert set(data["notes"][0]) == {"id", "ts", "text"} and data["notes"][0]["ts"].endswith("Z")
    got = httpx.get(f"{live}/notes", params={"format": "json"}, headers=_bearer(t)).json()
    assert set(got) == {"user", "notes", "chars", "max", "text"}
    assert got["user"] == {"id": "u1", "name": "ada"}


def test_http_errors_are_one_line_with_a_fix(live):
    ta, tb = signup(live, "ada"), signup(live, "bob")
    r = httpx.post(f"{live}/notes", headers=_bearer(ta), content=b"   ")
    assert r.status_code == 400
    assert r.text == "error: empty note — send some text (to delete a note, add id=<id>)\n"
    r = httpx.get(f"{live}/notes", params={"user": "ada"}, headers=_bearer(tb))
    assert (r.status_code, r.text) == (403, "error: you can only read your own notes — drop user=\n")
    r = httpx.post(f"{live}/kick", data={"user": "ada"}, headers=_bearer(tb))
    assert (r.status_code, r.text) == (403, "error: not allowed\n")
    r = httpx.post(f"{live}/join", data={"name": "eve", "channel": "build", "operator_key": "nope"})
    assert (r.status_code, r.text) == (403, "error: wrong operator key\n")
    assert httpx.get(f"{live}/notes").status_code == 401


def test_operator_over_http_reads_all_and_kicks(live):
    ta = signup(live, "ada")
    tb = signup(live, "bob")
    to = signup(live, "op", operator_key=OPK)
    httpx.post(f"{live}/notes", headers=_bearer(ta), content=b"ada's note")
    who = httpx.get(f"{live}/who", headers=_bearer(to)).text
    assert who.startswith("you: op (u3, operator) in #build")
    assert "operator" not in httpx.get(f"{live}/who", headers=_bearer(tb)).text
    r = httpx.get(f"{live}/notes", params={"user": "*"}, headers=_bearer(to))
    assert r.text.startswith("--- notes of ada (1 note · 10/4000 chars) ---\nn1 ")
    data = httpx.get(f"{live}/notes", params={"user": "*", "format": "json"}, headers=_bearer(to)).json()
    assert [u["user"]["name"] for u in data["users"]] == ["ada"] and data["max"] == 4000
    r = httpx.get(f"{live}/notes", params={"user": "bob"}, headers=_bearer(to))
    assert r.text == "(bob has no notes)\n"
    r = httpx.post(f"{live}/kick", data={"user": "bob"}, headers=_bearer(to))
    assert r.text == "bob timed out in #build and signed out — they can rejoin\n"
    r = httpx.get(f"{live}/read", headers=_bearer(ta))
    assert r.text.rstrip("\n").endswith("* bob left (timed out)")
    r = httpx.post(f"{live}/kick", params={"format": "json"}, data={"user": "u1"}, headers=_bearer(to))
    assert r.json() == {"user": {"id": "u1", "name": "ada"}, "channels": ["build"], "text": r.json()["text"]}


def test_operator_changes_notes_over_http(live):
    ta, tb = signup(live, "ada"), signup(live, "bob")
    to = signup(live, "op", operator_key=OPK)
    httpx.post(f"{live}/notes", headers=_bearer(ta), content=b"one")
    httpx.post(f"{live}/notes", headers=_bearer(ta), content=b"two")
    r = httpx.post(f"{live}/notes", params={"id": "n1", "user": "ada"}, headers=_bearer(to), content=b"ONE")
    assert r.text.startswith("replaced n1\n--- notes of ada (2 notes · 6/4000 chars) ---\nn1 ")
    r = httpx.post(f"{live}/notes", data={"id": "n1", "user": "ada", "text": "uno"}, headers=_bearer(to))
    assert r.text.startswith("replaced n1\n--- notes of ada ") and " uno\n" in r.text
    r = httpx.post(f"{live}/notes", data={"id": "n2", "user": "u1"}, headers=_bearer(to))  # curl -d
    assert r.text.startswith("deleted n2\n--- notes of ada (1 note · 3/4000 chars) ---\n")
    params = {"user": "ada", "format": "json"}
    r = httpx.post(f"{live}/notes", params=params, headers=_bearer(to), json={"id": "n1", "text": ""})
    assert (r.json()["user"]["name"], r.json()["action"], r.json()["id"]) == ("ada", "deleted", "n1")
    assert r.json()["text"] == "deleted n1\n(ada has no notes)"
    assert httpx.get(f"{live}/notes", headers=_bearer(to)).text == "(no notes)\n"
    httpx.post(f"{live}/notes", headers=_bearer(ta), content=b"three")
    r = httpx.post(f"{live}/notes", data={"id": "n3", "user": "ada"}, headers=_bearer(tb))
    assert (r.status_code, r.text) == (403, "error: you can only change your own notes — drop user=\n")
    assert " three\n" in httpx.get(f"{live}/notes", headers=_bearer(ta)).text


def test_kick_ends_open_waits_and_streams_and_frees_the_name(live, stream):
    ta, tb = signup(live, "ada"), signup(live, "bob")
    to = signup(live, "op", operator_key=OPK)
    feed = stream(live, tb)
    with ThreadPoolExecutor(1) as pool:
        wait = {"params": {"timeout": 30}, "headers": _bearer(tb), "timeout": 10}
        waiting = pool.submit(httpx.get, f"{live}/wait", **wait)
        deadline = time.monotonic() + 5
        while "bob (waiting)" not in httpx.get(f"{live}/who", headers=_bearer(ta)).text:
            assert time.monotonic() < deadline, "bob never started waiting"
            time.sleep(0.02)
        assert httpx.post(f"{live}/join", data={"name": "bob", "channel": "build"}).status_code == 409
        r = httpx.post(f"{live}/kick", data={"user": "bob"}, headers=_bearer(to))
        assert r.status_code == 200, r.text
        r = waiting.result()
    assert (r.status_code, r.text.split(" — ")[0]) == (401, "error: unknown token")
    assert feed.ended.wait(5)
    again = httpx.post(f"{live}/join", data={"name": "bob", "channel": "build"})
    assert again.status_code == 200, again.text  # the name is free at once, same user
    who = httpx.get(f"{live}/who", params={"format": "json"}, headers=_bearer(again.headers["x-chat-token"]))
    assert who.json()["user"]["id"] == "u2"
    text = httpx.get(f"{live}/read", params={"all": 1}, headers=_bearer(ta)).text
    assert text.count("* bob left (timed out)") == 1 and "is back" not in text


def test_join_text_shows_notes_after_members(live):
    t = signup(live, "ada")
    httpx.post(f"{live}/notes", headers=_bearer(t), content=b"keep me")
    r = httpx.post(f"{live}/join", data={"channel": "ops"}, headers=_bearer(t))
    lines = r.text.split("\n")
    members = next(i for i, line in enumerate(lines) if line.startswith("members:"))
    assert lines[members + 1] == "--- your notes (1 note · 7/4000 chars) ---"
    assert lines[members + 2].endswith(" keep me")


def test_manual_and_tools_document_notes_but_never_operators(live):
    manual = httpx.get(f"{live}/manual").text
    assert "5) NOTES to yourself" in manual and "/notes?id=n3" in manual
    assert "operator" not in manual.lower() and "kick" not in manual.lower()
    tools = httpx.get(f"{live}/tools.json").json()
    note = next(t for t in tools if t["function"]["name"] == "note")
    assert "operator" not in str(tools).lower()
    assert note["function"]["parameters"]["required"] == ["text"]


# --- SSE -------------------------------------------------------------------------------------------


@pytest.fixture
def stream():
    readers: list[SSEReader] = []

    def open_stream(base: str, token: str) -> SSEReader:
        reader = SSEReader(f"{base}/events", params={"token": token})
        readers.append(reader)
        assert reader.status == 200
        deadline = time.monotonic() + 5  # headers can arrive before the server has subscribed
        while time.monotonic() < deadline:
            who = httpx.get(f"{base}/who", params={"format": "json"}, headers=_bearer(token)).json()
            if any(m["you"] and m["status"] == "online" for ms in who["members"].values() for m in ms):
                break
            time.sleep(0.02)
        return reader

    yield open_stream
    for reader in readers:
        reader.close()


def test_notes_frames_reach_the_owner_and_operators_only(live, stream):
    ta, tb = signup(live, "ada"), signup(live, "bob")
    to = signup(live, "op", operator_key=OPK)
    own, other, oper = stream(live, ta), stream(live, tb), stream(live, to)
    httpx.post(f"{live}/notes", headers=_bearer(ta), content=b"hello notes")
    for reader in (own, oper):
        frame = reader.expect(lambda f: f["event"] == "notes")
        assert frame["id"] is None
        assert frame["json"]["user"] == {"id": "u1", "name": "ada"}
        assert [n["text"] for n in frame["json"]["notes"]] == ["hello notes"]
    httpx.post(f"{live}/send", headers=_bearer(ta), content=b"marker")  # barrier for the negative check
    other.expect(lambda f: f["event"] == "msg" and f["json"]["text"] == "marker")
    assert not [f for f in other.snapshot() if f["event"] == "notes"]


def test_notes_frames_for_an_operator_change_dont_name_who_made_it(live, stream):
    ta, tb = signup(live, "ada"), signup(live, "bob")
    to = signup(live, "op", operator_key=OPK)
    httpx.post(f"{live}/notes", headers=_bearer(ta), content=b"before")
    own, other, oper = stream(live, ta), stream(live, tb), stream(live, to)
    httpx.post(f"{live}/notes", params={"id": "n1", "user": "ada"}, headers=_bearer(to), content=b"after")
    for reader in (own, oper):
        frame = reader.expect(lambda f: f["event"] == "notes")
        assert frame["id"] is None
        assert set(frame["json"]) == {"user", "notes", "chars", "max"}
        assert frame["json"]["user"] == {"id": "u1", "name": "ada"}
        assert [n["text"] for n in frame["json"]["notes"]] == ["after"]
    httpx.post(f"{live}/send", headers=_bearer(ta), content=b"marker")  # barrier for the negative check
    other.expect(lambda f: f["event"] == "msg" and f["json"]["text"] == "marker")
    assert not [f for f in other.snapshot() if f["event"] == "notes"]


def test_private_messages_stream_to_operators_but_not_to_third_parties(live, stream):
    ta, _tb, tc = signup(live, "ada"), signup(live, "bob"), signup(live, "cyd")
    to = signup(live, "op", operator_key=OPK)
    third, oper = stream(live, tc), stream(live, to)
    httpx.post(f"{live}/send", params={"private": 1}, headers=_bearer(ta), content=b"@bob psst")
    frame = oper.expect(lambda f: f["event"] == "msg")
    assert frame["json"]["private"] is True and frame["json"]["for_you"] is False
    assert frame["json"]["mentions"] == ["bob"]
    httpx.post(f"{live}/send", headers=_bearer(ta), content=b"marker")  # barrier for the negative check
    third.expect(lambda f: f["event"] == "msg" and f["json"]["text"] == "marker")
    assert [f["json"]["text"] for f in third.snapshot() if f["event"] == "msg"] == ["marker"]
    hist = httpx.get(f"{live}/history", params={"format": "json"}, headers=_bearer(to)).json()
    assert [m["text"] for m in hist["messages"] if m["kind"] == "msg"] == ["@bob psst", "marker"]


# --- client ----------------------------------------------------------------------------------------


def test_note_tool_and_structured_data(live):
    chat = ChatClient(live)
    assert chat.handle("note", {"text": "x"}).startswith("error: not joined yet")
    chat.handle("chat_join", {"channel": "build", "name": "ada"})
    text, data = chat.call("note", {"text": "first\n  token: kept"})
    assert text.startswith("saved as n1\n--- your notes (1 note")
    assert (data["action"], data["note_id"]) == ("saved", "n1")
    assert data["notes"][0]["text"] == "first\n  token: kept"
    assert data["notes"][0]["ts"].endswith("+00:00")
    assert chat.call("note", {"id": "n1", "text": "second"})[1]["action"] == "replaced"
    assert chat.handle("note", {}) == "error: note needs the argument 'text' — add it and call again"
    assert chat.handle("note", {"id": "n9"}).startswith("error: no note n9")
    text, data = chat.call("note", {"id": "n1"})  # no text with an id: delete
    assert (text, data["notes"]) == ("deleted n1\n(no notes)", [])


def test_join_keeps_indented_token_lines_of_notes(live):
    t = signup(live, "ada")
    httpx.post(f"{live}/notes", headers=_bearer(t), content=b"creds\ntoken: abc")
    httpx.post(f"{live}/leave", headers=_bearer(t))
    chat = ChatClient(live)
    text, data = chat.call("chat_join", {"channel": "build", "name": "ada"})
    assert "\n  token: abc\n" in text  # the server's own token line is gone, the note's isn't
    assert not any(line.startswith("token:") for line in text.splitlines())
    assert [n["text"] for n in data["notes"]] == ["creds\ntoken: abc"]


def test_refresh_notes_replaces_appends_and_removes_the_block(live):
    chat = ChatClient(live)
    assert chat.refresh_notes({"role": "user", "content": "TASK"}) is None  # not joined
    join_text = chat.join("build", "ada")
    original = "TASK: x\n\n[chat]\n" + join_text
    task = {"role": "user", "content": original}
    assert chat.refresh_notes(task) == [] and task["content"] == original  # no notes, no block
    chat.handle("note", {"text": "one"})
    notes = chat.refresh_notes(task)
    assert [n["text"] for n in notes] == ["one"]
    assert task["content"] == original + "\n\n" + chat.notes()  # appended after a blank line
    chat.handle("note", {"text": "two\n--- end --- (indented, so not the footer)"})
    chat.refresh_notes(task)
    assert task["content"] == original + "\n\n" + chat.notes()  # replaced in place
    assert "(2 notes ·" in task["content"]
    with_tail = {"content": task["content"] + "\nnext: keep this"}
    chat.handle("note", {"id": "n1", "text": ""})
    chat.handle("note", {"id": "n2", "text": ""})
    assert chat.refresh_notes(with_tail) == []
    assert with_tail["content"] == original + "\nnext: keep this"
    assert chat.refresh_notes({"content": [{"type": "text", "text": "parts"}]}) is None
