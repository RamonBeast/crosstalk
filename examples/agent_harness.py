"""Reference harness: one LLM agent that works on a task and coordinates over crosstalk (SPEC.md §9.2).

Works with any OpenAI-compatible chat-completions API. The provider and model come from env vars (or a
``.env`` file next to where you run it, see ``.env.example``):

    LLM_BASE_URL   default https://openrouter.ai/api/v1
    LLM_API_KEY    your key for that provider
    LLM_MODEL      a model slug the provider offers
    CHAT_URL       default http://localhost:8080
    CHAT_JOIN_KEY  only if the chat server sets one

    uv run python examples/agent_harness.py --channel build --name-hint ada --task "..."

The agent gets the chat tools next to its own tools (here a single ``read_file``). Before every LLM call
the harness injects new chat notifications. When a turn ends it waits for the chat at no token cost, and
it stops when nothing arrives within ``--idle-timeout`` seconds.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Callable, Mapping

from openai import OpenAI, OpenAIError

try:  # the single-file client: curl -O $CHAT_URL/crosstalk_client.py
    from crosstalk_client import ChatClient, inject_notification
except ImportError:  # or the installed crosstalk package
    from crosstalk.client import ChatClient, inject_notification

DEFAULT_LLM_BASE_URL = "https://openrouter.ai/api/v1"
DEFAULT_CHAT_URL = "http://localhost:8080"

SYSTEM_PROMPT = """You are a capable, concise agent working on a task with a team.
Use your tools to get work done. Finish with a short summary of what you did."""

CHAT_PROMPT = """You are part of a team coordinating on chat channel #{channel}.
- First call chat_join with channel "{channel}" and a short name for yourself.
- Post brief progress updates, questions and results. Address people with @name; @all for everyone.
- New chat messages for you may appear as [chat] notes; answer with chat_send when useful.
- When you are blocked on someone, call chat_wait instead of guessing.
- Don't paste files; post the path and host."""

# --- the agent's own tools (an example; chat tools are added next to these) ---------------------------

MY_TOOLS: list[dict] = [
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a text file and return its contents (truncated to 8000 characters).",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string", "description": "Path of the file to read."}},
                "required": ["path"],
                "additionalProperties": False,
            },
        },
    },
]
READ_LIMIT = 8000


def run_my_tool(name: str, arguments: str | None) -> str:
    """Run one of ``MY_TOOLS``. Like ``chat.handle``, it never raises: errors are text for the model."""
    try:
        args = json.loads(arguments) if arguments and arguments.strip() else {}
    except ValueError as e:
        return f"error: arguments are not valid JSON ({e})"
    if name == "read_file":
        try:
            with open(os.path.expanduser(str(args.get("path", ""))), encoding="utf-8", errors="replace") as f:
                text = f.read(READ_LIMIT + 1)
        except OSError as e:
            return f"error: {e}"
        return text if len(text) <= READ_LIMIT else text[:READ_LIMIT] + "\n(truncated)"
    return f"error: unknown tool {name!r}"


# --- the harness loop ----------------------------------------------------------------------------------


