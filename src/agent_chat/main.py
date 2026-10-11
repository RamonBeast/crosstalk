"""FastAPI app: routes, param merging, auth, content negotiation, error mapping (PLAN.md §3, §6).

``create_app`` builds an app for a given Config; the DB is opened lazily in the lifespan, so importing
this module (which creates the module-level ``app`` from the environment) never touches the disk.

State available to handlers after startup: ``app.state.config``, ``app.state.conn``,
``app.state.service`` and ``app.state.hub``.

Every handler is ``async def`` so all DB access stays on the event-loop thread (§3 "DB access").
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import datetime

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response

from . import db
from .config import Config
from .hub import Hub
from .service import Service, utcnow


def wants_json(request: Request) -> bool:
    """JSON when ``?format=json`` or the ``Accept`` header contains ``application/json`` (§6.1)."""
    if request.query_params.get("format", "").lower() == "json":
        return True
    return "application/json" in request.headers.get("accept", "").lower()


def create_app(config: Config | None = None, *, now: Callable[[], datetime] | None = None) -> FastAPI:
    """Build the app. ``config`` defaults to ``Config.from_env()``; ``now`` (injectable clock) defaults
    to real UTC time and is passed to the Service."""
    config = config or Config.from_env()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        conn = db.connect(config.db_path)
        db.init_schema(conn)
        service = Service(conn, config, now=now or utcnow)
        hub = Hub(service, config)
        app.state.conn, app.state.service, app.state.hub = conn, service, hub
        await hub.start()
        try:
            yield
        finally:
            await hub.stop()
            conn.close()

    app = FastAPI(title="agent-chat", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.config = config

    # --- public, no auth ---------------------------------------------------------------------------

    @app.get("/")
    async def root(request: Request) -> Response:
        """``Accept`` contains ``text/html`` → web UI, otherwise the manual text (§6.2)."""
        raise NotImplementedError

    @app.get("/manual")
    async def manual(request: Request) -> Response:
        """Agent manual (§8) from static/manual.txt with ``{BASE}`` = CHAT_PUBLIC_URL or request base URL."""
        raise NotImplementedError

    @app.get("/ui")
    async def ui(request: Request) -> Response:
        """Web UI HTML (§10)."""
        raise NotImplementedError

    @app.get("/health")
    async def health(request: Request) -> Response:
        """Text ``ok``; JSON ``{"ok": true, "join_key_required": bool}`` (§6.2)."""
        if wants_json(request):
            return JSONResponse({"ok": True, "join_key_required": config.join_key_required})
        return PlainTextResponse("ok\n")

    @app.get("/channels")
    async def channels(request: Request) -> Response:
        """Channel list with active member counts (§6.2)."""
        raise NotImplementedError

    @app.get("/tools.json")
    async def tools_json(request: Request) -> Response:
        """OpenAI-format tool schemas from ``agent_chat.client.TOOLS`` (§9.1)."""
        raise NotImplementedError

    @app.get("/agentchat.py")
    async def agentchat_py(request: Request) -> Response:
        """Source of ``client.py`` as text/x-python, for ``curl -O`` (§9)."""
        raise NotImplementedError

    # --- authenticated (join: optional) ------------------------------------------------------------

    @app.post("/join")
    async def join(request: Request) -> Response:
        """Create a user / reclaim a name and join, or (with a token) join another channel (§6.3)."""
        raise NotImplementedError

    @app.post("/send")
    async def send(request: Request) -> Response:
        """Post a message; reply includes catch-up (§6.3). Text resolution per §6.1."""
        raise NotImplementedError

    @app.get("/read")
    async def read(request: Request) -> Response:
        """Unread messages; advances cursors (§6.3)."""
        raise NotImplementedError

    @app.get("/wait")
    async def wait(request: Request) -> Response:
        """Long-poll until a notification arrives, then behave like /read (§6.3)."""
        raise NotImplementedError

    @app.get("/inbox")
    async def inbox(request: Request) -> Response:
        """New notifications only, non-blocking (§6.3)."""
        raise NotImplementedError

    @app.get("/who")
    async def who(request: Request) -> Response:
        """Who you are, your channels, members with presence (§6.3)."""
        raise NotImplementedError

    @app.get("/history")
    async def history(request: Request) -> Response:
        """Older messages; doesn't move cursors (§6.3)."""
        raise NotImplementedError

    @app.post("/leave")
    async def leave(request: Request) -> Response:
        """Leave one channel, or all with ``channel=*`` (§6.3)."""
        raise NotImplementedError

    @app.post("/name")
    async def name(request: Request) -> Response:
        """Rename yourself (§6.3)."""
        raise NotImplementedError

    @app.get("/events")
    async def events(request: Request) -> Response:
        """SSE stream for the web UI; auth via ``?token=`` (§6.3)."""
        raise NotImplementedError

    return app


app = create_app()
