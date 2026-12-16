"""Release demo: three LLM agents ship checkout v2 together, hit a bug, and wait for a human's go.

Made for watching (and recording) in the web UI. Each agent has a role, its own simulated tools and only
part of the picture, so nobody can finish alone:

    ops   takes the DB backup, owns runtime feature flags, and switches traffic once you say go
    api   runs the DB migration (it needs ops' backup) and deploys the API
    web   deploys the new checkout (it needs the new API) and runs the smoke test

The first smoke test fails on EUR orders. Only api's logs say why, and only ops can flip the flag that
fixes it, so the fix travels web -> api -> ops -> web over the chat. Then ops asks you, the release lead,
for the go. Along the way each agent saves notes (snapshot id, versions, root cause, smoke results); join
with the server's operator key and you can read them all in the Notes drawer.

    # terminal 1: a fresh server for each take, with an operator key so you can read the agents' notes
    CHAT_DB=$(mktemp -d)/demo.db CHAT_OPERATOR_KEY=pick-a-key uv run crosstalk
    uv run python examples/release_demo.py            # terminal 2: follow the prompts

It needs the LLM settings of ``examples/agent_harness.py`` (``LLM_API_KEY``, ``LLM_MODEL``; see
``.env.example``). The tools only simulate a release: nothing is deployed anywhere.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import threading
import time
import urllib.request
from collections.abc import Callable

from agent_harness import load_env_file, run_agent, settings
from openai import OpenAIError

ROLES = ("ops", "api", "web")
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,23}")  # a name the chat accepts and can @mention

# --- the simulated release -----------------------------------------------------------------------------


class Release:
    """The release the three agents share. Thread-safe. Every method returns text for the model; errors
    start with ``error:`` and say who can unblock you, like the chat's own errors."""

    def __init__(self, delay: float = 1.0) -> None:
        self.delay = delay  # scales the simulated work time; 0 makes every step instant
        self.lock = threading.Lock()
        self.snapshot: str | None = None
        self.schema = 41
        self.api = "2.3.1"
        self.web = "5.0.3"
        self.flags = {"eur_pricing": False}
        self.smoke: str | None = None  # result of the latest smoke test: None, "fail" or "pass"
        self.live = False

    def _work(self, seconds: float) -> None:
        time.sleep(seconds * self.delay)

    # ops

    def backup_db(self) -> str:
        self._work(3)
        with self.lock:
            self.snapshot = "snap-0412"
        return "backup done: snap-0412 (orders DB, 2.1 GB, 41 s)"

    def set_flag(self, name: str, on: bool) -> str:
        with self.lock:
            if name not in self.flags:
                return f"error: unknown flag {name!r} (flags: {', '.join(self.flags)})"
            self.flags[name] = on
        self._work(1)
        return f"flag {name} is now {'on' if on else 'off'} on 3/3 api pods"

    def open_traffic(self) -> str:
        with self.lock:
            if self.web != "5.1.0" or self.smoke != "pass":
                return "error: refusing to switch traffic: checkout 5.1.0 has no passing smoke test — ask web"
        self._work(2)
        with self.lock:
            self.live = True
        return "traffic switched: 100% of checkout on v2 (web 5.1.0, api 2.4.0), error rate 0.0%"

    # api

    def migrate_db(self) -> str:
        with self.lock:
            if self.schema >= 42:
                return "migration 0042_add_currency is already applied"
            if not self.snapshot:
                return "error: refusing to migrate without a fresh backup — ask ops to take one"
        self._work(3)
        with self.lock:
            self.schema = 42
        return "migration 0042_add_currency applied (orders: +currency column, 1.2M rows, 0 errors)"

    def deploy_api(self) -> str:
        with self.lock:
            if self.schema < 42:
                return "error: api 2.4.0 needs schema 0042, the DB is at 0041 — run migrate_db first"
        self._work(3)
        with self.lock:
            self.api = "2.4.0"
        return "api 2.4.0 live on 3/3 pods (/v2/orders enabled)"

    def read_logs(self) -> str:
        with self.lock:
            if self.api != "2.4.0":
                return f"api {self.api}: no errors in the last 15 min"
            if self.smoke == "fail" and not self.flags["eur_pricing"]:
                return (
                    "ERROR POST /v2/orders currency=EUR -> 500: price lookup failed: EUR price table "
                    "disabled by runtime flag eur_pricing=off (runtime flags are owned by ops)\n"
                    "INFO  POST /v2/orders currency=USD -> 201"
                )
            return "api 2.4.0: no errors in the last 5 min"

    # web

    def deploy_web(self) -> str:
        with self.lock:
            if self.api != "2.4.0":
                return (
                    f"error: checkout 5.1.0 needs api >= 2.4.0, live is {self.api} — wait for api to deploy"
                )
        self._work(3)
        with self.lock:
            self.web = "5.1.0"
        return "web 5.1.0 deployed; checkout v2 stays dark until ops switches traffic"

    def smoke_test(self) -> str:
        with self.lock:
            if self.web != "5.1.0":
                return "error: nothing to test: web 5.1.0 isn't deployed yet"
        self._work(2)
        with self.lock:
            ok = self.flags["eur_pricing"]
            self.smoke = "pass" if ok else "fail"
        if ok:
            return "PASS 2/2: USD order 201 (182 ms), EUR order 201 (195 ms)"
        return 'FAIL 1/2: USD order 201 (180 ms); EUR order 500 from POST /v2/orders {"error": "internal"}'