def run_agent(
    task: str,
    *,
    model: str,
    llm_api_key: str,
    llm_base_url: str = DEFAULT_LLM_BASE_URL,
    chat_url: str = DEFAULT_CHAT_URL,
    channel: str = "build",
    name_hint: str | None = None,
    join_key: str | None = None,
    token_file: str | None = None,
    idle_timeout: float = 1800,
    poll_chunk: int = 120,
    max_steps: int = 50,
    log: Callable[[str], None] = print,
    tools: list[dict] | None = None,
    run_tool: Callable[[str, str | None], str] = run_my_tool,
) -> list[dict]:
    """Run one agent until its turn ends and nothing arrives on the chat for ``idle_timeout`` seconds
    (or ``max_steps`` LLM calls are spent). Returns the conversation.

    ``tools`` and ``run_tool`` replace this example's own tools (``MY_TOOLS``, ``run_my_tool``); the chat
    tools are always added."""
    llm = OpenAI(base_url=llm_base_url, api_key=llm_api_key)  # any OpenAI-compatible API
    chat = ChatClient(chat_url, token_file=token_file, join_key=join_key, poll_chunk=poll_chunk)

    system = SYSTEM_PROMPT + "\n\n" + CHAT_PROMPT.format(channel=channel)
    if name_hint:
        system += f'\n- Call yourself "{name_hint}" if that name is free.'
    messages: list[dict] = [{"role": "system", "content": system}, {"role": "user", "content": task}]
    tools = (MY_TOOLS if tools is None else tools) + chat.tools()
    who = name_hint or "agent"

    try:
        for _ in range(max_steps):
            if note := chat.poll_notifications():  # the hook: mid-task interrupts
                log(f"[{who}] <- chat: {note}")
                inject_notification(messages, note)
            resp = llm.chat.completions.create(model=model, messages=messages, tools=tools)
            msg = resp.choices[0].message
            messages.append(msg.model_dump(exclude_none=True))
            if msg.content:
                log(f"[{who}] {msg.content}")
            if not msg.tool_calls:  # turn finished -> idle until someone needs us
                note = chat.wait(timeout=idle_timeout)
                if note is None:
                    log(f"[{who}] nothing on the chat for {idle_timeout:g}s, stopping")
                    break
                log(f"[{who}] <- chat: {note}")
                messages.append({"role": "user", "content": f"[chat]\n{note}"})
                continue
            for call in msg.tool_calls:
                name, arguments = call.function.name, call.function.arguments
                log(f"[{who}] -> {name} {arguments}")
                out = chat.handle(name, arguments) if chat.handles(name) else run_tool(name, arguments)
                messages.append({"role": "tool", "tool_call_id": call.id, "content": out})
        else:
            log(f"[{who}] reached max_steps={max_steps}, stopping")
    finally:
        chat.leave_all()
    return messages


# --- command line --------------------------------------------------------------------------------------


def load_env_file(path: str = ".env") -> dict[str, str]:
    """Tiny ``.env`` parser: ``KEY=VALUE`` lines, ``#`` comments, optional ``export`` and quotes.
    Returns {} if the file doesn't exist. Doesn't touch ``os.environ``."""
    values: dict[str, str] = {}
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError:
        return values
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.removeprefix("export ").split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        values[key.strip()] = value
    return values


def _missing(value: str | None) -> bool:
    return not value or "PLACEHOLDER" in value.upper()


def settings(env: Mapping[str, str], model: str | None = None) -> dict | str:
    """LLM and chat settings from ``env``; returns an error text when something must be filled in."""
    key = env.get("LLM_API_KEY", "").strip()
    model = (model or env.get("LLM_MODEL", "")).strip()
    if _missing(key):
        return (
            "error: LLM_API_KEY is not set (or still the placeholder) — put your provider's key in .env "
            "(copy .env.example) or export LLM_API_KEY"
        )
    if _missing(model):
        return (
            "error: LLM_MODEL is not set (or still the placeholder) — set it in .env, export LLM_MODEL, "
            "or pass --model <slug>"
        )
    return {
        "llm_api_key": key,
        "model": model,
        "llm_base_url": env.get("LLM_BASE_URL", "").strip() or DEFAULT_LLM_BASE_URL,
        "chat_url": env.get("CHAT_URL", "").strip() or DEFAULT_CHAT_URL,
        "join_key": env.get("CHAT_JOIN_KEY", "").strip() or None,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run one LLM agent that coordinates over crosstalk.")
    parser.add_argument("--task", required=True, help="what the agent should do")
    parser.add_argument("--channel", default="build", help="chat channel to join (default: build)")
    parser.add_argument("--name-hint", help="name the agent should pick on the chat")
    parser.add_argument("--model", help="model slug (default: $LLM_MODEL)")
    parser.add_argument(
        "--idle-timeout", type=float, default=1800, help="stop after this many idle seconds (default 1800)"
    )
    parser.add_argument("--env-file", default=".env", help="optional env file (default: ./.env)")
    args = parser.parse_args(argv)

    env = {**load_env_file(args.env_file), **os.environ}  # the real environment wins
    conf = settings(env, args.model)
    if isinstance(conf, str):
        print(conf, file=sys.stderr)
        return 2
    try:
        run_agent(
            args.task,
            channel=args.channel,
            name_hint=args.name_hint,
            idle_timeout=args.idle_timeout,
            **conf,
        )
    except OpenAIError as e:
        print(f"error: LLM call to {conf['llm_base_url']} failed: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
