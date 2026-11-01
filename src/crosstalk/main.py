"""FastAPI app: routes, param merging, auth, content negotiation, error mapping (PLAN.md §3, §6).

``create_app`` builds an app for a given Config; the DB is opened lazily in the lifespan, so importing
this module (which creates the module-level ``app`` from the environment) never touches the disk.

State available to handlers after startup: ``app.state.config``, ``app.state.conn``,
``app.state.service`` and ``app.state.hub``.

Every handler is ``async def`` so all DB access stays on the event-loop thread (§3 "DB access").

Request flow of an authenticated endpoint: ``authenticate`` → ``touch`` → publish the touch events →
the operation → publish ``result.emitted`` → render text or JSON. A ``ChatError`` anywhere becomes the
§6.1 error reply (``error: <message> — <hint>`` / ``{"error", "hint"}``) via an exception handler.
Tokens and message bodies are never logged.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import sqlite3
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response, StreamingResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import client, db, render
from .config import Config
from .hub import Hub, SSEItem
from .service import (
    HISTORY_LIMIT_DEFAULT,
    NOTE_ID_RE,
    READ_LIMIT_DEFAULT,
    ChatError,
    Event,
    NotesResult,
    Service,
    User,
    utcnow,
)

log = logging.getLogger(__name__)

STATIC = Path(__file__).parent / "static"
CLIENT_PY = Path(client.__file__)

REPLAY_PAGE = 500  # events per events_since query when an SSE client resumes

_TRUE = frozenset({"1", "true", "yes"})
_FALSE = frozenset({"0", "false", "no", ""})
_AUTH = '-H "Authorization: Bearer <token>"'

# One-line curl usage per endpoint, used as the hint of 405 replies (§6.1 "Methods").
_USAGE = {
    "/join": "curl -s {base}/join -d name=<name> -d channel=<channel>",
    "/send": "curl -s {base}/send " + _AUTH + " --data-binary @- <<'EOF' (message lines, then EOF)",
    "/leave": "curl -s -X POST {base}/leave " + _AUTH,
    "/name": "curl -s {base}/name " + _AUTH + " -d name=<new name>",
    "/read": "curl -s {base}/read " + _AUTH,
    "/wait": 'curl -s "{base}/wait?timeout=300" ' + _AUTH,
    "/inbox": "curl -s {base}/inbox " + _AUTH,
    "/who": "curl -s {base}/who " + _AUTH,
    "/history": 'curl -s "{base}/history?limit=50" ' + _AUTH,
    "/notes": "curl -s {base}/notes " + _AUTH + " --data-binary @- <<'EOF' (note lines, then EOF)",
    "/events": 'curl -sN "{base}/events?token=<token>"',
}


def wants_json(request: Request) -> bool:
    """JSON when ``?format=json`` or the ``Accept`` header contains ``application/json`` (§6.1)."""
    if request.query_params.get("format", "").lower() == "json":
        return True
    return "application/json" in request.headers.get("accept", "").lower()


def base_url(request: Request, config: Config) -> str:
    """``CHAT_PUBLIC_URL``, else the request's base URL, without a trailing slash (§8, §11)."""
    return config.public_url or str(request.base_url).rstrip("/")


def bearer_token(request: Request) -> str | None:
    """The token from ``Authorization: Bearer <t>`` (a bare ``Authorization: <t>`` is accepted too), else
    from ``?token=`` (§6.1 "Auth"). None when neither is present."""
    header = request.headers.get("authorization", "").strip()
    if header:
        scheme, _, value = header.partition(" ")
        if not value:
            return scheme  # a bare token without the scheme: be forgiving
        if scheme.lower() == "bearer" and value.strip():
            return value.strip()
    return request.query_params.get("token") or None


def read_file(path: Path) -> bytes:
    """A small packaged file (manual, UI, client source), read on every request so edits show up without a
    restart; a local read of a few KB is far cheaper than anything else a request does."""
    with open(path, "rb") as f:
        return f.read()


# --- parameters ------------------------------------------------------------------------------------


