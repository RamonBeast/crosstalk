"""HTTP-level API tests against a live server (PLAN.md §6, §8; DECISIONS.md), plus RateLimiter units.

Covers parameter merging, auth, negotiation, text rendering, status line, error paths and limits,
static/public endpoints and the happy paths of join/send/read/history/who/leave/name.
`/wait`, `/inbox`, presence and `/events` live in other files.
"""

from __future__ import annotations

import re
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from crosstalk import client, render
from crosstalk.hub import RateLimiter

TIMEOUT = 10

MISSING_TOKEN = 'error: missing token — send -H "Authorization: Bearer <token>" (get one via POST /join)'
UNKNOWN_TOKEN = (
    "error: unknown token — join again with POST /join (you can reuse your name if you are not active)"
)

EVENT_KEYS = {
    "seq",
    "msg_id",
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


# --- helpers ---------------------------------------------------------------------------------------


def req(method: str, base: str, path: str, token: str | None = None, **kw) -> httpx.Response:
    headers = dict(kw.pop("headers", None) or {})
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return httpx.request(method, f"{base}{path}", headers=headers, timeout=TIMEOUT, **kw)


def get(base: str, path: str, token: str | None = None, **kw) -> httpx.Response:
    return req("GET", base, path, token, **kw)


def post(base: str, path: str, token: str | None = None, **kw) -> httpx.Response:
    return req("POST", base, path, token, **kw)


def signup(base: str, name: str | None, channel: str, token: str | None = None, **extra) -> str:
    """JSON join that must succeed; returns the token (new, or the one passed in)."""
    data = {"channel": channel, **extra}
    if name is not None:
        data["name"] = name
    r = post(base, "/join", token, params={"format": "json"}, data=data)
    assert r.status_code == 200, f"join failed: {r.status_code} {r.text}"
    return r.json().get("token") or token


def drain(base: str, token: str) -> list[dict]:
    r = get(base, "/read", token, params={"format": "json"})
    assert r.status_code == 200, r.text
    return r.json()["messages"]


def room(base: str, channel: str, *names: str) -> list[str]:
    """Everyone joins `channel` in order, then everybody reads away the join noise. Returns tokens."""
    tokens = [signup(base, n, channel) for n in names]
    for t in tokens:
        drain(base, t)
    return tokens


def say(base: str, token: str, text: str, **params) -> httpx.Response:
    return post(base, "/send", token, json={"text": text}, params=params or None)


def lines(r: httpx.Response) -> list[str]:
    return r.text.splitlines()


def read_lines(base: str, token: str, **params) -> list[str]:
    r = get(base, "/read", token, params=params or None)
    assert r.status_code == 200, r.text
    return lines(r)


def read_msgs(base: str, token: str, **params) -> list[dict]:
    r = get(base, "/read", token, params={"format": "json", **params})
    assert r.status_code == 200, r.text
    return r.json()["messages"]


def assert_error(r: httpx.Response, status: int, exact: str | None = None, contains: str | None = None):
    assert r.status_code == status, f"{r.status_code} {r.text}"
    assert r.headers["content-type"].startswith("text/plain")
    body = r.text.strip()
    assert body.startswith("error: "), body
    assert len(body.splitlines()) == 1, body
    if exact is not None:
        assert body == exact
    if contains is not None:
        assert contains in body


@pytest.fixture
def clocked(make_server, clock):
    """Server on the fake clock (starts 2026-10-11 14:00 UTC); presence timeouts off."""
    return make_server(now=clock, presence_timeout=0)


# =================================================================================================
# Parameter merging and body parsing (§6.1)
# =================================================================================================


def test_join_params_from_query_string(server):
    r = post(server, "/join?name=alice&channel=build&format=json")
    assert r.status_code == 200, r.text
    assert r.json()["user"]["name"] == "alice"
    assert r.json()["channel"] == "build"


def test_join_params_from_form_body(server):
    r = post(server, "/join", params={"format": "json"}, data={"name": "alice", "channel": "build"})
    assert r.status_code == 200, r.text
    assert r.json()["user"]["name"] == "alice"
    assert r.json()["channel"] == "build"


def test_join_params_from_json_body(server):
    r = post(server, "/join", params={"format": "json"}, json={"name": "alice", "channel": "build"})
    assert r.status_code == 200, r.text
    assert r.json()["user"]["name"] == "alice"
    assert r.json()["channel"] == "build"


def test_join_params_merge_across_query_and_body(server):
    r = post(server, "/join?channel=build&format=json", data={"name": "alice"})
    assert r.status_code == 200, r.text
    assert (r.json()["user"]["name"], r.json()["channel"]) == ("alice", "build")


def test_join_channel_accepts_hash_prefix_and_is_lowercased(server):
    r = post(server, "/join", params={"format": "json"}, data={"name": "alice", "channel": "#Build"})
    assert r.status_code == 200, r.text
    assert r.json()["channel"] == "build"


def test_send_text_from_json_body(server):
    ta, tb = room(server, "build", "alice", "bob")
    assert say(server, ta, "hello from json").status_code == 200
    assert [m["text"] for m in read_msgs(server, tb)] == ["hello from json"]


def test_send_text_from_form_body(server):
    ta, tb = room(server, "build", "alice", "bob")
    r = post(server, "/send", ta, data={"text": "hello from form & more"})
    assert r.status_code == 200, r.text
    assert [m["text"] for m in read_msgs(server, tb)] == ["hello from form & more"]


def test_send_raw_body_like_curl_data_binary_heredoc(server):
    """`curl --data-binary @-` heredoc: form-urlencoded content-type, unencoded body (§6.1 rule 3)."""
    ta, tb = room(server, "build", "alice", "bob")
    r = post(
        server,
        "/send",
        ta,
        content=b"@bob hi & 100% done\nline2\n",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert r.status_code == 200, r.text
    [m] = read_msgs(server, tb)
    assert m["text"] == "@bob hi & 100% done\nline2"  # one trailing newline stripped, nothing decoded
    assert m["mentions"] == ["bob"]


def test_send_raw_body_plus_and_percent_escapes_not_decoded(server):
    ta, tb = room(server, "build", "alice", "bob")
    post(
        server,
        "/send",
        ta,
        content=b"1+1 is 2, %41 stays, a=b\n",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert [m["text"] for m in read_msgs(server, tb)] == ["1+1 is 2, %41 stays, a=b"]


def test_send_raw_body_that_parses_as_form_without_text_key_falls_through(server):
    ta, tb = room(server, "build", "alice", "bob")
    post(
        server,
        "/send",
        ta,
        content=b"key=value other=thing\n",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert [m["text"] for m in read_msgs(server, tb)] == ["key=value other=thing"]


def test_send_raw_body_strips_exactly_one_trailing_newline(server):
    # ASSUMPTION: "one trailing newline stripped" means nothing else is trimmed, so "\n\n" leaves "\n".
    ta, tb = room(server, "build", "alice", "bob")
    post(
        server,
        "/send",
        ta,
        content=b"word\n\n",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert [m["text"] for m in read_msgs(server, tb)] == ["word\n"]


def test_send_raw_body_text_plain(server):
    ta, tb = room(server, "build", "alice", "bob")
    r = post(server, "/send", ta, content="café & 100% +1\n".encode(), headers={"Content-Type": "text/plain"})
    assert r.status_code == 200, r.text
    assert [m["text"] for m in read_msgs(server, tb)] == ["café & 100% +1"]


def test_send_raw_body_keeps_query_string_params(server):
    """The manual's `send?private=1` with a heredoc body: params from the query, text from the body."""
    ta, tb, tc = room(server, "build", "alice", "bob", "carol")
    r = post(
        server,
        "/send?private=1",
        ta,
        content=b"@bob psst\n",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert r.status_code == 200, r.text
    assert [m["text"] for m in read_msgs(server, tb)] == ["@bob psst"]
    assert read_msgs(server, tc) == []


@pytest.mark.parametrize("value", ["1", "true", "yes"])
def test_private_true_spellings(server, value):
    ta, tb, tc = room(server, "build", "alice", "bob", "carol")
    r = say(server, ta, "@bob psst", private=value, format="json")
    assert r.status_code == 200, r.text
    assert r.json()["sent"]["private"] is True
    assert [m["text"] for m in read_msgs(server, tb)] == ["@bob psst"]
    assert read_msgs(server, tc) == []


@pytest.mark.parametrize("value", ["0", "false", "no"])
def test_private_false_spellings(server, value):
    ta, _tb, tc = room(server, "build", "alice", "bob", "carol")
    r = say(server, ta, "@bob not secret", private=value, format="json")
    assert r.status_code == 200, r.text
    assert r.json()["sent"]["private"] is False
    assert [m["text"] for m in read_msgs(server, tc)] == ["@bob not secret"]


def test_private_flag_in_form_and_json_bodies(server):
    ta, tb, tc = room(server, "build", "alice", "bob", "carol")
    assert post(server, "/send", ta, data={"text": "@bob one", "private": "yes"}).status_code == 200
    assert post(server, "/send", ta, json={"text": "@bob two", "private": True}).status_code == 200
    assert [m["text"] for m in read_msgs(server, tb)] == ["@bob one", "@bob two"]
    assert read_msgs(server, tc) == []


# =================================================================================================
# Auth (§6.1)
# =================================================================================================


def test_missing_token_is_401_with_exact_hint(server):
    r = get(server, "/read")
    assert_error(r, 401, exact=MISSING_TOKEN)


def test_unknown_token_is_401_with_exact_hint(server):
    r = get(server, "/read", "not-a-real-token")
    assert_error(r, 401, exact=UNKNOWN_TOKEN)


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/send"),
        ("GET", "/read"),
        ("GET", "/inbox"),
        ("GET", "/who"),
        ("GET", "/history"),
        ("POST", "/leave"),
        ("POST", "/name"),
    ],
)
def test_authenticated_endpoints_reject_missing_and_unknown_tokens(server, method, path):
    assert_error(req(method, server, path, json={"text": "x"}), 401, exact=MISSING_TOKEN)
    assert_error(req(method, server, path, "bogus", json={"text": "x"}), 401, exact=UNKNOWN_TOKEN)


def test_token_query_param_works_instead_of_header(server):
    ta, tb = room(server, "build", "alice", "bob")
    say(server, ta, "hi")
    r = get(server, "/read", params={"token": tb, "format": "json"})
    assert r.status_code == 200, r.text
    assert [m["text"] for m in r.json()["messages"]] == ["hi"]


def test_token_query_param_works_on_post_too(server):
    ta, tb = room(server, "build", "alice", "bob")
    r = post(server, "/send", params={"token": ta}, json={"text": "via query token"})
    assert r.status_code == 200, r.text
    assert [m["text"] for m in read_msgs(server, tb)] == ["via query token"]


def test_unknown_token_in_query_param_is_401(server):
    assert_error(get(server, "/read", params={"token": "nope"}), 401, exact=UNKNOWN_TOKEN)


# =================================================================================================
# Content negotiation (§6.1)
# =================================================================================================


def test_default_response_is_text_plain(server):
    (ta,) = room(server, "build", "alice")
    for path in ("/read", "/who", "/history"):
        r = get(server, path, ta)
        assert r.status_code == 200, r.text
        assert r.headers["content-type"].startswith("text/plain"), path
        assert "charset=utf-8" in r.headers["content-type"].lower()


def test_join_default_response_is_text_plain(server):
    r = post(server, "/join", data={"name": "alice", "channel": "build"})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/plain")


def test_format_json_query_gives_json(server):
    (ta,) = room(server, "build", "alice")
    r = get(server, "/read", ta, params={"format": "json"})
    assert r.headers["content-type"].startswith("application/json")
    assert r.json() == {"messages": [], "more": 0, "text": "(no new messages)"}


def test_accept_application_json_gives_json(server):
    (ta,) = room(server, "build", "alice")
    r = get(server, "/read", ta, headers={"Accept": "application/json"})
    assert r.headers["content-type"].startswith("application/json")
    assert r.json() == {"messages": [], "more": 0, "text": "(no new messages)"}


def test_curl_accept_star_gives_text(server):
    (ta,) = room(server, "build", "alice")
    r = get(server, "/read", ta, headers={"Accept": "*/*"})
    assert r.headers["content-type"].startswith("text/plain")


def test_errors_in_json_have_error_and_hint(server):
    r = get(server, "/read", params={"format": "json"})
    assert r.status_code == 401
    assert r.headers["content-type"].startswith("application/json")
    assert r.json() == {
        "error": "missing token",
        "hint": 'send -H "Authorization: Bearer <token>" (get one via POST /join)',
    }


def test_errors_in_json_via_accept_header(server):
    r = get(server, "/read", "bogus", headers={"Accept": "application/json"})
    assert r.status_code == 401
    body = r.json()
    assert set(body) == {"error", "hint"}
    assert body["error"] == "unknown token"
    assert body["hint"].startswith("join again with POST /join")


def test_errors_in_text_start_with_error_and_split_hint_with_em_dash(server):
    (ta,) = room(server, "build", "alice")
    r = get(server, "/history", ta, params={"channel": "ops"})  # not a member
    assert_error(r, 403, contains=" — ")


# =================================================================================================
# Text formats (§6.4, §6.3, DECISIONS)
# =================================================================================================


def test_message_line_format_is_channel_time_name_text_in_utc(clocked):
    ta, tb = room(clocked, "build", "alice", "bob")
    say(clocked, ta, "hello there")
    assert read_lines(clocked, tb) == ["#build 14:00 m-000003 alice: hello there"]


def test_message_time_follows_clock_within_the_same_day(clocked, clock):
    ta, tb = room(clocked, "build", "alice", "bob")
    clock.advance(5 * 3600 + 7 * 60)  # 19:07
    say(clocked, ta, "later")
    assert read_lines(clocked, tb) == ["#build 19:07 m-000003 alice: later"]


def test_multiline_message_continuation_lines_are_indented_two_spaces(clocked):
    ta, tb = room(clocked, "build", "alice", "bob")
    say(clocked, ta, "line1\nline2\nline3")
    assert read_lines(clocked, tb) == ["#build 14:00 m-000003 alice: line1", "  line2", "  line3"]


def test_private_message_has_private_marker(clocked):
    ta, tb = room(clocked, "build", "alice", "bob")
    say(clocked, ta, "@bob the token is in the vault", private=1)
    assert read_lines(clocked, tb) == [
        "#build 14:00 m-000003 alice (private): @bob the token is in the vault"
    ]


def test_system_line_joined(clocked):
    (ta,) = room(clocked, "build", "alice")
    signup(clocked, "bob", "build")
    assert read_lines(clocked, ta) == ["#build 14:00 * bob joined"]


def test_system_line_left(clocked):
    ta, tb = room(clocked, "build", "alice", "bob")
    assert post(clocked, "/leave", tb).status_code == 200
    assert read_lines(clocked, ta) == ["#build 14:00 * bob left"]


def test_system_line_renamed(clocked):
    ta, tb = room(clocked, "build", "alice", "bob")
    assert post(clocked, "/name", tb, data={"name": "bobby"}).status_code == 200
    assert read_lines(clocked, ta) == ["#build 14:00 * bob is now bobby"]


def test_old_events_use_month_day_format(clocked, clock):
    """A single event older than 24 h at read time gets `MM-DD HH:MM` (§6.4)."""
    ta, tb = room(clocked, "build", "alice", "bob")
    say(clocked, ta, "old news")
    clock.advance(25 * 3600)
    assert read_lines(clocked, tb) == ["#build 10-11 14:00 m-000003 alice: old news"]


def test_events_spanning_two_utc_days_all_use_month_day_format(clocked, clock):
    clock.set(datetime(2026, 10, 11, 23, 50, tzinfo=UTC))
    ta, tb = room(clocked, "build", "alice", "bob")
    say(clocked, ta, "before midnight")
    clock.advance(20 * 60)  # 00:10 next day, well under 24 h later
    say(clocked, ta, "after midnight")
    assert read_lines(clocked, tb) == [
        "#build 10-11 23:50 m-000003 alice: before midnight",
        "#build 10-12 00:10 m-000004 alice: after midnight",
    ]


def test_events_within_one_day_keep_short_format_even_if_hours_apart(clocked, clock):
    ta, tb = room(clocked, "build", "alice", "bob")
    say(clocked, ta, "morning")
    clock.advance(6 * 3600)
    say(clocked, ta, "evening")
    assert read_lines(clocked, tb) == [
        "#build 14:00 m-000003 alice: morning",
        "#build 20:00 m-000004 alice: evening",
    ]


def test_old_events_month_day_format_in_history_too(clocked, clock):
    ta, tb = room(clocked, "build", "alice", "bob")
    say(clocked, ta, "old news")
    clock.advance(25 * 3600)
    r = get(clocked, "/history", tb)
    assert "#build 10-11 14:00 m-000003 alice: old news" in lines(r)


def test_first_join_text_reply(clocked):
    tb = signup(clocked, "bob", "build")
    say(clocked, tb, "starting on the parser")
    r = post(clocked, "/join", data={"name": "alice", "channel": "build"})
    assert r.status_code == 200, r.text
    ls = lines(r)
    assert re.fullmatch(r"joined #build as alice \(id u\d+\)", ls[0])
    token_line = next(line for line in ls if line.startswith("token: "))
    token = token_line.split()[1]
    assert f'-H "Authorization: Bearer {token}"' in token_line
    assert "members: alice (you), bob (active)" in ls
    assert ls.index("members: alice (you), bob (active)") < ls.index("--- last messages ---")
    assert ls.index("--- last messages ---") < ls.index("#build 14:00 m-000002 bob: starting on the parser")
    assert ls.index("#build 14:00 m-000002 bob: starting on the parser") < ls.index("--- end ---")
    assert ls[-1] == "next: POST /send to talk · GET /wait to wait for @mentions · GET /manual for help"
    # the printed token really works
    assert get(clocked, "/who", token).status_code == 200


def test_join_text_reply_lines_without_prior_history(server):
    r = post(server, "/join", data={"name": "alice", "channel": "build"})
    ls = lines(r)
    assert ls[0].startswith("joined #build as alice (id u")
    assert any(line.startswith("token: ") for line in ls)
    assert any(line.startswith("members: ") and "alice (you)" in line for line in ls)


def test_join_json_reply_shape_and_token_only_when_issued(server):
    r = post(server, "/join", params={"format": "json"}, data={"name": "alice", "channel": "build"})
    data = r.json()
    assert {"user", "token", "channel", "members", "messages", "more"} <= set(data)
    assert re.fullmatch(r"u\d+", data["user"]["id"])
    assert data["user"]["name"] == "alice"
    assert data["channel"] == "build"
    assert isinstance(data["token"], str) and data["token"]
    # joining again with the token issues no new token
    again = post(server, "/join", data["token"], params={"format": "json"}, data={"channel": "build"})
    assert again.status_code == 200, again.text
    assert "token" not in again.json()


def test_idempotent_join_text_reply(server):
    ta, tb = room(server, "build", "alice", "bob")
    r = post(server, "/join", ta, data={"channel": "build"})
    assert r.status_code == 200, r.text
    ls = lines(r)
    assert re.fullmatch(r"already in #build as alice \(id u\d+\)", ls[0])
    assert not any(line.startswith("token: ") for line in ls)
    assert read_msgs(server, tb) == []  # no join event emitted


def test_join_second_channel_with_token_and_different_name_adds_note(server):
    (ta,) = room(server, "build", "alice")
    r = post(server, "/join", ta, data={"channel": "ops", "name": "zed"})
    assert r.status_code == 200, r.text
    ls = lines(r)
    assert ls[0].startswith("joined #ops as alice (id u")
    assert "note: you are alice; use POST /name to rename" in ls
    assert not any(line.startswith("token: ") for line in ls)


def test_send_reply_starts_with_sent_to_channel(server):
    ta, _tb = room(server, "build", "alice", "bob")
    r = say(server, ta, "hi")
    assert r.status_code == 200
    assert lines(r) == ["sent to #build as m-000003"]


def test_send_reply_notes_unknown_mention_with_members(server):
    ta, _tb, _tc = room(server, "build", "alice", "bob", "carol")
    r = say(server, ta, "@bobb are you there?")
    assert lines(r)[:2] == [
        "sent to #build as m-000004",
        "note: @bobb is not in #build (members: alice, bob, carol)",
    ]


def test_send_reply_notes_several_unknown_mentions(server):
    ta, _tb = room(server, "build", "alice", "bob")
    r = say(server, ta, "@x and @y please")
    assert lines(r)[:2] == [
        "sent to #build as m-000003",
        "note: @x, @y are not in #build (members: alice, bob)",
    ]


def test_known_mentions_case_insensitive_and_emails_do_not_trigger_note(server):
    ta, _tb = room(server, "build", "alice", "bob")
    r = say(server, ta, "@BOB mail me at a@example.com")
    assert lines(r) == ["sent to #build as m-000003"]


def test_send_json_reply_shape(server):
    ta, _tb = room(server, "build", "alice", "bob")
    r = say(server, ta, "@bobb hi", format="json")
    data = r.json()
    assert {"sent", "unknown_mentions", "messages", "more"} <= set(data)
    assert data["sent"]["text"] == "@bobb hi"
    assert data["sent"]["kind"] == "msg"
    # ASSUMPTION: unknown_mentions holds the names (with or without a leading '@').
    assert [m.lstrip("@") for m in data["unknown_mentions"]] == ["bobb"]
    assert data["messages"] == []
    assert data["more"] == 0


def test_msg_id_is_seq_based_unique_across_channels_and_null_for_system_events(server):
    ta, tb = room(server, "build", "alice", "bob")
    signup(server, None, "ops", token=ta)
    signup(server, None, "ops", token=tb)
    drain(server, tb)
    posts = [("one", "build"), ("two", "ops"), ("three", "build")]
    sent = [say(server, ta, text, channel=ch, format="json").json()["sent"] for text, ch in posts]
    assert [m["msg_id"] for m in sent] == [f"m-{m['seq']:06d}" for m in sent]
    assert len({m["msg_id"] for m in sent}) == 3
    post(server, "/leave", ta, data={"channel": "ops"})
    got = read_msgs(server, tb)
    assert [(m["text"], m["msg_id"]) for m in got if m["kind"] == "msg"] == [
        (m["text"], m["msg_id"]) for m in sent
    ]
    (left,) = [m for m in got if m["kind"] == "leave"]
    assert left["msg_id"] is None


def test_msg_id_text_matches_json_and_grows_past_six_digits(server):
    ta, tb = room(server, "build", "alice", "bob")
    r = say(server, ta, "hi")
    msg_id = lines(r)[0].removeprefix("sent to #build as ")
    (m,) = read_msgs(server, tb)
    assert m["msg_id"] == msg_id
    assert render.msg_id(41) == "m-000041"
    assert render.msg_id(1234567) == "m-1234567"


def test_send_catches_up_on_other_peoples_messages_and_excludes_own(clocked):
    ta, tb, tc = room(clocked, "build", "alice", "bob", "carol")
    say(clocked, tb, "@alice hi")
    say(clocked, tc, "yo")
    r = say(clocked, ta, "ok")
    assert lines(r) == [
        "sent to #build as m-000006",
        "#build 14:00 m-000004 bob: @alice hi",
        "#build 14:00 m-000005 carol: yo",
    ]
    # the catch-up advanced the cursors
    assert read_lines(clocked, ta) == ["(no new messages)"]


def test_send_catchup_limit_reports_more_unread(make_server, clock):
    base = make_server(now=clock, presence_timeout=0, catchup_limit=2)
    ta, tb = room(base, "build", "alice", "bob")
    for text in ("m1", "m2", "m3"):
        say(base, tb, text)
    r = say(base, ta, "ok")
    assert lines(r) == [
        "sent to #build as m-000006",
        "#build 14:00 m-000003 bob: m1",
        "#build 14:00 m-000004 bob: m2",
        "(1 more unread — GET /read again)",
    ]


def test_read_empty_says_no_new_messages(server):
    (ta,) = room(server, "build", "alice")
    r = get(server, "/read", ta)
    assert r.status_code == 200
    assert r.text.strip() == "(no new messages)"


def test_read_with_more_unread_hint_then_second_read_finishes(clocked):
    ta, tb = room(clocked, "build", "alice", "bob")
    for text in ("m1", "m2", "m3"):
        say(clocked, tb, text)
    assert read_lines(clocked, ta, limit=2) == [
        "#build 14:00 m-000003 bob: m1",
        "#build 14:00 m-000004 bob: m2",
        "(1 more unread — GET /read again)",
    ]
    assert read_lines(clocked, ta) == ["#build 14:00 m-000005 bob: m3"]
    assert read_lines(clocked, ta) == ["(no new messages)"]


def test_read_limit_is_clamped_not_rejected(server):
    ta, tb = room(server, "build", "alice", "bob")
    say(server, tb, "m1")
    say(server, tb, "m2")
    r = get(server, "/read", ta, params={"limit": 0, "format": "json"})
    assert r.status_code == 200, r.text
    assert len(r.json()["messages"]) == 1
    assert r.json()["more"] == 1
    assert get(server, "/read", ta, params={"limit": 100000}).status_code == 200


# =================================================================================================
# Status line (§6.1)
# =================================================================================================


def _who(base, tok):
    return get(base, "/who", tok)


def _history(base, tok):
    return get(base, "/history", tok)


def _rename(base, tok):
    return post(base, "/name", tok, data={"name": "alicia"})


STATUS_ENDPOINTS = [("who", _who), ("history", _history), ("name", _rename)]


@pytest.mark.parametrize(("label", "call"), STATUS_ENDPOINTS, ids=[e[0] for e in STATUS_ENDPOINTS])
def test_status_line_when_messages_unread(server, label, call):
    tb, ta = room(server, "build", "bob", "alice")
    say(server, tb, "one")
    say(server, tb, "two")
    r = call(server, ta)
    assert r.status_code == 200, r.text
    assert lines(r)[-1] == "(2 unread in #build — GET /read)"


@pytest.mark.parametrize(("label", "call"), STATUS_ENDPOINTS, ids=[e[0] for e in STATUS_ENDPOINTS])
def test_status_line_counts_messages_for_you(server, label, call):
    tb, ta = room(server, "build", "bob", "alice")
    say(server, tb, "@alice ping")
    say(server, tb, "plain")
    r = call(server, ta)
    assert lines(r)[-1] == "(2 unread in #build, 1 for you — GET /read)"


@pytest.mark.parametrize(("label", "call"), STATUS_ENDPOINTS, ids=[e[0] for e in STATUS_ENDPOINTS])
def test_no_status_line_when_nothing_unread(server, label, call):
    _tb, ta = room(server, "build", "bob", "alice")
    r = call(server, ta)
    assert r.status_code == 200, r.text
    assert not any("unread" in line for line in lines(r))


def test_leave_reply_ends_with_status_line_for_other_channels(server):
    tb, ta = room(server, "build", "bob", "alice")
    signup(server, None, "ops", token=ta)
    drain(server, ta)
    say(server, tb, "one")
    say(server, tb, "two")
    r = post(server, "/leave", ta, data={"channel": "ops"})
    assert r.status_code == 200, r.text
    # ASSUMPTION: unread is counted over the channels still active after leaving.
    assert lines(r) == ["left #ops", "(2 unread in #build — GET /read)"]


def test_leave_reply_has_no_status_line_when_nothing_unread(server):
    (ta,) = room(server, "build", "alice")
    r = post(server, "/leave", ta)
    assert lines(r) == ["left #build"]


def test_status_line_lists_several_channels(server):
    tb, ta = room(server, "build", "bob", "alice")
    signup(server, None, "ops", token=ta)
    signup(server, None, "ops", token=tb)
    drain(server, ta)
    drain(server, tb)
    say(server, tb, "b1", channel="build")
    say(server, tb, "b2", channel="build")
    say(server, tb, "o1", channel="ops")
    r = _who(server, ta)
    assert lines(r)[-1] == "(2 unread in #build, 1 in #ops — GET /read)"


# =================================================================================================
# Errors and limits (§6.1, DECISIONS "Status codes")
# =================================================================================================


def test_send_without_channel_when_in_several_is_400(server):
    (ta,) = room(server, "build", "alice")
    signup(server, None, "ops", token=ta)
    r = say(server, ta, "hi")
    assert_error(r, 400, exact="error: you are in #build, #ops — add channel=<name>")


def test_send_with_channel_works_when_in_several(server):
    ta, tb = room(server, "build", "alice", "bob")
    signup(server, None, "ops", token=ta)
    r = say(server, ta, "to build", channel="build")
    assert r.status_code == 200, r.text
    assert lines(r)[0] == "sent to #build as m-000004"
    assert [m["text"] for m in read_msgs(server, tb)] == ["to build"]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"json": {"text": ""}},
        {"json": {"text": "   \n\t"}},
        {"data": {"text": "  "}},
        {"content": b"\n", "headers": {"Content-Type": "text/plain"}},
        {"content": b"", "headers": {"Content-Type": "text/plain"}},
    ],
    ids=["json-empty", "json-whitespace", "form-whitespace", "raw-newline-only", "raw-empty"],
)
def test_empty_or_whitespace_text_is_400(server, kwargs):
    (ta,) = room(server, "build", "alice")
    r = post(server, "/send", ta, **kwargs)
    assert_error(r, 400)


def test_private_without_mention_is_400(server):
    ta, _tb = room(server, "build", "alice", "bob")
    r = say(server, ta, "no mention here", private=1)
    assert_error(r, 400, exact="error: private messages need at least one @name of a channel member")
    j = say(server, ta, "no mention here", private=1, format="json")
    assert j.status_code == 400
    assert j.json() == {"error": "private messages need at least one @name of a channel member", "hint": None}


def test_private_mentioning_only_a_non_member_is_400(server):
    ta, _tb = room(server, "build", "alice", "bob")
    r = say(server, ta, "@ghost boo", private=1)
    assert_error(r, 400, exact="error: private messages need at least one @name of a channel member")


def test_private_with_at_all_is_400(server):
    ta, _tb = room(server, "build", "alice", "bob")
    r = say(server, ta, "@all @bob secret", private=1)
    assert_error(r, 400)


def test_failed_private_send_stores_nothing(server):
    ta, tb = room(server, "build", "alice", "bob")
    say(server, ta, "no mention", private=1)
    assert read_msgs(server, tb) == []


@pytest.mark.parametrize(
    ("method", "path", "kwargs"),
    [
        ("POST", "/send", {"json": {"text": "hi"}, "params": {"channel": "ops"}}),
        ("GET", "/read", {"params": {"channel": "ops"}}),
        ("GET", "/history", {"params": {"channel": "ops"}}),
        ("GET", "/who", {"params": {"channel": "ops"}}),
        ("POST", "/leave", {"data": {"channel": "ops"}}),
    ],
)
def test_naming_a_channel_you_are_not_in_is_403(server, method, path, kwargs):
    (ta,) = room(server, "build", "alice")
    signup(server, "bob", "ops")
    r = req(method, server, path, ta, **kwargs)
    assert_error(r, 403, exact="error: you are not in #ops — POST /join -d channel=ops first")


def test_send_after_leaving_the_channel_is_403(server):
    _ta, tb = room(server, "build", "alice", "bob")
    post(server, "/leave", tb)
    r = say(server, tb, "still here?", channel="build")
    assert_error(r, 403, contains="you are not in #build")


def test_name_in_use_is_409(server):
    room(server, "build", "alice")
    r = post(server, "/join", data={"name": "alice", "channel": "build"})
    assert_error(r, 409, exact='error: name "alice" is in use — pick another, e.g. "alice-2"')


def test_name_in_use_json_error_and_hint(server):
    room(server, "build", "alice")
    r = post(server, "/join", params={"format": "json"}, data={"name": "alice", "channel": "build"})
    assert r.status_code == 409
    assert r.json() == {"error": 'name "alice" is in use', "hint": 'pick another, e.g. "alice-2"'}


def test_name_in_use_message_shows_requested_name_as_written(server):
    room(server, "build", "alice")
    r = post(server, "/join", data={"name": "ALICE", "channel": "build"})
    assert_error(r, 409, exact='error: name "ALICE" is in use — pick another, e.g. "ALICE-2"')


def test_name_in_use_is_case_insensitive(server):
    room(server, "build", "alice")
    r = post(server, "/join", data={"name": "ALICE", "channel": "build"})
    assert r.status_code == 409, r.text


def test_rename_to_taken_name_is_409(server):
    _ta, tb = room(server, "build", "alice", "bob")
    r = post(server, "/name", tb, data={"name": "Alice"})
    assert r.status_code == 409, r.text
    assert r.text.startswith("error: ")


@pytest.mark.parametrize("name", ["bad name", "-dash", "x" * 25, "all", "System", "me", "bob!"])
def test_invalid_or_reserved_names_are_400(server, name):
    r = post(server, "/join", data={"name": name, "channel": "build"})
    assert_error(r, 400)


@pytest.mark.parametrize("name", ["a", "A-1_b", "x" * 24, "9lives"])
def test_valid_names_are_accepted(server, name):
    r = post(server, "/join", params={"format": "json"}, data={"name": name, "channel": "build"})
    assert r.status_code == 200, r.text
    assert r.json()["user"]["name"] == name


def test_join_without_name_or_channel_is_400(server):
    assert_error(post(server, "/join", data={"channel": "build"}), 400)
    assert_error(post(server, "/join", data={"name": "alice"}), 400)


@pytest.mark.parametrize("channel", ["bad channel", "-x", "x" * 33, "UPPER case"])
def test_invalid_channel_names_are_400(server, channel):
    r = post(server, "/join", data={"name": "alice", "channel": channel})
    assert_error(r, 400)


def test_rename_to_invalid_name_is_400(server):
    (ta,) = room(server, "build", "alice")
    assert_error(post(server, "/name", ta, data={"name": "bad name"}), 400)
    assert_error(post(server, "/name", ta), 400)


def test_message_too_long_is_413_with_exact_hint(make_server):
    base = make_server(max_message=10)
    ta, tb = room(base, "build", "alice", "bob")
    r = say(base, ta, "x" * 11)
    assert_error(r, 413, exact="error: message too long (11 > 10 chars) — post a file path instead")
    assert read_msgs(base, tb) == []
    # exactly at the limit is fine
    assert say(base, ta, "x" * 10).status_code == 200


def test_rate_limit_429_on_fourth_send(make_server):
    base = make_server(rate_limit=3)
    ta, tb = room(base, "build", "alice", "bob")
    for i in range(3):
        assert say(base, ta, f"m{i}").status_code == 200
    r = say(base, ta, "m3")
    assert_error(r, 429, exact="error: slow down — max 3 messages/minute")
    # the rejected message was not posted
    assert [m["text"] for m in read_msgs(base, tb)] == ["m0", "m1", "m2"]


def test_rate_limit_is_per_user_and_only_counts_sends(make_server):
    base = make_server(rate_limit=2)
    ta, tb = room(base, "build", "alice", "bob")
    assert say(base, ta, "a1").status_code == 200
    assert say(base, ta, "a2").status_code == 200
    assert say(base, ta, "a3").status_code == 429
    assert get(base, "/read", ta).status_code == 200  # reading is never limited
    assert get(base, "/who", ta).status_code == 200
    assert say(base, tb, "b1").status_code == 200  # another user has their own window


def test_rate_limit_window_slides_with_injected_window(make_server):
    # rate_window is a test knob (DECISIONS): a 1 s window lets the sender recover quickly.
    base = make_server(rate_limit=1, rate_window=1.0)
    (ta,) = room(base, "build", "alice")
    assert say(base, ta, "first").status_code == 200
    assert say(base, ta, "second").status_code == 429
    time.sleep(1.2)
    assert say(base, ta, "third").status_code == 200


def test_join_key_required_to_join(make_server):
    base = make_server(join_key="k")
    r = post(base, "/join", data={"name": "alice", "channel": "build"})
    assert_error(r, 403, exact="error: join key required — add key=<key>")
    r = post(base, "/join", data={"name": "alice", "channel": "build", "key": "wrong"})
    assert_error(r, 403, exact="error: join key required — add key=<key>")
    ok = post(
        base, "/join", params={"format": "json"}, data={"name": "alice", "channel": "build", "key": "k"}
    )
    assert ok.status_code == 200, ok.text
    assert get(base, "/health", params={"format": "json"}).json() == {"ok": True, "join_key_required": True}


def test_join_key_accepted_from_query_and_json_body(make_server):
    base = make_server(join_key="k")
    assert (
        post(base, "/join?key=k&format=json", data={"name": "alice", "channel": "build"}).status_code == 200
    )
    r = post(base, "/join", params={"format": "json"}, json={"name": "bob", "channel": "build", "key": "k"})
    assert r.status_code == 200, r.text


def test_join_key_not_needed_by_existing_token_holder(make_server):
    base = make_server(join_key="k")
    ta = signup(base, "alice", "build", key="k")
    r = post(base, "/join", ta, params={"format": "json"}, data={"channel": "ops"})
    assert r.status_code == 200, r.text


@pytest.mark.parametrize(
    ("method", "path", "must_mention"),
    [
        ("GET", "/send", "/send"),
        ("GET", "/join", "/join"),
        ("GET", "/leave", "/leave"),
        ("GET", "/name", "/name"),
        ("POST", "/read", "/read"),
        ("POST", "/who", "/who"),
        ("POST", "/history", "/history"),
    ],
)
def test_wrong_method_is_405_with_correct_form_in_hint(server, method, path, must_mention):
    r = req(method, server, path)
    assert_error(r, 405, contains=must_mention)
    # ASSUMPTION: the hint shows the right usage, naming the right HTTP method or a curl command.
    right = "POST" if method == "GET" else "GET"
    assert right in r.text or "curl" in r.text


def test_wrong_method_405_in_json_has_error_and_hint(server):
    r = get(server, "/send", params={"format": "json"})
    assert r.status_code == 405
    assert set(r.json()) == {"error", "hint"}


def test_unknown_path_is_404_with_manual_hint(server):
    r = get(server, "/nope")
    assert_error(r, 404, contains="/manual")


def test_unknown_path_404_in_json(server):
    r = get(server, "/nope", headers={"Accept": "application/json"})
    assert r.status_code == 404
    assert set(r.json()) == {"error", "hint"}
    assert "/manual" in r.json()["hint"]


# =================================================================================================
# Static and public endpoints (§6.2, §8, §9)
# =================================================================================================


def test_root_with_html_accept_serves_the_ui(server):
    r = get(server, "/", headers={"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    assert "<html" in r.text.lower()


def test_root_with_curl_accept_serves_the_manual(server):
    r = get(server, "/", headers={"Accept": "*/*"})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/plain")
    assert r.text == get(server, "/manual").text
    assert "<html" not in r.text.lower()


def test_ui_endpoint_serves_html(server):
    r = get(server, "/ui")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    assert "<html" in r.text.lower()


def test_manual_is_text_with_base_url_filled_in(server):
    r = get(server, "/manual")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/plain")
    assert "{BASE}" not in r.text
    assert server in r.text
    for path in ("/join", "/send", "/read", "/wait"):
        assert f"{server}{path}" in r.text, path


def _manual_wait_section(text: str) -> str:
    """The manual's "4) WAIT" section: from its heading line up to the next numbered section."""
    start = text.index("4) WAIT")
    end = text.index("5) ", start)
    return text[start:end]


def test_manual_says_wait_wakes_on_mentions_and_events_param_for_joins(server):
    # owner decision "notify, don't wake": /wait wakes on @mentions, private messages and @all;
    # joins and leaves only with &events=1
    section = _manual_wait_section(get(server, "/manual").text)
    assert "@mention" in section
    assert "private" in section
    assert "@all" in section
    assert "&all=1" in section
    assert "&events=1" in section
    # the &events=1 hint names what it adds (allowing for one wrapped line)
    rows = section.splitlines()
    at = next(i for i, line in enumerate(rows) if "&events=1" in line)
    hint = " ".join(rows[at : at + 2])
    assert "join" in hint and "leave" in hint


def test_manual_uses_public_url_when_configured(make_server):
    base = make_server(public_url="http://chat.lan:9999")
    r = get(base, "/manual")
    assert "http://chat.lan:9999/join" in r.text
    assert base not in r.text
    assert "{BASE}" not in r.text


def test_tools_json_equals_client_tools(server):
    r = get(server, "/tools.json")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/json")
    assert r.json() == client.TOOLS
    names = [t["function"]["name"] for t in r.json()]
    assert names == ["chat_join", "chat_send", "chat_read", "chat_wait", "chat_who", "chat_leave", "note"]


def test_crosstalk_client_py_is_client_source_byte_for_byte(server):
    r = get(server, "/crosstalk_client.py")
    assert r.status_code == 200
    assert r.content == Path(client.__file__).read_bytes()


def test_channels_text_lists_active_counts(server):
    ta, _tb = room(server, "build", "alice", "bob")
    signup(server, None, "ops", token=ta)
    r = get(server, "/channels")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/plain")
    assert lines(r) == ["#build (2 active)", "#ops (1 active)"]


def test_channels_count_only_active_members(server):
    _ta, tb = room(server, "build", "alice", "bob")
    post(server, "/leave", tb)
    assert lines(get(server, "/channels")) == ["#build (1 active)"]


def test_channels_json_shape(server):
    ta, _tb = room(server, "build", "alice", "bob")
    signup(server, None, "ops", token=ta)
    r = get(server, "/channels", params={"format": "json"})
    assert r.json() == {
        "channels": [{"name": "build", "members": 2}, {"name": "ops", "members": 1}],
        "text": "#build (2 active)\n#ops (1 active)",
    }


def test_channels_empty(server):
    r = get(server, "/channels")
    assert r.text.strip() == "(no channels)"
    empty = get(server, "/channels", params={"format": "json"}).json()
    assert empty == {"channels": [], "text": "(no channels)"}


def test_public_endpoints_need_no_auth(server):
    for path in ("/manual", "/ui", "/health", "/channels", "/tools.json", "/crosstalk_client.py"):
        assert get(server, path).status_code == 200, path


# =================================================================================================
# Endpoint behaviour through HTTP (happy paths)
# =================================================================================================


def test_join_send_read_by_another_user_json_event_shape(clocked):
    ta, tb = room(clocked, "build", "alice", "bob")
    say(clocked, ta, "@bob done")
    [m] = read_msgs(clocked, tb)
    assert set(m) == EVENT_KEYS
    assert isinstance(m["seq"], int)
    assert m["channel"] == "build"
    assert m["ts"] == "2026-10-11T14:00:00Z"
    assert m["kind"] == "msg"
    assert re.fullmatch(r"u\d+", m["user"]["id"])
    assert m["user"]["name"] == "alice"
    assert m["text"] == "@bob done"
    assert m["detail"] is None
    assert m["mentions"] == ["bob"]
    assert m["all"] is False
    assert m["private"] is False
    assert m["for_you"] is True


def test_plain_message_is_not_for_you_and_has_no_mentions(server):
    ta, tb = room(server, "build", "alice", "bob")
    say(server, ta, "just a note")
    [m] = read_msgs(server, tb)
    assert m["mentions"] == []
    assert m["for_you"] is False


def test_at_all_message_json_flags(server):
    ta, tb = room(server, "build", "alice", "bob")
    say(server, ta, "@all standup")
    [m] = read_msgs(server, tb)
    assert m["all"] is True
    assert m["for_you"] is True


def test_own_messages_are_never_unread(server):
    (ta,) = room(server, "build", "alice")
    say(server, ta, "talking to myself")
    assert read_lines(server, ta) == ["(no new messages)"]


def test_read_advances_cursors_so_messages_are_delivered_once(server):
    ta, tb = room(server, "build", "alice", "bob")
    say(server, ta, "once")
    assert [m["text"] for m in read_msgs(server, tb)] == ["once"]
    assert read_msgs(server, tb) == []


def test_read_with_channel_param_only_reads_that_channel(clocked):
    tb, ta = room(clocked, "build", "bob", "alice")
    signup(clocked, None, "ops", token=ta)
    signup(clocked, None, "ops", token=tb)
    drain(clocked, ta)
    drain(clocked, tb)
    say(clocked, tb, "in build", channel="build")
    say(clocked, tb, "in ops", channel="ops")
    assert read_lines(clocked, ta, channel="ops") == ["#ops 14:00 m-000006 bob: in ops"]
    assert read_lines(clocked, ta) == ["#build 14:00 m-000005 bob: in build"]


def test_history_pages_backwards_with_before_and_limit(server):
    ta, tb = room(server, "build", "alice", "bob")
    for i in range(1, 6):
        say(server, ta, f"m{i}")

    def page(**params):
        r = get(server, "/history", tb, params={"format": "json", **params})
        assert r.status_code == 200, r.text
        assert r.json()["channel"] == "build"
        return r.json()["messages"]

    p1 = page(limit=2)
    assert [m["text"] for m in p1] == ["m4", "m5"]  # newest page, oldest-first
    p2 = page(before=p1[0]["seq"], limit=2)
    assert [m["text"] for m in p2] == ["m2", "m3"]
    assert all(m["seq"] < p1[0]["seq"] for m in p2)
    p3 = page(before=p2[0]["seq"], limit=100)
    assert [m["text"] for m in p3 if m["kind"] == "msg"] == ["m1"]
    assert all(m["seq"] < p2[0]["seq"] for m in p3)
    seqs = [m["seq"] for m in p3]
    assert seqs == sorted(seqs)


def test_history_text_is_oldest_first(clocked):
    ta, tb = room(clocked, "build", "alice", "bob")
    say(clocked, ta, "first")
    say(clocked, ta, "second")
    get(clocked, "/read", tb)
    ls = lines(get(clocked, "/history", tb, params={"limit": 2}))
    assert ls == ["#build 14:00 m-000003 alice: first", "#build 14:00 m-000004 alice: second"]


def test_history_does_not_move_the_cursors(server):
    ta, tb = room(server, "build", "alice", "bob")
    say(server, ta, "m1")
    say(server, ta, "m2")
    get(server, "/history", tb)
    assert [m["text"] for m in read_msgs(server, tb)] == ["m1", "m2"]


def test_history_before_first_event_is_empty(server):
    (ta,) = room(server, "build", "alice")
    r = get(server, "/history", ta, params={"before": 1})
    assert r.status_code == 200
    assert r.text.strip() == "(no messages)"


def test_history_limit_is_clamped_not_rejected(server):
    ta, tb = room(server, "build", "alice", "bob")
    say(server, ta, "m1")
    say(server, ta, "m2")
    r = get(server, "/history", tb, params={"limit": 0, "format": "json"})
    assert r.status_code == 200, r.text
    assert len(r.json()["messages"]) == 1
    assert get(server, "/history", tb, params={"limit": 100000}).status_code == 200


def test_history_requires_channel_when_in_several(server):
    (ta,) = room(server, "build", "alice")
    signup(server, None, "ops", token=ta)
    assert_error(get(server, "/history", ta), 400)
    assert get(server, "/history", ta, params={"channel": "ops"}).status_code == 200


def test_private_messages_are_hidden_from_third_parties_in_read_and_history(server):
    ta, tb, tc = room(server, "build", "alice", "bob", "carol")
    say(server, ta, "@bob secret", private=1)
    say(server, ta, "@bob public")
    hist = get(server, "/history", tc, params={"format": "json"}).json()["messages"]
    assert [m["text"] for m in hist if m["kind"] == "msg"] == ["@bob public"]
    assert [m["text"] for m in read_msgs(server, tc)] == ["@bob public"]
    bob_hist = get(server, "/history", tb, params={"format": "json"}).json()["messages"]
    assert [m["text"] for m in bob_hist if m["kind"] == "msg"] == ["@bob secret", "@bob public"]


def test_late_joiner_sees_public_history_but_not_private_messages(server):
    ta, _tb = room(server, "build", "alice", "bob")
    say(server, ta, "@bob secret", private=1)
    say(server, ta, "public stuff")
    r = post(server, "/join", params={"format": "json"}, data={"name": "carol", "channel": "build"})
    texts = [m["text"] for m in r.json()["messages"] if m["kind"] == "msg"]
    assert texts == ["public stuff"]


def test_who_text_for_one_and_several_channels(server):
    ta, _tb = room(server, "build", "alice", "bob")
    signup(server, None, "ops", token=ta)
    r = get(server, "/who", ta)
    assert r.status_code == 200
    ls = lines(r)
    assert re.fullmatch(r"you: alice \(u\d+\) in #build, #ops", ls[0])
    assert ls[1:] == ["#build: alice (you), bob (active)", "#ops: alice (you)"]


def test_who_with_channel_lists_only_that_channel(server):
    ta, _tb = room(server, "build", "alice", "bob")
    signup(server, None, "ops", token=ta)
    ls = lines(get(server, "/who", ta, params={"channel": "ops"}))
    assert ls[1:] == ["#ops: alice (you)"]


def test_who_after_leaving_everything(server):
    (ta,) = room(server, "build", "alice")
    post(server, "/leave", ta)
    r = get(server, "/who", ta)
    assert r.status_code == 200, r.text
    assert re.fullmatch(r"you: alice \(u\d+\) in no channels", r.text.strip())


def test_who_json_shape(server):
    ta, _tb = room(server, "build", "alice", "bob")
    r = get(server, "/who", ta, params={"format": "json"})
    data = r.json()
    assert {"user", "channels", "members", "unread", "for_you"} <= set(data)
    assert data["user"]["name"] == "alice"
    assert re.fullmatch(r"u\d+", data["user"]["id"])
    assert data["channels"] == ["build"]
    assert data["unread"] == {}
    assert data["for_you"] == 0
    members = data["members"]["build"]
    assert [m["name"] for m in members] == ["alice", "bob"]
    for m in members:
        assert set(m) == {"id", "name", "status", "idle_minutes", "you"}
    alice, bob = members
    assert alice["you"] is True
    assert bob["you"] is False
    assert bob["status"] == "active"
    assert bob["idle_minutes"] is None


def test_who_json_reports_unread_and_for_you(server):
    tb, ta = room(server, "build", "bob", "alice")
    say(server, tb, "@alice one")
    say(server, tb, "two")
    data = get(server, "/who", ta, params={"format": "json"}).json()
    assert data["unread"] == {"build": 2}
    assert data["for_you"] == 1


def test_history_and_leave_and_name_json_carry_status_info(server):
    tb, ta = room(server, "build", "bob", "alice")
    signup(server, None, "ops", token=ta)
    say(server, tb, "@alice one")
    hist = get(server, "/history", ta, params={"format": "json", "channel": "build"}).json()
    assert hist["unread"] == {"build": 1}
    assert hist["for_you"] == 1
    left = post(server, "/leave", ta, params={"format": "json"}, data={"channel": "ops"}).json()
    assert left["left"] == ["ops"]
    assert left["unread"] == {"build": 1}
    assert left["for_you"] == 1
    renamed = post(server, "/name", ta, params={"format": "json"}, data={"name": "alicia"}).json()
    assert renamed["old_name"] == "alice"
    assert renamed["user"]["name"] == "alicia"
    assert renamed["unread"] == {"build": 1}


def test_leave_single_channel_reply_and_effects(clocked):
    ta, tb = room(clocked, "build", "alice", "bob")
    r = post(clocked, "/leave", tb)
    assert r.status_code == 200
    assert r.text.strip() == "left #build"
    assert read_lines(clocked, ta) == ["#build 14:00 * bob left"]
    # no longer a member
    assert_error(get(clocked, "/read", tb, params={"channel": "build"}), 403)


def test_leave_with_several_channels_needs_channel_or_star(server):
    (ta,) = room(server, "build", "alice")
    signup(server, None, "ops", token=ta)
    assert_error(post(server, "/leave", ta), 400, contains="channel=")


def test_leave_star_leaves_all_channels(server):
    (ta,) = room(server, "build", "alice")
    signup(server, None, "ops", token=ta)
    r = post(server, "/leave", ta, data={"channel": "*"})
    assert r.status_code == 200, r.text
    assert r.text.strip() == "left #build, #ops"


def test_leave_star_with_nothing_to_leave_is_400(server):
    (ta,) = room(server, "build", "alice")
    post(server, "/leave", ta)
    assert_error(post(server, "/leave", ta, data={"channel": "*"}), 400)


def test_leave_named_channel_among_several(server):
    (ta,) = room(server, "build", "alice")
    signup(server, None, "ops", token=ta)
    r = post(server, "/leave", ta, data={"channel": "ops"})
    assert r.text.strip() == "left #ops"
    assert lines(get(server, "/who", ta))[0].endswith("in #build")


def test_rename_reply_and_new_name_is_used(clocked):
    ta, tb = room(clocked, "build", "alice", "bob")
    say(clocked, ta, "before")
    r = post(clocked, "/name", ta, data={"name": "alicia"})
    assert r.status_code == 200
    assert r.text.strip() == "you are now alicia"
    say(clocked, ta, "after")
    assert read_lines(clocked, tb) == [
        "#build 14:00 m-000003 alice: before",
        "#build 14:00 * alice is now alicia",
        "#build 14:00 m-000005 alicia: after",
    ]
    assert lines(get(clocked, "/who", ta))[0].startswith("you: alicia (")


def test_rename_to_case_variant_of_own_name_is_allowed(server):
    (ta,) = room(server, "build", "alice")
    r = post(server, "/name", ta, data={"name": "Alice"})
    assert r.status_code == 200, r.text
    assert r.text.strip() == "you are now Alice"


def test_rename_accepts_name_from_query_and_json(server):
    (ta,) = room(server, "build", "alice")
    assert post(server, "/name?name=al2", ta).text.strip() == "you are now al2"
    assert post(server, "/name", ta, json={"name": "al3"}).text.strip() == "you are now al3"


# =================================================================================================
# RateLimiter units (hub.RateLimiter with an injected clock)
# =================================================================================================


class Tick:
    def __init__(self, t: float = 0.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def test_ratelimiter_allows_limit_hits_then_denies():
    rl = RateLimiter(3, 60.0, clock=Tick())
    assert [rl.allow(1) for _ in range(3)] == [True, True, True]
    assert rl.allow(1) is False
    assert rl.allow(1) is False


def test_ratelimiter_is_per_user():
    rl = RateLimiter(1, 60.0, clock=Tick())
    assert rl.allow(1) is True
    assert rl.allow(1) is False
    assert rl.allow(2) is True


def test_ratelimiter_denied_hit_records_nothing():
    clk = Tick()
    rl = RateLimiter(2, 10.0, clock=clk)
    assert rl.allow(1) is True  # t=0
    clk.t = 1
    assert rl.allow(1) is True  # t=1
    clk.t = 2
    assert rl.allow(1) is False  # denied, must not count
    clk.t = 3
    assert rl.allow(1) is False  # denied, must not count
    clk.t = 10.5  # the t=0 hit left the window; if denied hits had been recorded we would still be full
    assert rl.allow(1) is True
    clk.t = 10.6
    assert rl.allow(1) is False  # hits at t=1 and t=10.5 fill the window


def test_ratelimiter_window_slides():
    clk = Tick()
    rl = RateLimiter(2, 10.0, clock=clk)
    assert rl.allow(1) is True  # t=0
    clk.t = 6
    assert rl.allow(1) is True  # t=6
    clk.t = 9
    assert rl.allow(1) is False
    clk.t = 10.5  # t=0 expired, t=6 still counts
    assert rl.allow(1) is True
    clk.t = 10.6
    assert rl.allow(1) is False
    clk.t = 16.5  # t=6 expired too
    assert rl.allow(1) is True


def test_ratelimiter_full_window_expiry_resets_allowance():
    clk = Tick()
    rl = RateLimiter(3, 60.0, clock=clk)
    assert [rl.allow(1) for _ in range(3)] == [True, True, True]
    assert rl.allow(1) is False
    clk.t = 61
    assert [rl.allow(1) for _ in range(3)] == [True, True, True]
    assert rl.allow(1) is False


@pytest.mark.parametrize("limit", [0, -1])
def test_ratelimiter_non_positive_limit_disables_limiting(limit):
    rl = RateLimiter(limit, 60.0, clock=Tick())
    assert all(rl.allow(1) for _ in range(1000))


# =================================================================================================
# Client-facing response headers (X-Chat-Token on token-issuing joins, X-Chat-Timeout on /wait)
# =================================================================================================


def test_join_new_user_text_has_x_chat_token_header_equal_to_body_token(server):
    r = post(server, "/join", data={"name": "alice", "channel": "build"})
    assert r.status_code == 200, r.text
    token_line = next(line for line in lines(r) if line.startswith("token: "))
    assert r.headers["X-Chat-Token"] == token_line.split()[1]


def test_join_new_user_json_has_x_chat_token_header_equal_to_body_token(server):
    r = post(server, "/join", params={"format": "json"}, data={"name": "alice", "channel": "build"})
    assert r.status_code == 200, r.text
    assert r.headers["X-Chat-Token"] == r.json()["token"]


@pytest.mark.parametrize("fmt", [None, "json"])
def test_join_name_reclaim_has_x_chat_token_header_with_the_rotated_token(server, fmt):
    (old,) = room(server, "build", "alice")
    post(server, "/leave", old)  # not active anywhere, so the name can be reclaimed
    r = post(
        server,
        "/join",
        params={"format": fmt} if fmt else None,
        data={"name": "alice", "channel": "build"},
    )
    assert r.status_code == 200, r.text
    new = r.headers["X-Chat-Token"]
    assert new != old
    assert new in r.text  # same value as the token in the body
    if fmt:
        assert r.json()["token"] == new
    assert get(server, "/who", new).status_code == 200


@pytest.mark.parametrize("fmt", [None, "json"])
def test_join_with_token_to_another_channel_has_no_x_chat_token_header(server, fmt):
    (ta,) = room(server, "build", "alice")
    r = post(server, "/join", ta, params={"format": fmt} if fmt else None, data={"channel": "ops"})
    assert r.status_code == 200, r.text
    assert "X-Chat-Token" not in r.headers


@pytest.mark.parametrize("fmt", [None, "json"])
def test_idempotent_rejoin_has_no_x_chat_token_header(server, fmt):
    (ta,) = room(server, "build", "alice")
    r = post(server, "/join", ta, params={"format": fmt} if fmt else None, data={"channel": "build"})
    assert r.status_code == 200, r.text
    assert "X-Chat-Token" not in r.headers


@pytest.mark.parametrize("fmt", [None, "json"])
def test_wait_timeout_has_x_chat_timeout_header(server, fmt):
    (ta,) = room(server, "build", "alice")
    params = {"timeout": 1, **({"format": fmt} if fmt else {})}
    r = get(server, "/wait", ta, params=params)
    assert r.status_code == 200, r.text
    assert r.headers["X-Chat-Timeout"] == "1"
    if fmt:
        assert r.json()["timeout"] is True


def test_wait_rejects_an_invalid_events_flag(server):
    (ta,) = room(server, "build", "alice")
    r = get(server, "/wait", ta, params={"timeout": 1, "events": "maybe"})
    assert_error(r, 400, contains='invalid events "maybe"')
    assert "events=1" in r.text


@pytest.mark.parametrize("fmt", [None, "json"])
def test_wait_returning_messages_has_no_x_chat_timeout_header(server, fmt):
    ta, tb = room(server, "build", "alice", "bob")
    say(server, tb, "@alice wake up")
    params = {"timeout": 1, **({"format": fmt} if fmt else {})}
    r = get(server, "/wait", ta, params=params)
    assert r.status_code == 200, r.text
    assert "@alice wake up" in r.text
    assert "X-Chat-Timeout" not in r.headers


# =================================================================================================
# Resolved ambiguities (reviewer): system events count as unread, forgiving /join, query/CRLF text
# =================================================================================================


def test_others_join_counts_as_unread_and_for_you_in_status_line(server):
    _tb, ta = room(server, "build", "bob", "alice")
    signup(server, "carol", "build")
    assert lines(get(server, "/who", ta))[-1] == "(1 unread in #build, 1 for you — GET /read)"
    data = get(server, "/who", ta, params={"format": "json"}).json()
    assert data["unread"] == {"build": 1}
    assert data["for_you"] == 1


def test_others_leave_and_rename_count_as_unread_and_for_you(server):
    tb, ta, tc = room(server, "build", "bob", "alice", "carol")
    post(server, "/name", tb, data={"name": "bobby"})
    post(server, "/leave", tc)
    data = get(server, "/who", ta, params={"format": "json"}).json()
    assert data["unread"] == {"build": 2}
    assert data["for_you"] == 2


def test_own_system_events_are_not_unread(server):
    (ta,) = room(server, "build", "alice")
    post(server, "/name", ta, data={"name": "alicia"})
    assert not any("unread" in line for line in lines(get(server, "/who", ta)))


def test_join_with_unknown_token_is_treated_as_tokenless_join(server):
    r = post(
        server, "/join", "bogus-token", params={"format": "json"}, data={"name": "alice", "channel": "build"}
    )
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["user"]["name"] == "alice"
    assert data["token"] and data["token"] != "bogus-token"
    assert get(server, "/who", data["token"]).status_code == 200


def test_join_with_unknown_token_still_requires_a_name(server):
    r = post(server, "/join", "bogus-token", data={"channel": "build"})
    assert_error(r, 400)


def test_join_with_unknown_token_still_checks_join_key(make_server):
    base = make_server(join_key="k")
    r = post(base, "/join", "bogus-token", data={"name": "alice", "channel": "build"})
    assert_error(r, 403, exact="error: join key required — add key=<key>")


def test_send_text_from_query_string_with_empty_body(server):
    ta, tb = room(server, "build", "alice", "bob")
    r = post(server, "/send?text=hello", ta)
    assert r.status_code == 200, r.text
    assert [m["text"] for m in read_msgs(server, tb)] == ["hello"]


def test_send_body_text_wins_over_query_text(server):
    ta, tb = room(server, "build", "alice", "bob")
    post(server, "/send?text=from-query", ta, json={"text": "from-body"})
    assert [m["text"] for m in read_msgs(server, tb)] == ["from-body"]


def test_send_raw_body_strips_one_crlf(server):
    ta, tb = room(server, "build", "alice", "bob")
    post(
        server,
        "/send",
        ta,
        content=b"windows line\r\n",
        headers={"Content-Type": "text/plain"},
    )
    assert [m["text"] for m in read_msgs(server, tb)] == ["windows line"]
