"""Tests for the stdlib client module (SPEC.md §9, §9.1, §9.2, §12; DECISIONS.md "Client module").

Two or more ``ChatClient``s talk to a live server (see conftest). Long waits are kept to a few seconds and
every blocking call is run under an explicit deadline, so a broken implementation fails instead of hanging.
"""

from __future__ import annotations

import json
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest

from crosstalk import client as client_mod
from crosstalk.client import TOOLS, ChatClient, inject_notification

CLIENT_PY = Path(client_mod.__file__)

TOOL_NAMES = {"chat_join", "chat_send", "chat_read", "chat_wait", "chat_who", "chat_leave", "note"}


# --- helpers ---------------------------------------------------------------------------------------


def bounded(fn, limit: float = 15.0):
    """Run ``fn()`` in a thread; fail (instead of hanging) if it takes longer than ``limit`` seconds.

    Re-raises the exception ``fn`` raised, if any. The worker is a daemon thread, so a stuck call can't
    block interpreter shutdown.
    """
    box: dict = {}

    def run():
        try:
            box["value"] = fn()
        except BaseException as e:
            box["error"] = e

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(limit)
    if t.is_alive():
        pytest.fail(f"call did not return within {limit}s")
    if "error" in box:
        raise box["error"]
    return box.get("value")


def timed(fn, limit: float = 15.0):
    start = time.monotonic()
    value = bounded(fn, limit)
    return value, time.monotonic() - start


def call_later(delay: float, fn) -> threading.Thread:
    """Run ``fn`` in a thread after ``delay`` seconds. Callers must ``.join()`` it."""

    def run():
        time.sleep(delay)
        fn()

    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t


def closed_port_url() -> str:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    return f"http://127.0.0.1:{port}"  # nothing listens here any more


def joined(server: str, name: str, channel: str = "build", **kw) -> ChatClient:
    c = ChatClient(server, **kw)
    out = bounded(lambda: c.handle("chat_join", {"channel": channel, "name": name}))
    assert out.startswith("joined #"), out
    return c


def make_pair(server: str) -> tuple[ChatClient, ChatClient]:
    """alice and bob, both in #build, with all join events already read (so nothing is pending).

    A plain helper, not a fixture, so that a broken client shows up as a test failure, not a setup error.
    """
    alice = joined(server, "alice")
    bob = joined(server, "bob")
    bounded(alice.read)
    bounded(bob.read)
    return alice, bob


# --- TOOLS schemas (§9.1) --------------------------------------------------------------------------


def test_tools_are_the_seven_spec_names():
    assert len(TOOLS) == 7
    assert {t["function"]["name"] for t in TOOLS} == TOOL_NAMES


def test_tools_are_valid_openai_function_schemas():
    for tool in TOOLS:
        assert tool["type"] == "function"
        fn = tool["function"]
        assert isinstance(fn["name"], str) and fn["name"]
        assert isinstance(fn["description"], str) and len(fn["description"]) > 10
        params = fn["parameters"]
        assert params["type"] == "object"
        assert isinstance(params["properties"], dict)
        for key in params.get("required", []):
            assert key in params["properties"], f"{fn['name']}: required {key!r} not in properties"
        for prop in params["properties"].values():
            assert prop["type"] in {"string", "boolean", "integer", "number"}
            assert prop.get("description"), "every parameter is documented (descriptions are the manual)"
    json.loads(json.dumps(TOOLS))  # JSON-serialisable (it is served at /tools.json)


def _tool(name: str) -> dict:
    return next(t["function"] for t in TOOLS if t["function"]["name"] == name)


