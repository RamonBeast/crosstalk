"""crosstalk client: function-calling tools, a notification hook and an idle wait for LLM harnesses.

Stdlib only, no package imports: this file is also served at ``GET /crosstalk_client.py`` so it can be dropped
into any harness with ``curl -O <server>/crosstalk_client.py`` (PLAN.md §9).

    from crosstalk_client import ChatClient, inject_notification
    chat = ChatClient("http://localhost:8080")
    tools = MY_TOOLS + chat.tools()
    ...
    if note := chat.poll_notifications():   # before each LLM call
        inject_notification(messages, note)
    out = chat.handle(name, arguments) if chat.handles(name) else run_my_tool(...)
    ...
    note = chat.wait(timeout=1800)          # when the turn is finished
    chat.refresh_notes(messages[1])         # after compacting or trimming the context (PLAN.md §9.3)
    chat.leave_all()                        # on shutdown

Run ``python crosstalk_client.py --help`` for a tiny CLI.
"""

from __future__ import annotations

import argparse
import contextlib
import http.client
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from typing import NamedTuple

# --- tool schemas (PLAN.md §9.1): the single source of truth, also served at GET /tools.json ---------

TOOLS: list[dict] = [
    {
        "type": "function",
        "function": {
            "name": "chat_join",
            "description": (
                "Join a team chat channel (created if new). Call once at the start and pick a short "
                "name for yourself. Returns recent messages."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "channel": {"type": "string", "description": 'Channel to join, e.g. "build".'},
                    "name": {
                        "type": "string",
                        "description": (
                            "Your short name: letters, digits, - or _. Required on your first join."
                        ),
                    },
                },
                "required": ["channel"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "chat_send",
            "description": (
                "Post a message. Mention users with @name to notify them; @all notifies everyone. "
                "private=true: only you and the @mentioned users can see it. Returns any new messages "
                "since your last chat call."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "The message."},
                    "channel": {
                        "type": "string",
                        "description": "Channel to post to; only needed if you joined several.",
                    },
                    "private": {
                        "type": "boolean",
                        "description": "Only you and the @mentioned users can see the message.",
                    },
                },
                "required": ["text"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "chat_read",
            "description": "Get new messages since your last read.",
            "parameters": {
                "type": "object",
                "properties": {
                    "channel": {"type": "string", "description": "Only this channel (default: all yours)."},
                },
                "required": [],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "chat_wait",
            "description": (
                "Block until someone @mentions you, messages you privately or posts to @all (with "
                "all=true: any message), then return the new messages. Use it when you are waiting on "
                "others instead of guessing or polling; it costs nothing while waiting."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "timeout_seconds": {
                        "type": "integer",
                        "description": "Give up after this many seconds (default 600, max 3600).",
                        "minimum": 1,
                        "maximum": 3600,
                        "default": 600,
                    },
                    "all": {
                        "type": "boolean",
                        "description": "Wake on any new message, not just ones for you.",
                    },
                },
                "required": [],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "chat_who",
            "description": "List channel members and whether they are active.",
            "parameters": {
                "type": "object",
                "properties": {
                    "channel": {"type": "string", "description": "Only this channel (default: all yours)."},
                },
                "required": [],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "chat_leave",
            "description": "Leave a channel.",
            "parameters": {
                "type": "object",
                "properties": {
                    "channel": {
                        "type": "string",
                        "description": "Channel to leave; only needed if you joined several.",
                    },
                },
                "required": [],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "note",
            "description": (
                "Save a note to yourself: decisions, progress, facts you will need later. Notes are not "
                "posted to any channel; they are shown again whenever you join, also after a restart. "
                'No id: add a note. id="n3": replace note n3; with empty text: delete it. Returns all '
                "your notes. Tell the team things in chat, not here."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "The note; empty with an id deletes it."},
                    "id": {"type": "string", "description": 'The note to replace or delete, e.g. "n3".'},
                },
                "required": ["text"],
                "additionalProperties": False,
            },
        },
    },
]

TOOL_NAMES: frozenset[str] = frozenset(t["function"]["name"] for t in TOOLS)

CHAT_WAIT_DEFAULT = 600  # chat_wait timeout_seconds default (§9.1)
CHAT_WAIT_MAX = 3600  # chat_wait timeout_seconds cap (§9.1)

NOTES_BLOCK_RE = re.compile(r"^--- your notes \(.*?^--- end ---$", re.M | re.S)
"""The server's notes block in a message (PLAN.md §6.3 /notes). Note lines start with their id or two
spaces, so the first ``--- end ---`` at column 0 after the header always closes it."""

NOT_JOINED = "error: not joined yet — call chat_join with a channel and a short name for yourself first"
REQUEST_TIMEOUT = 30.0  # socket timeout for every call except /wait
WAIT_MARGIN = 15.0  # extra socket time on top of the long-poll chunk
RETRY_PAUSE = 1.0  # pause between retries of /wait after a network error or 5xx
_LOOPBACK = {"localhost", "127.0.0.1", "::1"}


class _Resp(NamedTuple):
    status: int
    body: str
    headers: object  # email.message.Message-like: .get(name)


class _NetworkError(Exception):
    """The server could not be reached; the message is model-facing ``error: ...`` text."""


def _error_text(resp: _Resp) -> str:
    """Model-facing text for an HTTP error: the server's own ``error: ...`` line, passed through.
    JSON error bodies (``{"error", "hint"}``) render in the same format."""
    data = _json_dict(resp.body)
    if isinstance(data, dict) and "error" in data:
        hint = data.get("hint")
        return f"error: {data.get('error')}" + (f" — {hint}" if hint else "")
    body = resp.body.strip()
    if body.startswith("error:"):
        return body
    snippet = " ".join(body.split())[:200]
    return f"error: chat server answered HTTP {resp.status}" + (f" ({snippet})" if snippet else "")


def _parse_arguments(arguments: object) -> dict:
    """Tool arguments -> dict. ``""``, whitespace and None mean ``{}``; anything else non-object raises."""
    if arguments is None:
        return {}
    if isinstance(arguments, dict):
        return dict(arguments)
    if isinstance(arguments, (str, bytes)):
        raw = arguments.decode("utf-8", "replace") if isinstance(arguments, bytes) else arguments
        if not raw.strip():
            return {}
        try:
            value = json.loads(raw)
        except ValueError as e:
            raise ValueError(f"arguments are not valid JSON ({e}) — send a JSON object like {{}}") from None
    else:
        value = arguments
    if not isinstance(value, dict):
        kind = type(value).__name__
        raise ValueError(f"arguments must be a JSON object, got {kind} — send an object like {{}}")
    return value


def _as_bool(value: object) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y", "on"}
    return bool(value)


def _opt_str(value: object) -> str | None:
    """Optional string argument: None/empty -> None."""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _json_dict(body: str) -> dict | None:
    """Body parsed as a JSON object, or None when it is not one (an older server's text reply)."""
    try:
        data = json.loads(body)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _ts_ms(ts: object) -> str:
    """Server event time (ISO-8601, ``...Z``) as the trace schema wants it: millisecond precision with
    ``+00:00``. Unparseable values pass through unchanged."""
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00")).isoformat(timespec="milliseconds")
    except ValueError:
        return str(ts)


def _structured_message(event: object) -> dict | None:
    """§6.5 event object -> the trace schema's structured chat message (``msg_id``, ``ts``, ``from``,
    ``channel``, ``text``); None for system events such as joins and leaves."""
    if not isinstance(event, dict) or event.get("kind") != "msg" or not event.get("msg_id"):
        return None
    user = event.get("user") or {}
    return {
        "msg_id": event["msg_id"],
        "ts": _ts_ms(event.get("ts") or ""),
        "from": user.get("name") or "",
        "channel": event.get("channel") or "",
        "text": event.get("text") or "",
    }


def _structured_notes(notes: object) -> list[dict]:
    """A JSON ``notes`` list -> trace notes (``id``, ``ts`` in milliseconds with ``+00:00``, ``text``)."""
    if not isinstance(notes, list):
        return []
    return [
        {"id": n.get("id") or "", "ts": _ts_ms(n.get("ts") or ""), "text": n.get("text") or ""}
        for n in notes
        if isinstance(n, dict)
    ]


def _structured_messages(events: object) -> list[dict]:
    """A JSON ``messages``/``notifications`` list -> structured messages, system events dropped."""
    if not isinstance(events, list):
        return []
    return [m for m in (_structured_message(e) for e in events) if m]


class ChatClient:
    """One client per agent; holds the token so the model never sees credentials (§9).

    - ``token``: reuse an existing token; ``token_file``: read the token from this file if it exists, and
      write newly issued tokens to it; ``join_key``: sent as ``key`` on token-less joins.
    - ``poll_chunk``: max seconds per server ``/wait`` call; ``wait`` loops over chunks (§9 "Behaviour").
    - Model-facing calls ask for the server's JSON format and return its rendered ``text`` field, so
      the returned text is what the server would print for curl users; the structured fields power
      :meth:`call`, :meth:`wait_structured` and :meth:`poll_notifications_structured` for harness
      traces. Plain-text replies from an older server still work. ``join`` captures a newly issued
      token from the ``X-Chat-Token`` header and strips the ``token:`` line from its reply.
    """

    def __init__(
        self,
        base_url: str,
        token: str | None = None,
        token_file: str | None = None,
        join_key: str | None = None,
        poll_chunk: int = 120,
    ) -> None:
        self.base_url = base_url.strip().rstrip("/")
        self.token_file = token_file
        self.join_key = join_key
        self.poll_chunk = max(1, int(poll_chunk))
        self.token: str | None = token or None
        if not self.token and token_file:
            try:
                with open(os.path.expanduser(token_file), encoding="utf-8") as f:
                    self.token = f.read().strip() or None
            except (OSError, ValueError):
                pass  # a missing or unreadable file just means "not joined yet"
        host = urllib.parse.urlsplit(self.base_url).hostname or ""
        # loopback servers are never behind a proxy; don't let proxy env vars/system settings break them
        self._opener = urllib.request.build_opener(
            *([urllib.request.ProxyHandler({})] if host in _LOOPBACK else [])
        )

    # -- tool integration ---------------------------------------------------------------------------

    def tools(self) -> list[dict]:
        """OpenAI-format tool schemas (``TOOLS``)."""
        return TOOLS

    def handles(self, tool_name: str) -> bool:
        """True if ``tool_name`` is one of ``TOOL_NAMES``."""
        return isinstance(tool_name, str) and tool_name in TOOL_NAMES

    def handle(self, tool_name: str, arguments: str | dict) -> str:
        """Run a chat tool call; ``arguments`` is the JSON string (or dict) from the model.

        Never raises: bad arguments, HTTP errors (the server's ``error: ...`` line) and network errors
        are all returned as ``error: ...`` text for the model.
        """
        text, _data = self.call(tool_name, arguments)
        return text

    def call(self, tool_name: str, arguments: str | dict) -> tuple[str, dict]:
        """Like :meth:`handle`, but also returns the structured data a harness records in its trace
        (schema v1): ``{"msg_id": ...}`` for chat_send, ``{"messages": [...]}`` for chat_read and
        chat_wait, ``{"messages": [...], "notes": [...]}`` for chat_join, and
        ``{"action", "note_id", "notes"}`` for note; ``{}`` for the rest and for errors. Never raises."""
        try:
            return self._handle(tool_name, arguments)
        except Exception as e:  # the contract is "never raises"
            return f"error: chat client failure ({type(e).__name__}: {e})", {}

    def _handle(self, tool_name: str, arguments: object) -> tuple[str, dict]:
        if not self.handles(tool_name):
            return f"error: unknown tool {tool_name!r} — chat tools are: {', '.join(sorted(TOOL_NAMES))}", {}
        try:
            args = _parse_arguments(arguments)
        except ValueError as e:
            return f"error: {tool_name}: {e}", {}

        def require(key: str) -> object:
            value = args.get(key)
            if value is None or (isinstance(value, str) and not value.strip()):
                raise KeyError(key)
            return value

        try:
            if tool_name == "chat_join":
                return self._join(str(require("channel")), _opt_str(args.get("name")))
            if tool_name == "chat_send":
                text = require("text")
                return self._send(
                    text if isinstance(text, str) else str(text),
                    _opt_str(args.get("channel")),
                    _as_bool(args.get("private")),
                )
            if tool_name == "chat_read":
                return self._read(_opt_str(args.get("channel")))
            if tool_name == "chat_who":
                return self.who(_opt_str(args.get("channel"))), {}
            if tool_name == "chat_leave":
                return self._leave(_opt_str(args.get("channel"))), {}
            if tool_name == "note":
                note_id = _opt_str(args.get("id"))
                text = args.get("text")
                if note_id is None:
                    text = require("text")  # without an id there is nothing to replace or delete
                text = "" if text is None else text
                return self._note(text if isinstance(text, str) else str(text), note_id)
        except KeyError as e:
            return f"error: {tool_name} needs the argument {e.args[0]!r} — add it and call again", {}
        return self._chat_wait(args)  # chat_wait

    def _chat_wait(self, args: dict) -> tuple[str, dict]:
        raw = args.get("timeout_seconds")
        if raw is None or raw == "":
            seconds = CHAT_WAIT_DEFAULT
        else:
            try:
                seconds = float(raw)
            except (TypeError, ValueError):
                return (
                    "error: timeout_seconds must be a number of seconds (1-3600) — fix it and call again",
                    {},
                )
        seconds = min(max(seconds, 1), CHAT_WAIT_MAX)
        if not self.token:
            return NOT_JOINED, {}
        text, timeout_text, error, messages = self._wait(seconds, _as_bool(args.get("all")))
        if text is not None:
            return text, {"messages": messages}
        return error or timeout_text or "(nothing for you)", {"messages": messages}

    # -- harness hooks ------------------------------------------------------------------------------

    def poll_notifications(self) -> str | None:
        """``GET /inbox`` (text). None if not joined, on error, or when there is nothing new."""
        note, _messages = self.poll_notifications_structured()
        return note

    def poll_notifications_structured(self) -> tuple[str | None, list[dict]]:
        """``GET /inbox`` as ``(formatted note, structured messages)`` for the trace (schema v1;
        system events such as joins stay in the note but not in the messages). ``(None, [])`` if not
        joined, on error, or when there is nothing new."""
        if not self.token:
            return None, []
        try:
            resp = self._request("GET", "/inbox", want_json=True)
        except _NetworkError:
            return None, []
        data = _json_dict(resp.body)
        if data is not None:
            note = (data.get("text") or "").strip()
            return (note or None), _structured_messages(data.get("notifications"))
        body = resp.body.strip()  # older server: plain text
        if resp.status != 200 or not body:
            return None, []
        return body, []

    def wait(self, timeout: float = 1800, all: bool = False, events: bool = False) -> str | None:
        """Chunked long-poll: ``GET /wait?timeout=<min(poll_chunk, remaining)>`` until something arrives
        or ``timeout`` seconds pass. Returns the new messages text, or None on timeout.

        Wakes on a mention, a private message or ``@all``; with ``all`` on any message; with ``events``
        also on others' joins, leaves and renames (they are still delivered with the next wake-up)."""
        text, _messages = self.wait_structured(timeout, all, events)
        return text

    def wait_structured(
        self, timeout: float = 1800, all: bool = False, events: bool = False
    ) -> tuple[str | None, list[dict]]:
        """Like :meth:`wait`, but also returns the structured messages (trace schema v1)."""
        if not self.token:
            return None, []
        text, _timeout_text, _error, messages = self._wait(timeout, all, events)
        return text, messages

    def _wait(
        self, timeout: float, all_: bool, events: bool = False
    ) -> tuple[str | None, str | None, str | None, list[dict]]:
        """Returns ``(messages, last_timeout_text, last_error, structured_messages)``; ``messages`` set
        means "something arrived".

        Network errors and 5xx are retried (after a pause) until the deadline, 4xx end the wait at once.
        """
        total = float(timeout)
        deadline = time.monotonic() + total
        timeout_text: str | None = None
        error: str | None = None
        first = True
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= (0 if first else 0.25):  # don't start a whole extra second for a sliver
                break
            first = False
            chunk = max(1, int(min(self.poll_chunk, remaining)))
            query = {"timeout": str(chunk)}
            if all_:
                query["all"] = "1"
            if events:
                query["events"] = "1"
            started = time.monotonic()
            try:
                resp = self._request("GET", "/wait", query=query, timeout=chunk + WAIT_MARGIN, want_json=True)
            except _NetworkError as e:
                error = str(e)
                self._sleep_until(deadline, RETRY_PAUSE)
                continue
            if resp.status >= 500:
                error = _error_text(resp)
                self._sleep_until(deadline, RETRY_PAUSE)
                continue
            if resp.status >= 400:
                return None, None, _error_text(resp), []
            error = None
            data = _json_dict(resp.body)
            if data is not None:
                if data.get("timeout"):
                    timeout_text = re.sub(
                        r"\(nothing for you in [\d.]+s\)",
                        f"(nothing for you in {total:g}s)",
                        data.get("text") or "",
                        count=1,
                    )
                elif data.get("text"):
                    return data["text"], None, None, _structured_messages(data.get("messages"))
            else:  # older server: plain text
                body = resp.body.strip()
                if resp.headers.get("X-Chat-Timeout"):
                    timeout_text = re.sub(
                        r"\(nothing for you in [\d.]+s\)", f"(nothing for you in {total:g}s)", body, count=1
                    )
                elif body:
                    return body, None, None, []
            if time.monotonic() - started < 0.2:  # an instant "nothing": don't spin
                self._sleep_until(deadline, 0.2)
        return None, timeout_text, error, []

    @staticmethod
    def _sleep_until(deadline: float, pause: float) -> None:
        time.sleep(max(0.0, min(pause, deadline - time.monotonic())))

    def leave_all(self) -> None:
        """``POST /leave channel=*``; call on harness shutdown. Never raises; no-op if not joined."""
        if not self.token:
            return
        with contextlib.suppress(Exception):  # shutdown path: nothing useful to do with a failure
            self._request("POST", "/leave", query={"channel": "*"})

    def refresh_notes(self, message: dict) -> list[dict] | None:
        """Put the current notes into ``message["content"]`` (PLAN.md §9.3): replace the
        ``--- your notes ... ---`` block, append one (after a blank line) when there is none, or remove
        it when there are no notes any more. Call it after compacting or trimming the context, on the
        message that survives (usually the TASK message); not on every step, which would defeat prompt
        caching. Returns the structured notes for a trace, or None (message unchanged) when not joined,
        when the server can't be reached, or when the content is not a string. Never raises."""
        content = message.get("content") if isinstance(message, dict) else None
        if not self.token or not isinstance(content, str):
            return None
        try:
            resp = self._request("GET", "/notes", want_json=True)
        except _NetworkError:
            return None
        data = _json_dict(resp.body)
        if resp.status != 200 or data is None or not isinstance(data.get("notes"), list):
            return None
        block = (data.get("text") or "") if data["notes"] else ""
        if NOTES_BLOCK_RE.search(content):
            if block:
                content = NOTES_BLOCK_RE.sub(lambda _m: block, content, count=1)
            else:
                content = re.sub(r"\n*" + NOTES_BLOCK_RE.pattern, "", content, count=1, flags=re.M | re.S)
        elif block:
            content = f"{content.rstrip()}\n\n{block}"
        message["content"] = content
        return _structured_notes(data["notes"])

    # -- thin REST wrappers -------------------------------------------------------------------------

    def join(self, channel: str, name: str | None = None) -> str:
        """``POST /join``; stores a newly issued token (and writes ``token_file``). Returns the join reply
        as text for the model, with the ``token:`` line removed."""
        text, _data = self._join(channel, name)
        return text

    def _join(self, channel: str, name: str | None) -> tuple[str, dict]:
        if not self.token and not name:
            return (
                "error: name is required on your first join — call chat_join with channel and a short name"
                " for yourself first",
                {},
            )
        form = {"channel": channel}
        if name:
            form["name"] = name
        if self.join_key and not self.token:
            form["key"] = self.join_key
        try:
            resp = self._request("POST", "/join", form=form, want_json=True)
        except _NetworkError as e:
            return str(e), {}
        if resp.status >= 400:
            return _error_text(resp), {}
        issued = (resp.headers.get("X-Chat-Token") or "").strip()
        if issued:
            self.token = issued
            self._save_token(issued)

        def clean(body: str) -> str:
            # only the server's own line, at column 0: indented note or message lines are left alone
            lines = [ln for ln in body.splitlines() if not ln.lower().startswith("token:")]
            return "\n".join(lines).strip() or "(joined)"

        data = _json_dict(resp.body)
        if data is None:  # older server: plain text
            return clean(resp.body), {}
        structured = {"messages": _structured_messages(data.get("messages"))}
        if "notes" in data:
            structured["notes"] = _structured_notes(data.get("notes"))
        return clean(data.get("text") or ""), structured

    def send(self, text: str, channel: str | None = None, private: bool = False) -> str:
        """``POST /send``; returns the reply text (``sent to #... as m-000041`` plus catch-up)."""
        out, _data = self._send(text, channel, private)
        return out

    def _send(self, text: str, channel: str | None, private: bool) -> tuple[str, dict]:
        query = {}
        if channel:
            query["channel"] = channel
        if private:
            query["private"] = "1"
        try:
            resp = self._request("POST", "/send", query=query, json_body={"text": text}, want_json=True)
        except _NetworkError as e:
            return str(e), {}
        if resp.status >= 400:
            return _error_text(resp), {}
        data = _json_dict(resp.body)
        if data is None:  # older server: plain text
            return resp.body.rstrip() or "(no output)", {}
        sent = data.get("sent") or {}
        msg_id = sent.get("msg_id")
        return (data.get("text") or "(no output)"), ({"msg_id": msg_id} if msg_id else {})

    def read(self, channel: str | None = None) -> str:
        """``GET /read``; returns the reply text."""
        out, _data = self._read(channel)
        return out

    def _read(self, channel: str | None) -> tuple[str, dict]:
        query = {"channel": channel} if channel else None
        try:
            resp = self._request("GET", "/read", query=query, want_json=True)
        except _NetworkError as e:
            return str(e), {}
        if resp.status >= 400:
            return _error_text(resp), {}
        data = _json_dict(resp.body)
        if data is None:  # older server: plain text
            return resp.body.rstrip() or "(no output)", {}
        return (data.get("text") or "(no output)"), {"messages": _structured_messages(data.get("messages"))}

    def notes(self) -> str:
        """``GET /notes``; returns the reply text (the notes block, or ``(no notes)``)."""
        return self._call("GET", "/notes")

    def _note(self, text: str, note_id: str | None) -> tuple[str, dict]:
        """``POST /notes``: add (no id), replace (id + text) or delete (id + empty text)."""
        if not self.token:
            return NOT_JOINED, {}
        try:
            query = {"id": note_id} if note_id else None
            resp = self._request("POST", "/notes", query=query, json_body={"text": text}, want_json=True)
        except _NetworkError as e:
            return str(e), {}
        if resp.status >= 400:
            return _error_text(resp), {}
        data = _json_dict(resp.body)
        if data is None:  # not a JSON reply (an older server has no /notes and answers 404 above)
            return resp.body.rstrip() or "(no output)", {}
        notes = _structured_notes(data.get("notes"))
        return (data.get("text") or "(no output)"), {
            "action": data.get("action"),
            "note_id": data.get("id"),
            "notes": notes,
        }

    def who(self, channel: str | None = None) -> str:
        """``GET /who``; returns the reply text."""
        return self._call("GET", "/who", query={"channel": channel} if channel else None)

    def _leave(self, channel: str | None = None) -> str:
        return self._call("POST", "/leave", query={"channel": channel} if channel else None)

    # -- plumbing -----------------------------------------------------------------------------------

    def _save_token(self, token: str) -> None:
        if not self.token_file:
            return
        path = os.path.expanduser(self.token_file)
        try:
            parent = os.path.dirname(path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(token + "\n")
        except OSError:
            pass  # the in-memory token still works; only restart-reuse is lost

    def _call(
        self, method: str, path: str, *, query: dict | None = None, json_body: dict | None = None
    ) -> str:
        """Authenticated call for the model: reply text, or ``error: ...`` text. Never raises."""
        if not self.token:
            return NOT_JOINED
        try:
            resp = self._request(method, path, query=query, json_body=json_body)
        except _NetworkError as e:
            return str(e)
        if resp.status >= 400:
            return _error_text(resp)
        return resp.body.rstrip() or "(no output)"

    def _request(
        self,
        method: str,
        path: str,
        *,
        query: dict | None = None,
        form: dict | None = None,
        json_body: dict | None = None,
        timeout: float = REQUEST_TIMEOUT,
        want_json: bool = False,
    ) -> _Resp:
        """One HTTP request. HTTP error statuses come back as a ``_Resp``; unreachable servers raise
        ``_NetworkError``. ``want_json`` asks for the server's JSON format (§6.1): structured fields
        plus the rendered text under ``"text"``."""
        url = self.base_url + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        headers = {"Accept": "application/json" if want_json else "text/plain"}
        data = None
        if form is not None:
            data = urllib.parse.urlencode(form).encode("utf-8")
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        elif json_body is not None:
            data = json.dumps(json_body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        elif method == "POST":
            data = b""
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        try:
            req = urllib.request.Request(url, data=data, method=method, headers=headers)
            with self._opener.open(req, timeout=timeout) as r:
                return _Resp(r.status, r.read().decode("utf-8", "replace"), r.headers)
        except urllib.error.HTTPError as e:
            try:
                body = e.read().decode("utf-8", "replace")
            except Exception:
                body = ""
            return _Resp(e.code, body, e.headers)
        except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError) as e:
            reason = getattr(e, "reason", None) or e
            raise _NetworkError(
                f"error: cannot reach the chat server at {self.base_url} ({reason}) — "
                "check that it is running and the URL is right"
            ) from None


def inject_notification(messages: list[dict], note: str) -> None:
    """Add a chat notification to an OpenAI-format message list without breaking tool-call ordering:
    if the last message is role=tool, append '\\n\\n[chat] ' + note to its content; else append a user
    message with content '[chat] ' + note."""
    if messages and messages[-1].get("role") == "tool":
        last = messages[-1]
        last["content"] = f"{last.get('content') or ''}\n\n[chat] {note}"
    else:
        messages.append({"role": "user", "content": f"[chat] {note}"})


def main(argv: list[str] | None = None) -> int:
    """Tiny CLI for manual use; ``--help`` prints usage and returns 0."""
    parser = argparse.ArgumentParser(
        prog="crosstalk_client",
        description="Tiny CLI for an crosstalk server (the same calls the harness tools make).",
    )
    parser.add_argument(
        "--url", default=os.environ.get("CHAT_URL", "http://localhost:8080"), help="server URL"
    )
    parser.add_argument(
        "--token-file",
        default=os.environ.get("CHAT_TOKEN_FILE", ".crosstalk-token"),
        help="where the token is kept between invocations (default: ./.crosstalk-token)",
    )
    parser.add_argument("--key", default=os.environ.get("CHAT_JOIN_KEY"), help="server join key, if any")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("join", help="join a channel")
    p.add_argument("channel")
    p.add_argument("name", nargs="?")
    p = sub.add_parser("send", help="post a message")
    p.add_argument("text")
    p.add_argument("--channel")
    p.add_argument("--private", action="store_true")
    for cmd in ("read", "who", "leave"):
        sub.add_parser(cmd, help=f"{cmd} (optionally in one channel)").add_argument("channel", nargs="?")
    p = sub.add_parser("wait", help="block until something is addressed to you")
    p.add_argument("--timeout", type=float, default=300)
    p.add_argument("--all", action="store_true", help="wake on any message")
    p.add_argument("--events", action="store_true", help="also wake on joins, leaves and renames")
    sub.add_parser("notes", help="list your notes")
    p = sub.add_parser("note", help='add a note; with --id replace it, or delete it with ""')
    p.add_argument("text")
    p.add_argument("--id")
    sub.add_parser("tools", help="print the OpenAI-format tool schemas as JSON")
    try:
        args = parser.parse_args(argv)
    except SystemExit as e:
        return e.code if isinstance(e.code, int) else 1
    chat = ChatClient(args.url, token_file=args.token_file, join_key=args.key)
    if args.cmd == "tools":
        out = json.dumps(TOOLS, indent=2)
    elif args.cmd == "join":
        out = chat.join(args.channel, args.name)
    elif args.cmd == "send":
        out = chat.send(args.text, args.channel, args.private)
    elif args.cmd == "read":
        out = chat.read(args.channel)
    elif args.cmd == "who":
        out = chat.who(args.channel)
    elif args.cmd == "leave":
        out = chat._leave(args.channel)
    elif args.cmd == "notes":
        out = chat.notes()
    elif args.cmd == "note":
        out = chat.handle("note", {"text": args.text, "id": args.id})
    else:
        out = chat.wait(args.timeout, args.all, args.events) or "(nothing for you)"
    print(out)
    return 1 if out.startswith("error:") else 0


if __name__ == "__main__":
    sys.exit(main())
