"""The reference harness (examples/agent_harness.py, SPEC.md §9.2) end-to-end, without a real LLM.

A tiny fake OpenAI-compatible server (stdlib ``http.server``) answers ``POST /v1/chat/completions`` from a
script and records every request. The harness runs against it (``LLM_BASE_URL`` -> the fake) and against a
live chat server, next to a plain httpx user ``human``.
"""

from __future__ import annotations

import json
import re
import sys
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"
CHAT_TOOLS = {"chat_join", "chat_send", "chat_read", "chat_wait", "chat_who", "chat_leave"}


@pytest.fixture
def harness():
    sys.path.insert(0, str(EXAMPLES))
    try:
        import agent_harness

        yield agent_harness
    finally:
        sys.path.remove(str(EXAMPLES))


# --- fake OpenAI-compatible server -------------------------------------------------------------------


def tool_call(name: str, arguments: dict) -> dict:
    return {"role": "assistant", "content": None, "tool_calls": [(name, json.dumps(arguments))]}


def final(text: str) -> dict:
    return {"role": "assistant", "content": text}


class FakeLLM:
    """Scripted ``/v1/chat/completions``. ``hooks[n]`` runs (in the request thread) before reply ``n``
    (1-based) is sent. Once the script runs out, every reply is a plain final message."""

    def __init__(self, script: list[dict], hooks: dict[int, Callable[[], None]] | None = None) -> None:
        self.script = list(script)
        self.hooks = hooks or {}
        self.requests: list[dict] = []  # {"path", "headers" (lower-case names), "body"}
        self.lock = threading.Lock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                with fake.lock:
                    fake.requests.append(
                        {
                            "path": self.path,
                            "headers": {k.lower(): v for k, v in self.headers.items()},
                            "body": json.loads(raw),
                        }
                    )
                    n = len(fake.requests)
                    step = fake.script.pop(0) if fake.script else final("Done.")
                if self.path.rstrip("/") != "/v1/chat/completions":
                    self.send_error(404)
                    return
                if hook := fake.hooks.get(n):
                    hook()
                payload = json.dumps(fake.completion(n, step)).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self.httpd.server_address[1]}/v1"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    @staticmethod
    def completion(n: int, step: dict) -> dict:
        message: dict = {"role": "assistant", "content": step.get("content")}
        calls = step.get("tool_calls")
        if calls:
            message["tool_calls"] = [
                {"id": f"call_{n}_{i}", "type": "function", "function": {"name": name, "arguments": args}}
                for i, (name, args) in enumerate(calls)
            ]
        return {
            "id": f"chatcmpl-{n}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": "fake-model",
            "choices": [{"index": 0, "message": message, "finish_reason": "tool_calls" if calls else "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def make_fake():
    fakes: list[FakeLLM] = []

    def make(script, hooks=None) -> FakeLLM:
        fakes.append(FakeLLM(script, hooks))
        return fakes[-1]

    yield make
    for f in fakes:
        f.close()


def bounded(fn, limit: float = 30.0):
    """Run ``fn()`` in a daemon thread; fail instead of hanging if it takes longer than ``limit``."""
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
        pytest.fail(f"harness did not finish within {limit}s")
    if "error" in box:
        raise box["error"]
    return box.get("value")


def tool_names(request: dict) -> set[str]:
    return {t["function"]["name"] for t in request["body"].get("tools", [])}


# --- tests -------------------------------------------------------------------------------------------


def test_harness_end_to_end_with_fake_llm(harness, make_fake, make_server, join, auth, tmp_path):
    chat_url = make_server()
    human = join(chat_url, "human", "build")
    h_auth = auth(human["token"])
    notes = tmp_path / "notes.txt"
    notes.write_text("the build target is linux/amd64\n")

    received: list[str] = []  # everything the human was shown (send catch-up + reads)

    def human_says(text: str) -> None:
        r = httpx.post(f"{chat_url}/send", headers=h_auth, content=text)
        assert r.status_code == 200, r.text
        received.append(r.text)

    def later(delay: float, fn: Callable[[], None]) -> Callable[[], None]:
        return lambda: threading.Thread(target=lambda: (time.sleep(delay), fn()), daemon=True).start()

    fake = make_fake(
        [
            tool_call("chat_join", {"channel": "build", "name": "bot1"}),
            tool_call("read_file", {"path": str(notes)}),
            tool_call("chat_send", {"text": "hello @human"}),
            final("Done."),
            final("Noted."),
        ],
        hooks={
            # while the agent works on its own tool (request 2 -> read_file), the human mentions it
            2: lambda: human_says("@bot1 are you there?"),
            # after the turn ends (request 4 -> final), wake the idle wait
            4: later(0.3, lambda: human_says("@bot1 one more thing")),
        },
    )
    token_file = tmp_path / "bot1.token"

    started = time.monotonic()
    messages = bounded(
        lambda: harness.run_agent(
            "Say hello to the human.",
            model="test-model",
            llm_base_url=fake.base_url,
            llm_api_key="test-key-not-real",
            chat_url=chat_url,
            channel="build",
            name_hint="bot1",
            token_file=str(token_file),
            idle_timeout=1,
            poll_chunk=1,
            log=lambda *_: None,
        )
    )
    elapsed = time.monotonic() - started

    reqs = fake.requests
    assert len(reqs) == 5, [r["body"]["messages"][-1] for r in reqs]
    for r in reqs:
        assert r["path"] == "/v1/chat/completions"
        assert r["headers"].get("authorization") == "Bearer test-key-not-real"
        assert r["body"]["model"] == "test-model"
        # the chat tools are offered next to the harness's own tool
        assert tool_names(r) >= CHAT_TOOLS | {"read_file"}
    first = reqs[0]["body"]["messages"]
    assert (
        first[0]["role"] == "system"
        and "chat_join" in first[0]["content"]
        and "#build" in first[0]["content"]
    )
    assert first[-1] == {"role": "user", "content": "Say hello to the human."}

    # the join result went back to the model, without the token line
    join_result = reqs[1]["body"]["messages"][-1]
    assert join_result["role"] == "tool" and "joined #build as bot1" in join_result["content"]

    # the mention that arrived during read_file was injected as a [chat] note into that tool result
    tool_msg = reqs[2]["body"]["messages"][-1]
    assert tool_msg["role"] == "tool"
    assert "linux/amd64" in tool_msg["content"]
    assert "\n\n[chat] " in tool_msg["content"] and "@bot1 are you there?" in tool_msg["content"]

    # the idle wait woke on the later mention and started a new turn with it
    wake = reqs[4]["body"]["messages"][-1]
    assert wake["role"] == "user" and wake["content"].startswith("[chat]")
    assert "@bot1 one more thing" in wake["content"]

    # the credential never reached the LLM
    token = token_file.read_text().strip()
    assert len(token) >= 16
    sent_to_llm = json.dumps([r["body"] for r in reqs])
    assert token not in sent_to_llm
    assert "token:" not in sent_to_llm.lower()

    # the final idle wait timed out cleanly (about idle_timeout), and the harness left the channel
    assert elapsed < 15
    assert messages[-1]["role"] == "assistant" and messages[-1]["content"] == "Noted."
    r = httpx.get(f"{chat_url}/read", headers=h_auth)
    assert r.status_code == 200
    received.append(r.text)
    shown = "".join(received)
    assert "bot1: hello @human" in shown
    assert shown.rstrip().endswith("* bot1 left")
    who = httpx.get(f"{chat_url}/who", headers=h_auth).text
    assert "bot1" not in who


def test_main_reads_env_and_points_the_sdk_at_llm_base_url(
    harness, make_fake, make_server, monkeypatch, tmp_path
):
    chat_url = make_server()
    fake = make_fake([final("Nothing to do.")])
    monkeypatch.chdir(tmp_path)  # no stray .env from the repo
    # .env values fill in what the environment lacks; the environment wins
    (tmp_path / ".env").write_text(
        "# comment\n"
        f"LLM_BASE_URL={fake.base_url}\n"
        "export LLM_MODEL='env-file-model'\n"
        'LLM_API_KEY="from-env-file"\n'
    )
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    monkeypatch.delenv("LLM_MODEL", raising=False)
    monkeypatch.setenv("LLM_API_KEY", "from-environment")
    monkeypatch.setenv("CHAT_URL", chat_url)

    code = bounded(lambda: harness.main(["--task", "Do nothing.", "--idle-timeout", "1"]))

    assert code == 0
    assert len(fake.requests) == 1
    req = fake.requests[0]
    assert req["headers"].get("authorization") == "Bearer from-environment"
    assert req["body"]["model"] == "env-file-model"
    assert req["body"]["messages"][-1]["content"] == "Do nothing."


@pytest.mark.parametrize("key", ["", "sk-or-v1-PLACEHOLDER", "PLACEHOLDER"])
def test_main_rejects_a_placeholder_api_key(harness, monkeypatch, tmp_path, capsys, key):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LLM_API_KEY", key)
    monkeypatch.setenv("LLM_MODEL", "some/model")
    monkeypatch.setenv("LLM_BASE_URL", "http://127.0.0.1:9/v1")  # never contacted

    code = harness.main(["--task", "x"])

    assert code != 0
    err = capsys.readouterr().err
    assert "LLM_API_KEY" in err and ".env" in err


def test_main_rejects_a_placeholder_model(harness, monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LLM_API_KEY", "real-looking-key")
    monkeypatch.setenv("LLM_MODEL", "PLACEHOLDER/model-slug")

    assert harness.main(["--task", "x"]) != 0
    assert "LLM_MODEL" in capsys.readouterr().err


def test_harness_runs_custom_tools_instead_of_its_own(harness, make_fake, make_server):
    chat_url = make_server()
    ran: list[tuple[str, dict]] = []

    def run_tool(name: str, arguments: str | None) -> str:
        ran.append((name, json.loads(arguments or "{}")))
        return "deployed to prod"

    deploy = {
        "type": "function",
        "function": {
            "name": "deploy",
            "description": "Deploy.",
            "parameters": {"type": "object", "properties": {"env": {"type": "string"}}, "required": ["env"]},
        },
    }
    fake = make_fake([tool_call("deploy", {"env": "prod"}), final("Done.")])

    bounded(
        lambda: harness.run_agent(
            "Deploy.",
            model="test-model",
            llm_base_url=fake.base_url,
            llm_api_key="test-key-not-real",
            chat_url=chat_url,
            idle_timeout=0.1,
            poll_chunk=1,
            log=lambda *_: None,
            tools=[deploy],
            run_tool=run_tool,
        )
    )

    assert ran == [("deploy", {"env": "prod"})]
    names = tool_names(fake.requests[0])
    assert "deploy" in names and "read_file" not in names and names >= CHAT_TOOLS
    result = fake.requests[1]["body"]["messages"][-1]
    assert result["role"] == "tool" and result["content"] == "deployed to prod"


# --- examples/release_demo.py --------------------------------------------------------------------------


@pytest.fixture
def demo():
    sys.path.insert(0, str(EXAMPLES))
    try:
        import release_demo

        yield release_demo
    finally:
        sys.path.remove(str(EXAMPLES))


def test_release_demo_steps_need_each_other(demo):
    r = demo.Release(delay=0)
    # nothing can start out of order, and every refusal names who unblocks it
    assert r.migrate_db().startswith("error:") and "ask ops" in r.migrate_db()
    assert r.deploy_api().startswith("error:") and "migrate_db" in r.deploy_api()
    assert r.deploy_web().startswith("error:") and "wait for api" in r.deploy_web()
    assert r.smoke_test().startswith("error:")
    assert r.open_traffic().startswith("error:") and "ask web" in r.open_traffic()

    assert "snap-0412" in r.backup_db()
    assert r.migrate_db().startswith("migration 0042_add_currency applied")
    assert "already applied" in r.migrate_db()
    assert r.deploy_api() == "api 2.4.0 live on 3/3 pods (/v2/orders enabled)"
    assert "no errors" in r.read_logs()
    assert r.deploy_web().startswith("web 5.1.0 deployed")

    # the planted bug: EUR fails until ops flips the flag that only api's logs name
    assert r.smoke_test().startswith("FAIL 1/2")
    assert r.open_traffic().startswith("error:")
    logs = r.read_logs()
    assert "eur_pricing=off" in logs and "owned by ops" in logs
    assert r.set_flag("eur", True).startswith("error: unknown flag 'eur' (flags: eur_pricing)")
    assert r.set_flag("eur_pricing", True) == "flag eur_pricing is now on on 3/3 api pods"
    assert "no errors" in r.read_logs()
    assert r.smoke_test().startswith("PASS 2/2")

    assert r.open_traffic().startswith("traffic switched") and r.live


def test_release_demo_tool_runner(demo):
    r = demo.Release(delay=0)
    logged: list[str] = []
    ops = demo.tool_runner(r, "ops", logged.append)

    assert ops("deploy_api", "{}").startswith("error: deploy_api is not one of your tools (backup_db,")
    assert ops("set_flag", "{oops").startswith("error: arguments are not valid JSON")
    assert "now on" in ops("set_flag", '{"name": "eur_pricing", "on": "true"}') and r.flags["eur_pricing"]
    assert "now off" in ops("set_flag", '{"name": "eur_pricing", "on": false}') and not r.flags["eur_pricing"]
    assert "snap-0412" in ops("backup_db", None)
    assert logged[-1] == "[ops] <- backup done: snap-0412 (orders DB, 2.1 GB, 41 s)"

    for tools in demo.TOOLS.values():  # every tool is a strict function schema backed by a Release method
        for t in tools:
            fn = t["function"]
            assert t["type"] == "function" and fn["description"]
            assert fn["parameters"]["additionalProperties"] is False
            assert callable(getattr(r, fn["name"]))


def test_release_demo_console(demo):
    def call(who: str, tool: str, **args) -> str:
        return f"[{who}] -> {tool} " + json.dumps(args)

    lines = demo.console_lines
    assert lines(call("api", "chat_send", text="@web api 2.4.0 live"), "lead") == [
        "[api] -> chat: @web api 2.4.0 live"
    ]
    assert lines(call("api", "note", text="root cause: eur_pricing off"), "lead") == [
        "[api] -> note: root cause: eur_pricing off"
    ]
    assert lines(call("web", "note", text="PASS 2/2", id="n4"), "lead") == ["[web] -> note n4: PASS 2/2"]

    ask = lines(call("ops", "chat_send", text="@lead smoke 2/2 green, ready to switch traffic. Go?"), "lead")
    assert ask[1].startswith(">>> ops is talking to you, @lead.") and '"@ops go"' in ask[1]
    assert len(lines(call("web", "chat_send", text="@leader hi"), "lead")) == 1  # @leader is someone else
    assert lines("[ops] <- traffic switched: 100%", "lead")[-1].startswith(">>> checkout v2 is live")
    assert lines("[web] -> smoke_test {}", "lead") == ["[web] -> smoke_test {}"]


def test_release_demo_main_briefs_each_role(
    demo, make_fake, make_server, join, monkeypatch, tmp_path, capsys
):
    chat_url = make_server()
    join(chat_url, "earlier", "release")  # an earlier take left #release behind
    fake = make_fake([])  # every reply is a final message, so each agent stops after one LLM call
    monkeypatch.chdir(tmp_path)
    for key, value in {
        "LLM_API_KEY": "test-key-not-real",
        "LLM_MODEL": "test-model",
        "LLM_BASE_URL": fake.base_url,
        "CHAT_URL": chat_url,
    }.items():
        monkeypatch.setenv(key, value)

    code = bounded(
        lambda: demo.main(["--no-prompt", "--delay", "0", "--idle-timeout", "1", "--human", "maya"])
    )

    assert code == 0
    out = capsys.readouterr().out
    assert "join #release as maya" in out and "already exists" in out and "CHAT_OPERATOR_KEY" in out
    by_role = {}
    for req in fake.requests:
        messages = req["body"]["messages"]
        by_role[re.search(r'Call yourself "(\w+)"', messages[0]["content"]).group(1)] = req
    assert sorted(by_role) == ["api", "ops", "web"]
    for role, req in by_role.items():
        own = {t["function"]["name"] for t in demo.TOOLS[role]}
        assert tool_names(req) == own | CHAT_TOOLS | {"note"}  # its own tools only, plus the chat's
        task = req["body"]["messages"][1]["content"]
        assert task.startswith("Release night") and "#release" in task and "@maya" in task
        assert f"You are {role}:" in task and "note" in task


def test_release_demo_main_rejects_bad_setups(demo, monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LLM_API_KEY", "test-key-not-real")
    monkeypatch.setenv("LLM_MODEL", "test-model")
    monkeypatch.setenv("CHAT_URL", "http://127.0.0.1:9")  # nothing listens there

    assert demo.main(["--no-prompt"]) == 2
    assert "no crosstalk server at http://127.0.0.1:9" in capsys.readouterr().err
    for human in ("ops", "two words"):
        assert demo.main(["--no-prompt", "--human", human]) == 2
        assert "--human" in capsys.readouterr().err