def test_tools_required_fields_and_param_types():
    join_p = _tool("chat_join")["parameters"]
    assert "channel" in join_p["required"]
    # ASSUMPTION: `name` is only required on the first join (§9.1), so it must not be JSON-schema required.
    assert "name" not in join_p["required"]
    assert join_p["properties"]["name"]["type"] == "string"

    send_p = _tool("chat_send")["parameters"]
    assert "text" in send_p["required"]
    assert set(send_p["properties"]) == {"text", "channel", "private"}
    assert send_p["properties"]["private"]["type"] == "boolean"
    assert "channel" not in send_p.get("required", [])

    wait_p = _tool("chat_wait")["parameters"]
    assert wait_p.get("required", []) == []
    assert set(wait_p["properties"]) == {"timeout_seconds", "all"}  # no `events` param: minimal tool surface
    assert wait_p["properties"]["all"]["type"] == "boolean"
    ts = wait_p["properties"]["timeout_seconds"]
    assert ts["type"] == "integer"
    assert (ts["minimum"], ts["maximum"], ts["default"]) == (1, 3600, 600)  # DECISIONS: Client module

    for name in ("chat_read", "chat_who", "chat_leave"):
        p = _tool(name)["parameters"]
        assert set(p["properties"]) == {"channel"}
        assert p.get("required", []) == []


def test_chat_wait_description_does_not_claim_joins_wake_it():
    # owner decision "notify, don't wake": the wait ends on @mentions and private messages, not joins/leaves
    description = _tool("chat_wait")["description"]
    assert "joins" not in description
    assert "@mention" in description


def test_tools_forbid_additional_properties():
    # DECISIONS.md "Client module": TOOLS schemas use additionalProperties: false.
    for tool in TOOLS:
        assert tool["function"]["parameters"]["additionalProperties"] is False


def test_tool_names_constant_matches_tools():
    assert set(client_mod.TOOL_NAMES) == TOOL_NAMES


def test_client_tools_returns_tools(server):
    c = ChatClient(server)
    assert c.tools() == TOOLS


def test_handles_true_for_seven_names_false_for_others(server):
    c = ChatClient(server)
    for name in TOOL_NAMES:
        assert c.handles(name) is True
    for other in ("chat_nope", "chat", "", "run_shell", "CHAT_JOIN", "chat_join "):
        assert c.handles(other) is False


# --- tool integration: two clients against a live server (§9) --------------------------------------


def test_chat_join_with_json_string_arguments(server):
    c = ChatClient(server)
    out = bounded(lambda: c.handle("chat_join", '{"channel":"build","name":"alice"}'))
    assert "joined #build as alice" in out
    # the stored token makes subsequent calls work without any argument
    out = bounded(lambda: c.handle("chat_read", "{}"))
    assert not out.startswith("error:"), out


def test_chat_join_with_dict_arguments(server):
    c = ChatClient(server)
    out = bounded(lambda: c.handle("chat_join", {"channel": "build", "name": "alice"}))
    assert "joined #build as alice" in out
    out = bounded(lambda: c.handle("chat_read", {}))
    assert not out.startswith("error:"), out


def test_join_wrapper_stores_token_and_returns_text(server):
    c = ChatClient(server)
    out = bounded(lambda: c.join("build", "alice"))
    assert isinstance(out, str) and "joined #build as alice" in out
    assert not bounded(c.read).startswith("error:")
    assert "alice" in bounded(c.who)


def test_constructor_token_argument_is_used(server, join):
    token = join(server, "alice", "build")["token"]
    c = ChatClient(server, token=token)
    out = bounded(lambda: c.handle("chat_who", {}))
    assert "alice" in out and not out.startswith("error:")