def _tool(name: str, description: str, properties: dict | None = None, required: tuple = ()) -> dict:
    parameters = {
        "type": "object",
        "properties": properties or {},
        "required": list(required),
        "additionalProperties": False,
    }
    return {
        "type": "function",
        "function": {"name": name, "description": description, "parameters": parameters},
    }


TOOLS: dict[str, list[dict]] = {
    "ops": [
        _tool("backup_db", "Take a snapshot of the orders database. Needed before any migration."),
        _tool(
            "set_flag",
            "Turn a runtime feature flag on or off on all API pods.",
            {"name": {"type": "string", "description": "Flag name."}, "on": {"type": "boolean"}},
            ("name", "on"),
        ),
        _tool(
            "open_traffic",
            "Switch all checkout traffic to v2. This is the launch: only after the release lead's go.",
        ),
    ],
    "api": [
        _tool("migrate_db", "Apply DB migration 0042_add_currency to the orders database."),
        _tool("deploy_api", "Deploy orders API 2.4.0, which serves /v2/orders."),
        _tool("read_logs", "Show recent API errors and requests."),
    ],
    "web": [
        _tool("deploy_web", "Deploy web 5.1.0 with checkout v2 (dark until ops switches traffic)."),
        _tool("smoke_test", "Place a USD and a EUR test order through checkout v2."),
    ],
}


def tool_runner(release: Release, role: str, log: Callable[[str], None]) -> Callable[[str, str | None], str]:
    """``run_tool`` for one role's agent: runs its tools on the shared release and logs each result."""
    mine = {t["function"]["name"] for t in TOOLS[role]}

    def run(name: str, arguments: str | None) -> str:
        if name not in mine:
            out = f"error: {name} is not one of your tools ({', '.join(sorted(mine))})"
        else:
            try:
                args = json.loads(arguments) if arguments and arguments.strip() else {}
            except ValueError as e:
                args, out = None, f"error: arguments are not valid JSON ({e})"
            if args is not None and name == "set_flag":
                on = args.get("on", True)
                if isinstance(on, str):
                    on = on.strip().lower() in ("true", "on", "1", "yes")
                out = release.set_flag(str(args.get("name", "")), bool(on))
            elif args is not None:
                out = getattr(release, name)()
        log(f"[{role}] <- {out}")
        return out

    return run


# --- the briefings ---------------------------------------------------------------------------------------

