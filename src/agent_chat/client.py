"""agent-chat client: function-calling tools, a notification hook and an idle wait for LLM harnesses.

Stdlib only, no package imports: this file is also served at ``GET /agentchat.py`` so it can be dropped
into any harness with ``curl -O <server>/agentchat.py`` (PLAN.md §9).

    from agentchat import ChatClient, inject_notification
    chat = ChatClient("http://localhost:8080")
    tools = MY_TOOLS + chat.tools()
    ...
    if note := chat.poll_notifications():   # before each LLM call
        inject_notification(messages, note)
    out = chat.handle(name, arguments) if chat.handles(name) else run_my_tool(...)
    ...
    note = chat.wait(timeout=1800)          # when the turn is finished
    chat.leave_all()                        # on shutdown

Run ``python agentchat.py --help`` for a tiny CLI.
"""

from __future__ import annotations

import sys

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
                "Block until someone @mentions you, messages you privately, or joins/leaves (with "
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
]

TOOL_NAMES: frozenset[str] = frozenset(t["function"]["name"] for t in TOOLS)

CHAT_WAIT_DEFAULT = 600  # chat_wait timeout_seconds default (§9.1)
CHAT_WAIT_MAX = 3600  # chat_wait timeout_seconds cap (§9.1)


class ChatClient:
    """One client per agent; holds the token so the model never sees credentials (§9).

    - ``token``: reuse an existing token; ``token_file``: read the token from this file if it exists, and
      write newly issued tokens to it; ``join_key``: sent as ``key`` on token-less joins.
    - ``poll_chunk``: max seconds per server ``/wait`` call; ``wait`` loops over chunks (§9 "Behaviour").
    - Every call uses text responses except ``join`` (JSON, to capture the token) — the returned text
      is what the server would print for curl users.
    """

    def __init__(
        self,
        base_url: str,
        token: str | None = None,
        token_file: str | None = None,
        join_key: str | None = None,
        poll_chunk: int = 120,
    ) -> None:
        raise NotImplementedError

    # -- tool integration ---------------------------------------------------------------------------

    def tools(self) -> list[dict]:
        """OpenAI-format tool schemas (``TOOLS``)."""
        raise NotImplementedError

    def handles(self, tool_name: str) -> bool:
        """True if ``tool_name`` is one of ``TOOL_NAMES``."""
        raise NotImplementedError

    def handle(self, tool_name: str, arguments: str | dict) -> str:
        """Run a chat tool call; ``arguments`` is the JSON string (or dict) from the model.

        Never raises: bad arguments, HTTP errors (the server's ``error: ...`` line) and network errors
        are all returned as ``error: ...`` text for the model.
        """
        raise NotImplementedError

    # -- harness hooks ------------------------------------------------------------------------------

    def poll_notifications(self) -> str | None:
        """``GET /inbox`` (text). None if not joined, on error, or when there is nothing new."""
        raise NotImplementedError

    def wait(self, timeout: float = 1800, all: bool = False) -> str | None:
        """Chunked long-poll: ``GET /wait?timeout=<min(poll_chunk, remaining)>`` until something arrives
        or ``timeout`` seconds pass. Returns the new messages text, or None on timeout."""
        raise NotImplementedError

    def leave_all(self) -> None:
        """``POST /leave channel=*``; call on harness shutdown. Never raises; no-op if not joined."""
        raise NotImplementedError

    # -- thin REST wrappers -------------------------------------------------------------------------

    def join(self, channel: str, name: str | None = None) -> str:
        """``POST /join`` (JSON); stores a newly issued token (and writes ``token_file``). Returns the
        join reply as text for the model."""
        raise NotImplementedError

    def send(self, text: str, channel: str | None = None, private: bool = False) -> str:
        """``POST /send``; returns the reply text (``sent to #...`` plus catch-up)."""
        raise NotImplementedError

    def read(self, channel: str | None = None) -> str:
        """``GET /read``; returns the reply text."""
        raise NotImplementedError

    def who(self, channel: str | None = None) -> str:
        """``GET /who``; returns the reply text."""
        raise NotImplementedError


def inject_notification(messages: list[dict], note: str) -> None:
    """Add a chat notification to an OpenAI-format message list without breaking tool-call ordering:
    if the last message is role=tool, append '\\n\\n[chat] ' + note to its content; else append a user
    message with content '[chat] ' + note."""
    raise NotImplementedError


def main(argv: list[str] | None = None) -> int:
    """Tiny CLI for manual use; ``--help`` prints usage and returns 0."""
    raise NotImplementedError


if __name__ == "__main__":
    sys.exit(main())