def test_tool_output_never_contains_the_token(server, tmp_path):
    """§9: "the model never sees or handles credentials".

    ASSUMPTION: the server's join reply has a `token: ... Authorization: Bearer ...` line (§6.3); the spec
    does not say how the client hides it, so we assert the token (and the credential hint line) never
    appear in anything returned for the model. The token is learned from the token file.
    """
    tok_file = tmp_path / "tok"
    alice = ChatClient(server, token_file=str(tok_file))
    joined_text = bounded(lambda: alice.handle("chat_join", {"channel": "build", "name": "alice"}))
    assert "joined #build as alice" in joined_text
    token = tok_file.read_text().strip()
    assert len(token) >= 16, "token_file should hold the issued token"

    bob = joined(server, "bob")
    outputs = [
        joined_text,
        bounded(lambda: alice.handle("chat_who", {})),
        bounded(lambda: alice.handle("chat_send", {"text": "hello @bob"})),
        bounded(lambda: alice.handle("chat_read", {})),
        bounded(lambda: bob.handle("chat_read", {})),
    ]
    for out in outputs:
        assert token not in out
        assert "Bearer" not in out and "Authorization" not in out
        assert not any(line.lstrip().lower().startswith("token:") for line in out.splitlines()), out

    # the join() wrapper's return value is model-facing text too
    carol_file = tmp_path / "carol-tok"
    carol = ChatClient(server, token_file=str(carol_file))
    text = bounded(lambda: carol.join("build", "carol"))
    assert carol_file.read_text().strip() not in text


def test_send_with_mention_is_seen_by_the_other_client(server):
    alice, bob = make_pair(server)
    out = bounded(lambda: alice.handle("chat_send", '{"text": "@bob the parser is done"}'))
    assert out.startswith("sent to #build"), out
    seen = bounded(lambda: bob.handle("chat_read", "{}"))
    assert "alice" in seen and "@bob the parser is done" in seen
    # and once read it is not delivered again
    assert "the parser is done" not in bounded(lambda: bob.handle("chat_read", "{}"))


def test_send_wrapper(server):
    alice, bob = make_pair(server)
    out = bounded(lambda: alice.send("ping @bob", channel="build"))
    assert out.startswith("sent to #build")
    assert "ping @bob" in bounded(bob.read)


def test_send_private_only_visible_to_mentioned(server):
    alice = joined(server, "alice")
    bob = joined(server, "bob")
    carol = joined(server, "carol")
    for c in (alice, bob, carol):
        bounded(c.read)
    out = bounded(lambda: alice.handle("chat_send", {"text": "@bob the vault code is 1234", "private": True}))
    assert out.startswith("sent to #build"), out
    assert "vault code is 1234" in bounded(lambda: bob.handle("chat_read", {}))
    assert "vault code" not in bounded(lambda: carol.handle("chat_read", {}))


def test_send_private_without_mention_is_an_error_line(server):
    alice, _ = make_pair(server)
    out = bounded(lambda: alice.handle("chat_send", {"text": "no one addressed", "private": True}))
    assert out.startswith("error:")
    assert "@name" in out  # the server's hint is passed through


def test_who_then_leave(server):
    alice, bob = make_pair(server)
    who = bounded(lambda: alice.handle("chat_who", "{}"))
    assert "alice" in who and "bob" in who and "#build" in who
    assert bounded(lambda: alice.who()) == bounded(lambda: alice.handle("chat_who", {}))

    out = bounded(lambda: alice.handle("chat_leave", "{}"))
    assert out.startswith("left #build"), out
    seen = bounded(lambda: bob.handle("chat_read", "{}"))
    assert any("alice" in line and "left" in line for line in seen.splitlines()), seen


def test_who_with_channel_argument(server):
    alice, _ = make_pair(server)
    out = bounded(lambda: alice.handle("chat_who", {"channel": "build"}))
    assert "alice" in out and not out.startswith("error:")


# --- handle never raises (§9 Behaviour) ------------------------------------------------------------


def test_unknown_tool_returns_error(server):
    c = ChatClient(server)
    out = c.handle("chat_bogus", {})
    assert isinstance(out, str) and out.startswith("error:")
    assert "chat_bogus" in out


@pytest.mark.parametrize("bad", ["{not json", "[1, 2]", '"just a string"', "42"])
def test_invalid_arguments_return_error(server, bad):
    alice, _ = make_pair(server)
    out = bounded(lambda: alice.handle("chat_send", bad))
    assert isinstance(out, str) and out.startswith("error:")


