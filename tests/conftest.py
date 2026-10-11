"""Shared fixtures (PLAN.md §15). Do not edit from individual test modules; add local fixtures instead.

Unit tests (service layer):
    make_config(**overrides) -> Config      Config with a fresh temp DB path (+ any field overrides)
    cfg                                     make_config() with defaults
    clock                                   FakeClock: clock() -> aware UTC datetime;
                                            clock.advance(seconds); clock.set(dt)
    make_service(**overrides) -> Service    Service on a fresh temp DB, using `clock`; overrides go to Config
    service                                 make_service() with defaults
        presence inputs: service.presence.waiting[uid] += 1 / service.presence.sse[uid] += 1

HTTP / long-poll / SSE tests (real uvicorn server in a background thread, fresh temp DB each):
    make_server(now=None, **overrides) -> base_url   e.g. make_server(join_key="k", presence_timeout=1,
                                                     sweep_interval=0.1); `now` injects a clock (e.g. `clock`)
    server                                  make_server() with defaults -> "http://127.0.0.1:<port>"
    join(base_url, name, channel, **extra) -> dict   POST /join?format=json, asserts 200, returns JSON
                                                     (extra: key=..., token=... to join with a token)
    auth(token) -> dict                     {"Authorization": "Bearer <token>"}
"""

from __future__ import annotations

import itertools
import socket
import threading
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import uvicorn

from agent_chat import db
from agent_chat.config import Config
from agent_chat.main import create_app
from agent_chat.service import Service

START = datetime(2026, 10, 11, 14, 0, 0, tzinfo=UTC)


class FakeClock:
    """Controllable clock returning timezone-aware UTC datetimes. Thread-safe enough for tests."""

    def __init__(self, start: datetime = START) -> None:
        self.t = start

    def __call__(self) -> datetime:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += timedelta(seconds=seconds)

    def set(self, t: datetime) -> None:
        self.t = t


# --- config / service ------------------------------------------------------------------------------


@pytest.fixture
def make_config(tmp_path) -> Callable[..., Config]:
    counter = itertools.count()

    def make(**overrides) -> Config:
        overrides.setdefault("db_path", str(tmp_path / f"chat-{next(counter)}.db"))
        return Config(**overrides)

    return make


@pytest.fixture
def cfg(make_config) -> Config:
    return make_config()


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def make_service(make_config, clock) -> Iterator[Callable[..., Service]]:
    conns = []

    def make(**overrides) -> Service:
        config = make_config(**overrides)
        conn = db.connect(config.db_path)
        db.init_schema(conn)
        conns.append(conn)
        return Service(conn, config, now=clock)

    yield make
    for conn in conns:
        conn.close()


@pytest.fixture
def service(make_service) -> Service:
    return make_service()


# --- live server -----------------------------------------------------------------------------------


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _LiveServer:
    def __init__(self, config: Config, now: Callable[[], datetime] | None) -> None:
        self.port = _free_port()
        self.base_url = f"http://127.0.0.1:{self.port}"
        app = create_app(config, now=now)
        self.server = uvicorn.Server(
            uvicorn.Config(
                app,
                host="127.0.0.1",
                port=self.port,
                log_level="warning",
                access_log=False,
                lifespan="on",
                timeout_graceful_shutdown=1,  # don't hang teardown on open long-polls / SSE streams
            )
        )
        self.thread = threading.Thread(target=self.server.run, name=f"uvicorn-{self.port}", daemon=True)

    def start(self, timeout: float = 10.0) -> None:
        self.thread.start()
        deadline = time.monotonic() + timeout
        while not self.server.started:
            if not self.thread.is_alive():
                raise RuntimeError("live server failed to start (see captured log)")
            if time.monotonic() > deadline:
                raise RuntimeError("live server did not start in time")
            time.sleep(0.01)
        with socket.create_connection(("127.0.0.1", self.port), timeout=timeout):
            pass

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=5)
        if self.thread.is_alive():
            self.server.force_exit = True
            self.thread.join(timeout=5)


@pytest.fixture
def make_server(make_config) -> Iterator[Callable[..., str]]:
    servers: list[_LiveServer] = []

    def make(now: Callable[[], datetime] | None = None, **overrides) -> str:
        srv = _LiveServer(make_config(**overrides), now)
        servers.append(srv)
        srv.start()
        return srv.base_url

    yield make
    for srv in servers:
        srv.stop()


@pytest.fixture
def server(make_server) -> str:
    return make_server()


# --- HTTP helpers ----------------------------------------------------------------------------------


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _join(base_url: str, name: str | None, channel: str, *, token: str | None = None, **extra) -> dict:
    data = {"channel": channel, **extra}
    if name is not None:
        data["name"] = name
    headers = _auth(token) if token else {}
    r = httpx.post(f"{base_url}/join", params={"format": "json"}, data=data, headers=headers)
    assert r.status_code == 200, f"join failed: {r.status_code} {r.text}"
    return r.json()


@pytest.fixture
def join() -> Callable[..., dict]:
    return _join


@pytest.fixture
def auth() -> Callable[[str], dict[str, str]]:
    return _auth