class Params:
    """Merged request parameters (§6.1): JSON body over form body over query string.

    ``raw`` is the body as received. For ``/send`` a form-labelled body without a ``text`` key is not a
    form at all (``curl --data-binary`` heredoc), so its "fields" are ignored and ``text()`` falls back
    to the raw body.
    """

    def __init__(self, query: dict[str, str], form: dict[str, str], body: dict[str, Any] | None, raw: bytes):
        self.query = query
        self.form = form
        self.body = body  # parsed JSON object, or None
        self.raw = raw

    def get(self, key: str) -> Any:
        if self.body is not None and self.body.get(key) is not None:
            return self.body[key]
        if key in self.form:
            return self.form[key]
        return self.query.get(key)

    def string(self, key: str) -> str | None:
        """A string parameter; missing, null or blank means None."""
        value = self.get(key)
        if value is None:
            return None
        value = str(value).lower() if isinstance(value, bool) else str(value)
        return value if value.strip() else None

    def flag(self, key: str) -> bool:
        value = self.get(key)
        if isinstance(value, bool):
            return value
        if value is None:
            return False
        text = str(value).strip().lower()
        if text in _TRUE:
            return True
        if text in _FALSE:
            return False
        raise ChatError(400, f'invalid {key} "{value}"', f"use {key}=1 or {key}=0")

    def integer(self, key: str, default: int) -> int:
        value = self.optional_integer(key)
        return default if value is None else value

    def optional_integer(self, key: str) -> int | None:
        value = self.get(key)
        if value is None or (isinstance(value, str) and not value.strip()):
            return None
        try:
            if isinstance(value, bool):
                raise ValueError
            return int(value)
        except (TypeError, ValueError, OverflowError):
            raise ChatError(400, f'invalid {key} "{value}"', "use a whole number") from None

    def number(self, key: str, default: float) -> float:
        value = self.get(key)
        if value is None or (isinstance(value, str) and not value.strip()):
            return default
        try:
            if isinstance(value, bool):
                raise ValueError
            number = float(value)
        except (TypeError, ValueError):
            number = math.nan
        if math.isnan(number):
            raise ChatError(400, f'invalid {key} "{value}"', "use a number of seconds")
        return number

    def text(self) -> str | None:
        """Message text for ``/send`` (§6.1, DECISIONS): JSON ``text`` → form ``text`` → query ``text``
        (only when the body is empty) → raw body with exactly one trailing line ending stripped."""
        if self.body is not None:
            value = self.body.get("text")
            if value is not None:
                return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
            return self.query.get("text")  # a JSON body without text: the query may still carry it
        if "text" in self.form:
            return self.form["text"]
        if not self.raw:
            return self.query.get("text")
        try:
            text = self.raw.decode("utf-8")
        except UnicodeDecodeError:
            raise ChatError(400, "message is not valid UTF-8", "send UTF-8 text") from None
        if text.endswith("\r\n"):
            return text[:-2]
        return text.removesuffix("\n")


async def read_body(request: Request, limit: int) -> bytes:
    """The request body, refusing (413) bodies over ``limit`` bytes without buffering all of them."""
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        raise ChatError(413, f"request body too large ({declared} bytes)", "post a file path instead")
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise ChatError(413, f"request body too large (over {limit} bytes)", "post a file path instead")
        chunks.append(chunk)
    return b"".join(chunks)


async def parse_params(request: Request, config: Config, *, raw_text: bool = False) -> Params:
    """Merge query string, form body and JSON body (§6.1). ``raw_text`` (``/send``): a form-labelled body
    without a ``text`` key is raw message text, not form fields."""
    query = dict(request.query_params)
    raw = await read_body(request, max(1 << 20, config.max_message * 8))
    form: dict[str, str] = {}
    body: dict[str, Any] | None = None
    ctype = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if raw and (ctype == "application/json" or ctype.endswith("+json")):
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = None
        if not isinstance(parsed, dict):
            raise ChatError(
                400, "invalid JSON body", 'send a JSON object such as {"key": "value"}, or use -d key=value'
            )
        body = parsed
    elif raw and ctype == "application/x-www-form-urlencoded":
        try:
            pairs = parse_qsl(raw.decode("utf-8"), keep_blank_values=True)
        except UnicodeDecodeError:
            pairs = []
        form = dict(pairs)
        if raw_text and "text" not in form:
            form = {}  # a curl --data-binary heredoc: the whole body is the message (§6.1 rule 3)
    elif raw and ctype.startswith("multipart/"):
        raise ChatError(400, "multipart bodies are not supported", "use -d key=value or --data-binary @-")
    return Params(query, form, body, raw)