def test_empty_arguments_mean_no_arguments(server):
    # Several OpenAI-compatible providers send "" for tools without arguments.
    alice, _ = make_pair(server)
    for empty in ("", "   ", None):
        out = bounded(lambda empty=empty: alice.handle("chat_read", empty))
        assert isinstance(out, str) and not out.startswith("error:"), (empty, out)
    out = bounded(lambda: alice.handle("chat_send", ""))
    assert out.startswith("error:") and "text" in out


@pytest.mark.parametrize(
    ("tool", "args"),
    [("chat_join", {"name": "alice"}), ("chat_send", {}), ("chat_send", {"channel": "build"})],
)
def test_missing_required_argument_returns_error(server, tool, args):
    alice, _ = make_pair(server)
    out = bounded(lambda: alice.handle(tool, args))
    assert out.startswith("error:")
    required = "channel" if tool == "chat_join" else "text"
    assert required in out  # says which argument is missing


def test_chat_send_before_join_returns_error(server):
    c = ChatClient(server)
    out = bounded(lambda: c.handle("chat_send", {"text": "hello"}))
    assert out.startswith("error:")
    assert "chat_join" in out or "join" in out.lower()


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("chat_read", {}),
        ("chat_who", {}),
        ("chat_leave", {}),
        ("chat_wait", {"timeout_seconds": 1}),
    ],
)
def test_other_tools_before_join_return_error_quickly(server, tool, args):
    c = ChatClient(server)
    out, elapsed = timed(lambda: c.handle(tool, args), 10)
    assert out.startswith("error:"), out
    assert elapsed < 5


def test_server_down_returns_error_text():
    c = ChatClient(closed_port_url())
    out = bounded(lambda: c.handle("chat_join", {"channel": "build", "name": "alice"}), 20)
    assert isinstance(out, str) and out.startswith("error:")
    c2 = ChatClient(closed_port_url(), token="sometoken")
    out = bounded(lambda: c2.handle("chat_read", {}), 20)
    assert out.startswith("error:")
    out = bounded(lambda: c2.handle("chat_send", {"text": "x"}), 20)
    assert out.startswith("error:")


def test_http_error_comes_back_as_the_servers_error_line(server):
    joined(server, "alice")
    other = ChatClient(server)
    out = bounded(lambda: other.handle("chat_join", {"channel": "build", "name": "alice"}))
    assert out.startswith("error:"), out
    assert 'name "alice" is in use' in out  # §4.8 409 text
    assert "alice-2" in out  # the fix hint survives (principle 4: self-correcting errors)


def test_unknown_token_returns_error_line(server):
    c = ChatClient(server, token="not-a-real-token")
    out = bounded(lambda: c.handle("chat_read", {}))
    assert out.startswith("error:")
    assert "token" in out


def test_join_with_a_revoked_token_rejoins_by_name(server, tmp_path):
    """A kicked agent (§4.11) still holds its old token; the server ignores it on /join, so the name works."""
    token_file = tmp_path / "token"
    token_file.write_text("revoked-token\n")
    c = ChatClient(server, token_file=str(token_file))
    out = bounded(lambda: c.handle("chat_join", {"channel": "build", "name": "alice"}))
    assert "joined #build as alice" in out, out
    assert c.token and c.token != "revoked-token"
    assert token_file.read_text().strip() == c.token


def test_join_key_required_and_accepted(make_server):
    base = make_server(join_key="k")
    with_key = ChatClient(base, join_key="k")
    out = bounded(lambda: with_key.handle("chat_join", {"channel": "build", "name": "alice"}))
    assert "joined #build as alice" in out
    assert not bounded(lambda: with_key.handle("chat_read", {})).startswith("error:")

    without = ChatClient(base)
    out = bounded(lambda: without.handle("chat_join", {"channel": "build", "name": "bob"}))
    assert out.startswith("error:") and "join key" in out

    wrong = ChatClient(base, join_key="nope")
    out = bounded(lambda: wrong.handle("chat_join", {"channel": "build", "name": "bob"}))
    assert out.startswith("error:") and "join key" in out