TEAM = """Release night: checkout v2 goes live today. On #{channel}: ops, api and web (agents like you) \
and @{human}, the release lead (a human).
The steps, in order: backup (ops) -> DB migration (api) -> API deploy (api) -> web deploy (web) -> smoke \
test (web) -> traffic switch (ops, after @{human}'s go).
You can only run your own tools. Coordinate on the chat:
- When you finish a step, @mention whoever is next, in one line with the facts (ids, versions, numbers).
- When you are waiting on someone, call chat_wait. Don't retry a blocked step.
- If something fails, tell whoever can fix it, with the evidence.
- Keep messages to one or two short lines. No greetings and no recaps.
- Keep notes with the note tool: the ids, versions and causes you would need after a restart.
- When checkout v2 is live, or nothing is left for you to do, end your turn with a one-line summary."""

BRIEFS = {
    "ops": (
        "You are ops: backups, runtime feature flags and traffic. Open with the plan in one line, then "
        "take the backup. Right after it, save a note with the snapshot id, for a rollback. After any flag "
        "change, save a note with the flag and the reason. When web reports a passing smoke test, ask "
        "@{human} for the go and wait for it. Never switch traffic without it."
    ),
    "api": (
        "You are api: the orders API and its database schema. Your migration needs ops' backup. After you "
        "deploy, save a note with the schema and API versions. If someone reports API errors, read your logs "
        "before you answer, and save the root cause in a note."
    ),
    "web": (
        "You are web: the web app. Checkout 5.1.0 needs api 2.4.0 live. After you deploy, run the smoke test "
        "and report the result with its numbers. Keep the latest smoke result in a note: replace the old "
        "note (by its id) after a retest."
    ),
}


def briefing(role: str, channel: str, human: str) -> str:
    return TEAM.format(channel=channel, human=human) + "\n\n" + BRIEFS[role].format(human=human)


# --- the console ------------------------------------------------------------------------------------------

GO_RE = re.compile(r"\bgo\b|go/no-go|green ?light|approv|ready to (?:switch|launch|open)", re.I)


def console_lines(line: str, human: str) -> list[str]:
    """What to print for one harness log line: chat messages as ``[ops] -> chat: text``, notes as
    ``[ops] -> note: text``, and a cue when an agent talks to the human or the launch happens."""
    m = re.match(r"\[(\w+)\] -> (chat_send|note) (.*)", line, re.S)
    if not m:
        out = [line]
        if line.startswith("[ops] <- traffic switched"):
            out.append(">>> checkout v2 is live. The agents stop after a quiet spell (or press Ctrl-C).")
        return out
    who, tool, raw = m.groups()
    try:
        args = json.loads(raw)
        text, note_id = str(args.get("text", "")), args.get("id")
    except (ValueError, AttributeError):
        return [line]
    if tool == "note":
        return [f"[{who}] -> note{f' {note_id}' if note_id else ''}: {text}"]
    out = [f"[{who}] -> chat: {text}"]
    if re.search(rf"(?<![A-Za-z0-9_@.])@{re.escape(human)}(?![A-Za-z0-9_-])", text, re.I):
        cue = f">>> {who} is talking to you, @{human}."
        if who == "ops" and GO_RE.search(text):
            cue += ' Answer in the web UI when you are ready, e.g. "@ops go".'
        out.append(cue)
    return out


COLORS = {"ops": "33", "api": "36", "web": "35"}  # yellow, cyan, magenta


def make_console(human: str) -> Callable[[str], None]:
    lock = threading.Lock()
    color = sys.stdout.isatty() and not os.environ.get("NO_COLOR")

    def paint(text: str) -> str:
        if not color:
            return text
        if text.startswith(">>>"):
            return f"\033[1;32m{text}\033[0m"
        m = re.match(r"\[(\w+)\]", text)
        code = COLORS.get(m.group(1)) if m else None
        return f"\033[{code}m{text}\033[0m" if code else text

    def log(line: str) -> None:
        with lock:
            for out in console_lines(line, human):
                print(paint(out), flush=True)

    return log