# --- app -------------------------------------------------------------------------------------------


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
            try:
                await hub.stop()
            finally:
                conn.close()  # the last connection: SQLite checkpoints the WAL into the DB and deletes it

    app = FastAPI(title="crosstalk", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.config = config

    # --- helpers (closures over the app) -----------------------------------------------------------

    def service_of(request: Request) -> Service:
        return request.app.state.service

    def hub_of(request: Request) -> Hub:
        return request.app.state.hub

    def clock(request: Request) -> datetime:
        return service_of(request).now().astimezone(UTC)

    def error_response(request: Request, err: ChatError, headers: dict[str, str] | None = None) -> Response:
        if wants_json(request):
            return JSONResponse(render.error_json(err), status_code=err.status, headers=headers)
        return PlainTextResponse(render.error_text(err) + "\n", status_code=err.status, headers=headers)

    def reply(
        request: Request,
        text: Callable[[], str],
        data: Callable[[], dict[str, Any]],
        headers: dict[str, str] | None = None,
    ) -> Response:
        """Text by default (a trailing newline added to non-empty bodies), JSON on request (§6.1).
        JSON bodies also carry the rendered text under ``"text"`` so a client can ask for structured
        data and still show the agent exactly what the text format would have said."""
        if wants_json(request):
            return JSONResponse({**data(), "text": text()}, headers=headers)
        body = text()
        return PlainTextResponse(body + "\n" if body else "", headers=headers)

    async def authenticate(request: Request) -> User:
        """§6.1 "Auth" + "Activity": look the token up, record activity, publish any "is back" events."""
        service = service_of(request)
        user = service.authenticate(bearer_token(request))
        await hub_of(request).publish(service.touch(user))
        return user

    # --- error mapping -----------------------------------------------------------------------------

    @app.exception_handler(ChatError)
    async def chat_error(request: Request, exc: ChatError) -> Response:
        return error_response(request, exc)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException) -> Response:
        """Replace FastAPI's ``{"detail": ...}`` bodies with the §6.1 error format."""
        path = render.one_line(request.url.path)[:100]
        base = base_url(request, config)
        if exc.status_code == 404:
            err = ChatError(404, f"unknown path {path}", f"GET {base}/manual lists the endpoints")
        elif exc.status_code == 405:
            allowed = sorted(
                {
                    method
                    for route in app.routes
                    if getattr(route, "path", None) == request.url.path
                    for method in (getattr(route, "methods", None) or ())
                }
                - {"HEAD"}
            )
            right = " or ".join(allowed) or "another method"
            usage = _USAGE.get(request.url.path)
            hint = f"use {right} {path}" + (f", e.g. {usage.format(base=base)}" if usage else "")
            err = ChatError(405, f"{request.method} is not allowed on {path}", hint)
            return error_response(request, err, headers={"Allow": ", ".join(allowed)})
        else:
            err = ChatError(exc.status_code, str(exc.detail).lower(), None)
        return error_response(request, err)

    @app.exception_handler(Exception)
    async def internal_error(request: Request, exc: Exception) -> Response:
        """Unexpected failures still answer in the §6.1 format (Starlette re-raises, so the server logs
        the traceback; no request data is logged here)."""
        err = ChatError(500, "internal server error", "try again; if it keeps failing, tell the operator")
        return error_response(request, err)

    # --- public, no auth ---------------------------------------------------------------------------

    def manual_text(request: Request) -> str:
        template = read_file(STATIC / "manual.txt").decode("utf-8")
        return template.replace("{BASE}", base_url(request, config))

    def ui_html() -> HTMLResponse:
        return HTMLResponse(read_file(STATIC / "ui.html"))

    @app.get("/")
    async def root(request: Request) -> Response:
        """``Accept`` contains ``text/html`` → web UI, otherwise the manual text (§6.2)."""
        if "text/html" in request.headers.get("accept", "").lower():
            return ui_html()
        return PlainTextResponse(manual_text(request))

    @app.get("/manual")
    async def manual(request: Request) -> Response:
        """Agent manual (§8) from static/manual.txt with ``{BASE}`` = CHAT_PUBLIC_URL or request base URL."""
        return PlainTextResponse(manual_text(request))

    @app.get("/ui")
    async def ui(request: Request) -> Response:
        """Web UI HTML (§10)."""
        return ui_html()

    @app.get("/health")
    async def health(request: Request) -> Response:
        """Text ``ok``; JSON ``{"ok": true, "join_key_required": bool}`` (§6.2)."""
        if wants_json(request):
            return JSONResponse({"ok": True, "join_key_required": config.join_key_required})
        return PlainTextResponse("ok\n")

    @app.get("/channels")
    async def channels(request: Request) -> Response:
        """Channel list with active member counts (§6.2)."""
        infos = service_of(request).channels()
        return reply(request, lambda: render.channels_text(infos), lambda: render.channels_json(infos))

    @app.get("/tools.json")
    async def tools_json(request: Request) -> Response:
        """OpenAI-format tool schemas from ``crosstalk.client.TOOLS`` (§9.1)."""
        return JSONResponse(client.TOOLS)

    @app.get("/crosstalk_client.py")
    async def crosstalk_client_py(request: Request) -> Response:
        """Source of ``client.py`` as text/x-python, for ``curl -O`` (§9)."""
        return Response(read_file(CLIENT_PY), media_type="text/x-python; charset=utf-8")

    # --- authenticated (join: optional) ------------------------------------------------------------

    @app.post("/join")
    async def join(request: Request) -> Response:
        """Create a user / reclaim a name and join, or (with a token) join another channel (§6.3)."""
        service, hub = service_of(request), hub_of(request)
        user: User | None = None
        token = bearer_token(request)
        if token:
            try:
                user = service.authenticate(token)
            except ChatError:
                user = None  # DECISIONS: an unknown token on /join is ignored (token-less join)
            else:
                await hub.publish(service.touch(user))
        params = await parse_params(request, config)
        channel, name, key = params.string("channel"), params.string("name"), params.string("key")
        operator_key = params.string("operator_key")
        result = service.join(channel, name, user=user, key=key, operator_key=operator_key)
        await hub.publish(result.emitted)
        headers = {"X-Chat-Token": result.token} if result.token else None
        at = clock(request)
        return reply(request, lambda: render.join_text(result, at), lambda: render.join_json(result), headers)

    @app.post("/send")
    async def send(request: Request) -> Response:
        """Post a message; reply includes catch-up (§6.3). Text resolution per §6.1."""
        service, hub = service_of(request), hub_of(request)
        user = await authenticate(request)
        params = await parse_params(request, config, raw_text=True)
        text, channel, private = params.text(), params.string("channel"), params.flag("private")
        if not hub.rate.allow(user.id):
            raise ChatError(429, "slow down", f"max {config.rate_limit} messages/minute")
        try:
            result = service.send(user, text, channel, private)
        except ChatError:
            hub.rate.refund(user.id)  # only posted messages count against the limit
            raise
        await hub.publish(result.emitted)
        at = clock(request)
        return reply(request, lambda: render.send_text(result, at), lambda: render.send_json(result))

    @app.get("/read")
    async def read(request: Request) -> Response:
        """Unread messages; advances cursors (§6.3)."""
        service = service_of(request)
        user = await authenticate(request)
        params = await parse_params(request, config)
        result = service.read(user, params.string("channel"), params.integer("limit", READ_LIMIT_DEFAULT))
        at = clock(request)
        return reply(request, lambda: render.read_text(result, at), lambda: render.read_json(result))

    @app.get("/wait")
    async def wait(request: Request) -> Response:
        """Long-poll until something wakes it (§6.3, §4.6 "wake"), then behave like /read: a mention,
        private message or @all by default; any message with ``all``; others' join/leave/rename too with
        ``events``."""
        service, hub = service_of(request), hub_of(request)
        user = await authenticate(request)
        params = await parse_params(request, config)
        channel, all_, events_ = params.string("channel"), params.flag("all"), params.flag("events")
        timeout = min(max(params.number("timeout", config.default_wait), 0.0), config.max_wait)

        service.authenticate(bearer_token(request))  # kicked while the params were read (§4.11): 401
        if not service.pending(user, channel, all_, events_):
            stop = asyncio.Event()
            watcher = asyncio.create_task(watch_disconnect(request, stop, hub))
            try:
                woke = await hub.wait(
                    user, channel=channel, all=all_, events=events_, timeout=timeout, stop=stop
                )
            finally:
                watcher.cancel()
            # hub.wait has just dropped the "waiting" counter; touch before anything can await, so the
            # sweeper never sees this user as neither waiting nor recently active.
            if stop.is_set():
                service.authenticate(bearer_token(request))  # kicked (§4.11): the token is gone, so 401
                return Response(status_code=499)  # the client is gone: read nothing, register nothing
            touched = service.touch(user)
            await hub.publish(touched)
            if await request.is_disconnected():
                return Response(status_code=499)
            if hub.closing and not woke:
                raise ChatError(503, "server is shutting down", "call /wait again in a few seconds")
            if not woke:
                counts = service.unread_counts(user)
                return reply(
                    request,
                    lambda: render.wait_timeout_text(timeout, counts),
                    lambda: render.wait_timeout_json(counts),
                    {"X-Chat-Timeout": "1"},
                )
        result = service.read(user, channel)
        at = clock(request)
        return reply(
            request,
            lambda: render.read_text(result, at),
            lambda: {**render.read_json(result), "timeout": False},
        )

    @app.get("/inbox")
    async def inbox(request: Request) -> Response:
        """New notifications only, non-blocking (§6.3)."""
        service = service_of(request)
        user = await authenticate(request)
        params = await parse_params(request, config)
        result = service.inbox(user, params.string("channel"))
        at = clock(request)
        return reply(request, lambda: render.inbox_text(result, at), lambda: render.inbox_json(result))

    @app.get("/who")
    async def who(request: Request) -> Response:
        """Who you are, your channels, members with presence (§6.3)."""
        service = service_of(request)
        user = await authenticate(request)
        params = await parse_params(request, config)
        result = service.who(user, params.string("channel"))
        counts = service.unread_counts(user)
        return reply(
            request, lambda: render.who_text(result, counts), lambda: render.who_json(result, counts)
        )

    @app.get("/history")
    async def history(request: Request) -> Response:
        """Older messages; doesn't move cursors (§6.3)."""
        service = service_of(request)
        user = await authenticate(request)
        params = await parse_params(request, config)
        result = service.history(
            user,
            params.string("channel"),
            before=params.optional_integer("before"),
            limit=params.integer("limit", HISTORY_LIMIT_DEFAULT),
        )
        counts = service.unread_counts(user)
        at = clock(request)
        return reply(
            request,
            lambda: render.history_text(result, at, counts),
            lambda: render.history_json(result, counts),
        )

    @app.post("/leave")
    async def leave(request: Request) -> Response:
        """Leave one channel, or all with ``channel=*`` (§6.3)."""
        service, hub = service_of(request), hub_of(request)
        user = await authenticate(request)
        params = await parse_params(request, config)
        result = service.leave(user, params.string("channel"))
        await hub.publish(result.emitted)
        counts = service.unread_counts(user)
        return reply(
            request, lambda: render.leave_text(result, counts), lambda: render.leave_json(result, counts)
        )

    @app.post("/name")
    async def name(request: Request) -> Response:
        """Rename yourself (§6.3)."""
        service, hub = service_of(request), hub_of(request)
        user = await authenticate(request)
        params = await parse_params(request, config)
        result = service.rename(user, params.string("name"))
        await hub.publish(result.emitted)
        counts = service.unread_counts(user)
        return reply(
            request, lambda: render.rename_text(result, counts), lambda: render.rename_json(result, counts)
        )

    @app.get("/notes")
    async def notes(request: Request) -> Response:
        """Your notes; operators: anyone's with ``user=``, or every user's with ``user=*`` (§6.3)."""
        service = service_of(request)
        user = await authenticate(request)
        params = await parse_params(request, config)
        of = params.string("user")
        if of is not None and of.strip() == "*":
            results = service.all_notes(user)
            return reply(
                request,
                lambda: render.all_notes_text(results, user.id),
                lambda: render.all_notes_json(results, config.notes_max),
            )
        result = service.notes(user, of)
        return reply(request, lambda: render.notes_text(result, user.id), lambda: render.notes_json(result))

    @app.post("/notes")
    async def change_note(request: Request) -> Response:
        """Add, replace or delete one of your notes; operators: replace or delete anyone's with ``user=``.
        The reply lists them all (§6.3). Text as for /send."""
        service, hub = service_of(request), hub_of(request)
        user = await authenticate(request)
        params = await parse_params(request, config, raw_text=True)
        text, note_id, of = params.text(), params.string("id"), params.string("user")
        if note_id is None and text is not None and (bare := _bare_id_form(request, params.raw)):
            # ``curl -d id=n3``: a delete, not a note reading "id=n3" (DECISIONS)
            note_id, of, text = bare[0], bare[1] or of, None
        result = service.change_note(user, text, note_id, of)
        hub.publish_notes(result)
        return reply(
            request, lambda: render.notes_change_text(result, user.id), lambda: render.notes_json(result)
        )

    @app.post("/kick")
    async def kick(request: Request) -> Response:
        """Operators: time a stale user out now so they can rejoin (§4.11). Not in the manual."""
        service, hub = service_of(request), hub_of(request)
        user = await authenticate(request)
        params = await parse_params(request, config)
        result = service.kick(user, params.string("user"))
        await hub.publish(result.emitted)
        await hub.kick(result.user.id)
        return reply(request, lambda: render.kick_text(result), lambda: render.kick_json(result))

    @app.get("/events")
    async def events(request: Request) -> Response:
        """SSE stream for the web UI; auth via ``?token=`` (§6.3)."""
        service, hub = service_of(request), hub_of(request)
        user = await authenticate(request)
        params = await parse_params(request, config)
        since = params.optional_integer("since")
        last_id = request.headers.get("last-event-id", "").strip()
        if last_id.isdigit():
            since = int(last_id)  # EventSource reconnects send this; it wins over the URL's ?since=
        return StreamingResponse(
            sse_stream(request, service, hub, user, since),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    async def sse_stream(
        request: Request, service: Service, hub: Hub, user: User, since: int | None
    ) -> AsyncIterator[str]:
        """Subscribe first, then replay ``events_since`` (resume), then stream live items; events already
        sent by the replay are skipped by seq. Ends on disconnect (Starlette cancels the generator) or
        on shutdown (``None`` on the queue)."""
        queue = hub.subscribe(user)
        last_seq = 0  # highest seq replayed; live duplicates of replayed events are dropped
        try:
            if not signed_in(service, request):
                return  # kicked between auth and subscribing (§4.11): Hub.kick couldn't close this one
            if since is not None:
                cursor = since
                while page := service.events_since(user, cursor, limit=REPLAY_PAGE):
                    for event in page:
                        yield render.sse_event_frame(event)
                    cursor = last_seq = page[-1].seq
                    if len(page) < REPLAY_PAGE:
                        break
            while True:
                try:
                    item: SSEItem = await asyncio.wait_for(queue.get(), config.sse_ping_interval)
                except TimeoutError:
                    if await request.is_disconnected():
                        return
                    yield render.SSE_PING
                    continue
                if item is None:
                    return
                if isinstance(item, Event):
                    viewed = service.view(item, user.id)
                    if viewed is None or viewed.seq <= last_seq:
                        continue  # not visible to this user, or already sent by the replay
                    yield render.sse_event_frame(viewed)
                elif isinstance(item, NotesResult):
                    yield render.sse_notes_frame(item)
                else:
                    yield render.sse_presence_frame(item)
        finally:
            # Like the end of a /wait, the end of a stream counts as activity (§4.1), so a reconnecting
            # browser isn't timed out in the gap. Touch before unsubscribing: no sweep in between.
            # A kicked user's stream ends without activity, or the touch would bring them back (§4.11).
            touched: list[Event] = []
            with suppress(ChatError, sqlite3.Error):  # e.g. the DB already closed at shutdown
                if signed_in(service, request):
                    touched = service.touch(user)
            hub.unsubscribe(user, queue)
            with suppress(Exception):
                await hub.publish(touched)

    return app


def _bare_id_form(request: Request, raw: bytes) -> tuple[str, str | None] | None:
    """``(id, user)`` of a form-labelled body that is exactly ``id=<note id>``, with or without ``user=``
    (``curl -d id=n3``), else None. /notes reads bodies as raw text like /send, so without this check it
    would be saved as a note reading "id=n3"."""
    ctype = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if ctype != "application/x-www-form-urlencoded":
        return None
    try:
        pairs = parse_qsl(raw.decode("utf-8"), keep_blank_values=True)
    except UnicodeDecodeError:
        return None
    fields = dict(pairs)
    if len(fields) != len(pairs) or "id" not in fields or not fields.keys() <= {"id", "user"}:
        return None
    return (fields["id"], fields.get("user")) if NOTE_ID_RE.fullmatch(fields["id"].strip()) else None


def signed_in(service: Service, request: Request) -> bool:
    """Does the request's token still work? A kick (§4.11) revokes it under an open /wait or stream."""
    try:
        service.authenticate(bearer_token(request))
    except ChatError:
        return False
    return True


async def watch_disconnect(request: Request, stop: asyncio.Event, hub: Hub) -> None:
    """Wait for ``http.disconnect`` on a long-poll, then flag ``stop`` and wake the waiters (§6.3 /wait
    step 4: an abandoned wait must not read, and its ``waiting`` presence must clear at once)."""
    try:
        while True:
            message = await request.receive()
            if message["type"] == "http.disconnect":
                break
    except Exception:  # the request is over one way or another; nothing to report
        return
    stop.set()
    await hub.notify()


app = create_app()