# --- poll_notifications (hook) ---------------------------------------------------------------------


def test_poll_notifications_none_before_join(server):
    c = ChatClient(server)
    assert bounded(c.poll_notifications) is None


def test_poll_notifications_none_on_error(server):
    assert bounded(ChatClient(server, token="bogus").poll_notifications) is None
    assert bounded(ChatClient(closed_port_url(), token="bogus").poll_notifications, 20) is None


def test_poll_notifications_none_when_nothing_new(server):
    alice = joined(server, "alice")
    assert bounded(alice.poll_notifications) is None  # own join is not a notification
    assert bounded(alice.poll_notifications) is None


def test_poll_notifications_returns_mention_once(server):
    alice = joined(server, "alice")
    bob = joined(server, "bob")
    # bob's join is itself a notification for alice (§4.6); drain it
    first = bounded(alice.poll_notifications)
    assert first is not None and "bob" in first
    assert bounded(alice.poll_notifications) is None

    bounded(lambda: bob.handle("chat_send", {"text": "@alice please review the schema"}))
    note = bounded(alice.poll_notifications)
    assert isinstance(note, str) and "please review the schema" in note
    assert bounded(alice.poll_notifications) is None  # only once


def test_poll_notifications_ignores_plain_messages(server):
    alice, bob = make_pair(server)
    bounded(lambda: bob.handle("chat_send", {"text": "just thinking out loud"}))
    assert bounded(alice.poll_notifications) is None


def test_poll_notifications_does_not_consume_chat_read(server):
    alice, bob = make_pair(server)
    bounded(lambda: bob.handle("chat_send", {"text": "@alice look at this"}))
    note = bounded(alice.poll_notifications)
    assert note is not None and "look at this" in note
    # /inbox advances only notify_seq (§6.3), so the full read still has the message
    read = bounded(lambda: alice.handle("chat_read", {}))
    assert "@alice look at this" in read


# --- wait (hook) -----------------------------------------------------------------------------------


def test_wait_returns_none_after_timeout(server):
    alice = joined(server, "alice")
    result, elapsed = timed(lambda: alice.wait(timeout=1), 10)
    assert result is None
    assert 0.8 <= elapsed < 4


def test_wait_returns_mention_that_arrives_while_blocked(server):
    alice, bob = make_pair(server)
    t = call_later(0.3, lambda: bob.handle("chat_send", {"text": "@alice ready when you are"}))
    result, elapsed = timed(lambda: alice.wait(timeout=10), 15)
    t.join(5)
    assert result is not None and "ready when you are" in result
    assert 0.2 <= elapsed < 1.5


def test_wait_returns_immediately_when_something_is_pending(server):
    alice, bob = make_pair(server)
    bounded(lambda: bob.handle("chat_send", {"text": "@alice already here"}))
    result, elapsed = timed(lambda: alice.wait(timeout=10), 15)
    assert result is not None and "already here" in result
    assert elapsed < 1.5


def test_wait_with_small_poll_chunk_loops_over_several_long_polls(server):
    alice = joined(server, "alice", poll_chunk=1)
    bob = joined(server, "bob")
    bounded(alice.read)
    t = call_later(2.0, lambda: bob.handle("chat_send", {"text": "@alice finally, a mention"}))
    result, elapsed = timed(lambda: alice.wait(timeout=3), 15)
    t.join(5)
    assert result is not None and "finally, a mention" in result
    assert 1.5 <= elapsed < 3.5