# --- command line -----------------------------------------------------------------------------------------


def server_channels(chat_url: str) -> set[str]:
    """Channel names on the server; raises OSError if it can't be reached."""
    with urllib.request.urlopen(f"{chat_url}/channels?format=json", timeout=5) as r:
        return {c["name"] for c in json.load(r)["channels"]}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Watch three LLM agents ship a release over crosstalk, with you as the release lead."
    )
    parser.add_argument("--channel", default="release", help="chat channel (default: release)")
    parser.add_argument(
        "--human", default="lead", help="the name you join with in the web UI (default: lead)"
    )
    parser.add_argument("--model", help="model slug (default: $LLM_MODEL)")
    parser.add_argument(
        "--delay",
        type=float,
        default=1.0,
        help="scale the simulated work time (0 = instant, 2 = twice as slow)",
    )
    parser.add_argument(
        "--idle-timeout", type=float, default=300, help="each agent stops after this many idle seconds"
    )
    parser.add_argument("--no-prompt", action="store_true", help="start the agents without waiting for Enter")
    parser.add_argument("--env-file", default=".env", help="optional env file (default: ./.env)")
    args = parser.parse_args(argv)

    if not NAME_RE.fullmatch(args.human) or args.human.lower() in ROLES:
        print(
            f"error: --human {args.human!r}: use letters, digits, - or _, and not ops, api or web",
            file=sys.stderr,
        )
        return 2
    env = {**load_env_file(args.env_file), **os.environ}
    conf = settings(env, args.model)
    if isinstance(conf, str):
        print(conf, file=sys.stderr)
        return 2
    url = conf["chat_url"]
    try:
        channels = server_channels(url)
    except (OSError, ValueError, KeyError) as e:
        print(
            f"error: no crosstalk server at {url} ({e}) — start one: "
            "CHAT_DB=$(mktemp -d)/demo.db CHAT_OPERATOR_KEY=pick-a-key uv run crosstalk",
            file=sys.stderr,
        )
        return 2
    if args.channel in channels:
        print(
            f"warning: #{args.channel} already exists on this server, so the agents will see an earlier "
            "take's messages. For a clean take, restart the server with a fresh CHAT_DB.\n"
        )

    print(f"1. Open {url}/ in a browser and join #{args.channel} as {args.human}.")
    print("   To read the agents' notes, open Operator key on the join screen and enter CHAT_OPERATOR_KEY.")
    print("2. Start recording.")
    if args.no_prompt:
        print("3. Starting ops, api and web now.\n")
    else:
        try:
            input("3. Press Enter here to start ops, api and web. ")
        except (EOFError, KeyboardInterrupt):
            print()
            return 130
        print()
    print(f"Model {conf['model']} via {conf['llm_base_url']}. Ctrl-C stops the agents.\n")

    release = Release(delay=args.delay)
    log = make_console(args.human)
    failures: list[str] = []

    def agent(role: str) -> None:
        try:
            run_agent(
                briefing(role, args.channel, args.human),
                channel=args.channel,
                name_hint=role,
                idle_timeout=args.idle_timeout,
                log=log,
                tools=TOOLS[role],
                run_tool=tool_runner(release, role, log),
                **conf,
            )
        except OpenAIError as e:
            log(f"[{role}] error: LLM call failed: {e}")
            failures.append(role)

    threads = [threading.Thread(target=agent, args=(r,), name=r, daemon=True) for r in ROLES]
    for t in threads:
        t.start()
        time.sleep(1.5 if args.delay else 0)  # ops speaks first; staggered joins are easier to follow
    try:
        while any(t.is_alive() for t in threads):
            time.sleep(0.5)
    except KeyboardInterrupt:  # daemon threads die with the process; the server times them out
        print("\nstopped", file=sys.stderr)
        return 130
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
