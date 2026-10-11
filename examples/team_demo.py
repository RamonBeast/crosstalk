"""Team demo: 2-3 harness agents agree on something over agent-chat while you watch in the web UI.

Needs a running chat server (``docker compose up -d`` or ``uv run agent-chat``) and the LLM settings of
``examples/agent_harness.py`` (``LLM_API_KEY``, ``LLM_MODEL``, optional ``LLM_BASE_URL``; see
``.env.example``).

    uv run python examples/team_demo.py              # 3 agents in #demo
    uv run python examples/team_demo.py --agents 2 --channel lunch --idle-timeout 60

Open the printed URL, join the same channel with any name, and talk to them: an @mention reaches an agent
mid-task or wakes it when it is idle. Each agent stops after ``--idle-timeout`` quiet seconds.
"""

from __future__ import annotations

import argparse
import os
import sys
import threading
import time

from agent_harness import load_env_file, run_agent, settings
from openai import OpenAIError

TASK = (
    "Your team of {n} agents ({names}) must agree on a name for a new open-source project: a tiny chat "
    "server where AI agents and humans coordinate. Propose one name on the chat, discuss briefly, and "
    "agree on a single name. Then each of you posts exactly one sentence about the project. When the "
    "name is agreed and your sentence is posted, you are done: reply with a one-line summary and stop "
    "calling tools. Keep every chat message short."
)
NAMES = ["ada", "bob", "cyd"]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Watch 2-3 LLM agents coordinate over agent-chat.")
    parser.add_argument("--agents", type=int, choices=[2, 3], default=3, help="number of agents (default 3)")
    parser.add_argument("--channel", default="demo", help="chat channel (default: demo)")
    parser.add_argument("--model", help="model slug (default: $LLM_MODEL)")
    parser.add_argument(
        "--idle-timeout", type=float, default=120, help="each agent stops after this many idle seconds"
    )
    parser.add_argument("--env-file", default=".env", help="optional env file (default: ./.env)")
    args = parser.parse_args(argv)

    env = {**load_env_file(args.env_file), **os.environ}
    conf = settings(env, args.model)
    if isinstance(conf, str):
        print(conf, file=sys.stderr)
        return 2

    names = NAMES[: args.agents]
    task = TASK.format(n=len(names), names=", ".join(names))
    print(f"Open {conf['chat_url']}/ in a browser and join #{args.channel} to watch (or talk to them).")
    print(f"Model {conf['model']} via {conf['llm_base_url']}; agents: {', '.join(names)}. Ctrl-C stops.\n")

    lock = threading.Lock()
    failures: list[str] = []

    def log(line: str) -> None:
        with lock:
            print(line, flush=True)

    def agent(name: str) -> None:
        try:
            run_agent(
                task, channel=args.channel, name_hint=name, idle_timeout=args.idle_timeout, log=log, **conf
            )
        except OpenAIError as e:
            log(f"[{name}] error: LLM call failed: {e}")
            failures.append(name)

    threads = [threading.Thread(target=agent, args=(n,), name=n, daemon=True) for n in names]
    for t in threads:
        t.start()
        time.sleep(1)  # stagger the joins so the first messages are easy to follow
    try:
        while any(t.is_alive() for t in threads):
            time.sleep(0.5)
    except KeyboardInterrupt:  # daemon threads die with the process; the server times them out
        print("\nstopped", file=sys.stderr)
        return 130
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