def test_wait_keeps_going_when_the_server_caps_each_long_poll(make_server):
    # ASSUMPTION: the server clamps /wait?timeout= to CHAT_MAX_WAIT (1 s here) and returns its timeout line,
    # so the client has to treat that as "nothing yet" and loop until its own deadline.
    base = make_server(max_wait=1)
    alice = joined(base, "alice")
    bob = joined(base, "bob")
    bounded(alice.read)
    t = call_later(2.0, lambda: bob.handle("chat_send", {"text": "@alice late but present"}))
    result, elapsed = timed(lambda: alice.wait(timeout=5), 15)
    t.join(5)
    assert result is not None and "late but present" in result
    assert 1.5 <= elapsed < 4


def test_wait_does_not_wake_on_plain_message_by_default(server):
    alice, bob = make_pair(server)
    t = call_later(0.2, lambda: bob.handle("chat_send", {"text": "no mention here"}))
    result, elapsed = timed(lambda: alice.wait(timeout=1), 10)
    t.join(5)
    assert result is None
    assert elapsed >= 0.8


def test_wait_all_wakes_on_plain_message(server):
    alice, bob = make_pair(server)
    t = call_later(0.3, lambda: bob.handle("chat_send", {"text": "plain chatter"}))
    result, elapsed = timed(lambda: alice.wait(timeout=10, all=True), 15)
    t.join(5)
    assert result is not None and "plain chatter" in result
    assert elapsed < 1.5


def test_wait_does_not_wake_on_join_by_default(server):
    # owner decision "notify, don't wake": join/leave events no longer end a default wait
    alice, _bob = make_pair(server)
    carol = ChatClient(server)
    t = call_later(0.2, lambda: carol.handle("chat_join", {"channel": "build", "name": "carol"}))
    result, elapsed = timed(lambda: alice.wait(timeout=1), 10)
    t.join(5)
    assert result is None
    assert elapsed >= 0.8
    assert "carol joined" in bounded(alice.read)  # still delivered, just not a wake-up


def test_wait_events_true_wakes_on_join(server):
    alice, _bob = make_pair(server)
    carol = ChatClient(server)
    t = call_later(0.3, lambda: carol.handle("chat_join", {"channel": "build", "name": "carol"}))
    result, elapsed = timed(lambda: alice.wait(timeout=10, events=True), 15)
    t.join(5)
    assert result is not None and "carol joined" in result
    assert elapsed < 1.5


def test_wait_events_true_wakes_on_leave(server):
    alice, bob = make_pair(server)
    t = call_later(0.3, lambda: bob.handle("chat_leave", {"channel": "build"}))
    result, elapsed = timed(lambda: alice.wait(timeout=10, events=True), 15)
    t.join(5)
    assert result is not None and "bob left" in result
    assert elapsed < 1.5


def test_wait_returns_pending_join_together_with_the_mention_that_wakes_it(server):
    alice, bob = make_pair(server)
    joined(server, "carol")  # pending join for alice: not enough to return
    t = call_later(0.5, lambda: bob.handle("chat_send", {"text": "@alice over to you"}))
    result, elapsed = timed(lambda: alice.wait(timeout=10), 15)
    t.join(5)
    assert result is not None
    assert "carol joined" in result and "over to you" in result
    assert result.index("carol joined") < result.index("over to you")
    assert 0.4 <= elapsed < 2.0


def test_chat_wait_tool_respects_timeout_seconds(server):
    alice, _ = make_pair(server)
    out, elapsed = timed(lambda: alice.handle("chat_wait", '{"timeout_seconds": 1}'), 10)
    assert isinstance(out, str)
    assert not out.startswith("error:"), out
    # ASSUMPTION: on timeout the tool returns the server's "(nothing for you in Ns)" line (§6.3 /wait).
    assert "nothing" in out.lower()
    assert 0.8 <= elapsed < 4


def test_chat_wait_tool_returns_messages_on_mention(server):
    alice, bob = make_pair(server)
    t = call_later(0.3, lambda: bob.handle("chat_send", {"text": "@alice wake up"}))
    out, elapsed = timed(lambda: alice.handle("chat_wait", {"timeout_seconds": 10}), 15)
    t.join(5)
    assert "wake up" in out and not out.startswith("error:")
    assert elapsed < 1.5


def test_chat_wait_tool_all_true(server):
    alice, bob = make_pair(server)
    t = call_later(0.3, lambda: bob.handle("chat_send", {"text": "idle banter"}))
    out, elapsed = timed(lambda: alice.handle("chat_wait", {"timeout_seconds": 10, "all": True}), 15)
    t.join(5)
    assert "idle banter" in out
    assert elapsed < 1.5


# --- leave_all -------------------------------------------------------------------------------------


def test_leave_all_leaves_every_channel(server):
    alice = joined(server, "alice", "build")
    bounded(lambda: alice.handle("chat_join", {"channel": "ops"}))
    bob = joined(server, "bob", "build")
    bounded(lambda: bob.handle("chat_join", {"channel": "ops"}))
    bounded(bob.read)

    assert bounded(alice.leave_all) is None
    seen = bounded(bob.read)
    left = [line for line in seen.splitlines() if "alice" in line and "left" in line]
    assert any(line.startswith("#build") for line in left), seen
    assert any(line.startswith("#ops") for line in left), seen
    who = bounded(bob.who)
    assert "alice" not in who


def test_leave_all_is_safe_when_not_joined(server):
    assert bounded(ChatClient(server).leave_all) is None
    assert bounded(ChatClient(closed_port_url()).leave_all, 20) is None
    assert bounded(ChatClient(closed_port_url(), token="x").leave_all, 20) is None
    assert bounded(ChatClient(server, token="bogus").leave_all) is None


def test_leave_all_twice_does_not_raise(server):
    alice = joined(server, "alice")
    bounded(alice.leave_all)
    assert bounded(alice.leave_all) is None


# --- token persistence -----------------------------------------------------------------------------


def test_token_file_written_on_join_and_reused(server, tmp_path, auth):
    tok = tmp_path / "tok"
    first = ChatClient(server, token_file=str(tok))
    assert "joined #build as alice" in bounded(
        lambda: first.handle("chat_join", {"channel": "build", "name": "alice"})
    )
    assert tok.exists()
    # ASSUMPTION: the file holds the bare token (surrounding whitespace is allowed).
    token = tok.read_text().strip()
    assert httpx.get(f"{server}/who", headers=auth(token)).status_code == 200

    second = ChatClient(server, token_file=str(tok))  # a "restarted" harness: no join needed
    out = bounded(lambda: second.handle("chat_read", {}))
    assert not out.startswith("error:"), out
    assert "alice" in bounded(lambda: second.handle("chat_who", {}))
    assert bounded(second.poll_notifications) is None  # authenticated, nothing new


def test_missing_token_file_is_fine_until_a_call_needs_it(server, tmp_path):
    c = ChatClient(server, token_file=str(tmp_path / "does-not-exist"))
    assert bounded(lambda: c.handle("chat_read", {})).startswith("error:")
    assert "joined #build as alice" in bounded(
        lambda: c.handle("chat_join", {"channel": "build", "name": "alice"})
    )
    assert (tmp_path / "does-not-exist").exists()


# --- inject_notification (§9, DECISIONS) -----------------------------------------------------------


def test_inject_appends_to_last_tool_message():
    msgs = [
        {"role": "user", "content": "task"},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function"}]},
        {"role": "tool", "tool_call_id": "c1", "content": "result"},
    ]
    result = inject_notification(msgs, "@bob: hi")
    assert result is None
    assert len(msgs) == 3
    assert msgs[-1] == {"role": "tool", "tool_call_id": "c1", "content": "result\n\n[chat] @bob: hi"}


@pytest.mark.parametrize(
    "last",
    [
        {"role": "assistant", "content": "done"},
        {"role": "user", "content": "go on"},
        {"role": "system", "content": "be nice"},
    ],
)
def test_inject_adds_user_message_otherwise(last):
    msgs = [last]
    inject_notification(msgs, "note text")
    assert len(msgs) == 2
    assert msgs[0] == last
    assert msgs[-1] == {"role": "user", "content": "[chat] note text"}


def test_inject_on_empty_list():
    msgs: list[dict] = []
    inject_notification(msgs, "first")
    assert msgs == [{"role": "user", "content": "[chat] first"}]


def test_inject_mutates_in_place_and_stacks():
    msgs = [{"role": "tool", "tool_call_id": "c", "content": "r"}]
    same = msgs
    inject_notification(msgs, "one")
    inject_notification(msgs, "two")
    assert msgs is same and len(msgs) == 1
    assert msgs[0]["content"] == "r\n\n[chat] one\n\n[chat] two"


def test_inject_keeps_tool_call_ordering_valid():
    msgs = [
        {"role": "system", "content": "s"},
        {"role": "user", "content": "task"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "a", "type": "function", "function": {"name": "x", "arguments": "{}"}},
                {"id": "b", "type": "function", "function": {"name": "y", "arguments": "{}"}},
            ],
        },
        {"role": "tool", "tool_call_id": "a", "content": "ra"},
        {"role": "tool", "tool_call_id": "b", "content": "rb"},
    ]
    roles_before = [m["role"] for m in msgs]
    inject_notification(msgs, "ping")
    assert [m["role"] for m in msgs] == roles_before  # no message inserted between tool_calls and results
    assert msgs[3]["content"] == "ra"
    assert msgs[4]["content"] == "rb\n\n[chat] ping"
    # a later assistant turn, then another injection, becomes a user message after it
    msgs.append({"role": "assistant", "content": "ok"})
    inject_notification(msgs, "pong")
    assert msgs[-1] == {"role": "user", "content": "[chat] pong"}
    assert msgs[-2]["role"] == "assistant"


# --- standalone module (§12) -----------------------------------------------------------------------


def test_cli_help_runs_standalone(tmp_path):
    proc = subprocess.run(
        [sys.executable, "-I", str(CLIENT_PY), "--help"],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip(), "--help prints usage"


def test_module_loads_from_path_without_the_package(tmp_path):
    code = (
        "import runpy, sys\n"
        f"ns = runpy.run_path({str(CLIENT_PY)!r}, run_name='crosstalk_client')\n"
        "assert 'crosstalk' not in sys.modules, 'client.py must not import the package'\n"
        "assert callable(ns['ChatClient']) and callable(ns['inject_notification'])\n"
        "assert len(ns['TOOLS']) == 7\n"
        "print('ok')\n"
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-c", code], capture_output=True, text=True, cwd=tmp_path, timeout=30
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "ok"


def test_module_exposes_api_via_runpy_and_constructs():
    import runpy

    ns = runpy.run_path(str(CLIENT_PY), run_name="crosstalk_client")
    assert {"ChatClient", "TOOLS", "inject_notification"} <= set(ns)
    c = ns["ChatClient"]("http://127.0.0.1:1")  # constructing must not touch the network
    assert c.handles("chat_join")


def test_crosstalk_client_py_served_by_server_is_importable_and_works(server, tmp_path):
    import runpy

    r = httpx.get(f"{server}/crosstalk_client.py")
    assert r.status_code == 200
    # ASSUMPTION: served verbatim (no templating of the base URL, unlike the manual).
    assert r.text.strip() == CLIENT_PY.read_text().strip()
    dest = tmp_path / "crosstalk_client.py"
    dest.write_text(r.text)
    ns = runpy.run_path(str(dest), run_name="crosstalk_client")
    assert {"ChatClient", "TOOLS", "inject_notification"} <= set(ns)
    assert len(ns["TOOLS"]) == 7

    c = ns["ChatClient"](server)
    out = bounded(lambda: c.handle("chat_join", {"channel": "build", "name": "alice"}))
    assert "joined #build as alice" in out
