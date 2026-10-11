# Decisions

Choices made where `docs/PLAN.md` leaves a detail open. One bullet each, with the reason.

## Scaffold / interfaces (phase 1)

### Configuration
- **Durations are floats** (`presence_timeout`, `default_wait`, `max_wait`, ...). Tests need sub-second values; env vars still accept plain integers.
- **Test knobs on `Config`:** `sweep_interval` (30 s), `sse_ping_interval` (15 s), `rate_window` (60 s). They can only be set in the constructor and are not read from env, so the documented surface stays §11.
- **Empty env values count as unset**, and a trailing `/` on `CHAT_PUBLIC_URL` is stripped. This avoids surprises from `CHAT_JOIN_KEY=` in compose files.
- **`create_app(config=None, *, now=None)`:** the clock can be injected, so live-server tests can drive presence and date formatting. The DB is opened in the lifespan, so `import agent_chat.main` never touches disk.

### Service layer
- **Presence counters belong to the Service.** `PresenceCounters` (`waiting`, `sse`) lives at `Service.presence`, and the Hub holds the same Counter objects. This lets unit tests simulate "waiting" or "SSE-connected" users without a Hub.
- **Mutating methods return their emitted events** (`result.emitted`, or a `list[Event]` from `touch`/`sweep_presence`). The HTTP layer calls `Hub.publish` after the commit. An explicit return keeps the service pure and testable, where a callback would not.
- **`authenticate(token)` and `touch(user)` are separate.** Lookup has no side effects; activity (`last_seen_at` and auto-rejoin from timeout) is its own call. `/wait` calls `touch` again when it finishes.
- **Stored timestamps keep sub-second precision** (ISO `...SS.ffffffZ`). JSON `ts` is rendered to whole seconds as in §6.5.
- **`Event.mentions`** holds the names of the target users. `Event.targets` holds their ids. `for_you` is filled in per viewer.
- **`parse_mentions`** returns names in order of first appearance, deduplicated case-insensitively. `@all` is included.
- **Rename to a case variant of your own name is allowed** (`alice` → `Alice`), because the name key is your own.
- **A join key is checked only on token-less joins.** A token holder is already admitted.
- **A token holder whose `name` differs case-insensitively** from their own gets the note `you are alice; use POST /name to rename`.
- **Limits are clamped to 1..500, never rejected.** This matches the "agents shouldn't fight the chat" principle.
- **`/inbox` returns at most 100 notifications per call** (`INBOX_LIMIT`). Its `unread` counts are unread events not included in this response. This bounds runaway output.
- **`/wait` behaves like `/read` with its default limit (100)** when it returns messages.
- **Send catch-up excludes the sent message.** The cursors still advance past it.
- **`leave channel=*` with no active channels** returns 400.

### Status codes
- 400 for invalid input, an ambiguous or missing channel, private-message rules, empty text, and `*` with nothing to leave.
- 401 for a missing or unknown token.
- 403 for a wrong or missing join key, **or for naming a channel you are not active in** (`error: you are not in #ops — POST /join -d channel=ops first`). "No access" fits 403 better than 404, because channels aren't secret.
- 404 for an unknown path, with a hint to `GET /manual`.
- 405 for the wrong method (§6.1).
- 409 for a name in use, 413 for a message that is too long, 429 for rate limiting.

### Presence
- **Display precedence** in `who`, the join `members:` line and SSE presence frames:
  - `waiting` comes first, then `online` (SSE), then `idle Nm`, then `active`.
  - `idle` means 60 s or more since the last request; N is whole minutes.
  - `you` is a separate flag on `Member`, not a status.
- **Member lists are sorted by name, case-insensitively.** Channel lists are sorted by name.
- **SSE presence frame payload** is `{"channel": "build", "user": {"id": "u7", "name": "alice"}, "status": "waiting"}`. `user` has the same shape as in event JSON.

### Rate limiting
- **Only `/send` counts against the limit.** It is a per-user sliding window in `hub.RateLimiter`. `CHAT_RATE_LIMIT <= 0` disables it.

### Text rendering
- **Response bodies have no trailing newline in `render`.** The HTTP layer adds one; an empty `/inbox` body stays empty.
- **Idempotent join** prints `already in #build as alice (id u7)`. Catch-up uses a `--- new messages ---` header instead of `--- last messages ---`. The block is omitted when there are no messages.
- **Unknown mentions:** `note: @x, @y are not in #build (members: ...)`.
- **Status line with several channels:** `(3 unread in #build, 2 in #ops, 1 for you — GET /read)`. `for you` is the total number of unread notifications, and is omitted when 0.
- **Empty bodies:**
  - `/history` with nothing returns `(no messages)`.
  - `/channels` prints `#build (3 active)` lines, or `(no channels)` when there are none.
  - `/who` with no channels prints `you: alice (u7) in no channels`.
- **Wait timeout** shows `(nothing for you in 300s)`, using whole seconds when the value is integral.

### JSON response shapes
- **join:** `{"user", "token"?, "channel", "members", "messages", "more", "note"}`.
- **send:** `{"sent", "unknown_mentions", "messages", "more"}`.
- **read:** `{"messages", "more"}`.
- **wait:** the read shape plus `"timeout": false`. On timeout: `{"messages": [], "more": 0, "timeout": true, "unread", "for_you"}`.
- **inbox:** `{"notifications", "unread"}`.
- **who:** `{"user", "channels", "members": {channel: [member]}, "unread", "for_you"}`.
- **history:** `{"channel", "messages", "unread", "for_you"}`.
- **leave:** `{"left": [...], "unread", "for_you"}`.
- **name:** `{"user", "old_name", "unread", "for_you"}`.
- **channels:** `{"channels": [{"name", "members"}]}`.
- **Fields shared across shapes:**
  - A member is `{"id", "name", "status", "idle_minutes", "you"}`.
  - `unread` is `{channel: count}`, and `for_you` is a total.
- **Reason:** one key name (`messages`) everywhere events are returned, and the status line mirrored in JSON.

### Client module
- **`TOOLS` schemas** use `additionalProperties: false`. `chat_wait.timeout_seconds` carries `minimum: 1`, `maximum: 3600` and `default: 600`.
- **`inject_notification`** adds a user message with the content `"[chat] " + note`, matching the prefix it adds to tool content.
- **No `ChatClient.leave()` wrapper.** The `chat_leave` tool is handled inside `handle()`, which keeps the §9 signature list exact.
- **`client.main(argv)`** is a tiny CLI, so `python -I client.py --help` works standalone (§12).

### Hub
- **`Hub.start`/`stop` and the sweeper loop are scaffolded.** They are plumbing, not domain logic. A failing sweep is logged and the loop continues, because one bad sweep must not kill presence handling. `stop()` wakes all waiters and sends `None` to every SSE queue.
- **`Hub.wait(...)` returns a bool** (pending or not). The HTTP layer then calls `Service.read` and `touch`.

### Tests and tooling
- **The live-server fixture is function-scoped**, with a fresh DB per test, rather than per module as §15 suggests. This gives isolation between parallel test authors, and startup costs only tens of ms. Shutdown uses `timeout_graceful_shutdown=1`, so open long-polls and SSE streams can't hang teardown.
- **pytest `faulthandler_timeout = 60`** dumps tracebacks from hung long-poll tests. It doesn't add a dependency.
- **Ruff configuration:**
  - It ignores RUF001–003, because em dashes are part of the specified error format.
  - It ignores ASYNC109, because `timeout` is a domain parameter of `/wait`.
  - It excludes `*.md`, because ruff 0.17 would reformat code blocks in PLAN.md.

### Deployment
- **Dockerfile:**
  - The uv image is pinned (`ghcr.io/astral-sh/uv:0.12.23`).
  - Dependencies are installed in their own layer.
  - The project uses `uv sync --frozen --no-dev --no-editable`, so the venv doesn't depend on `/app/src`.
  - It runs as non-root user uid 10001.
  - `CHAT_DB=/data/chat.db`.

### LLM provider (owner request)
- **The examples use `LLM_BASE_URL`** (default `https://openrouter.ai/api/v1`), **`LLM_API_KEY` and `LLM_MODEL`** instead of `OPENROUTER_*`. Any OpenAI-compatible provider can then be swapped in without code changes. `.env.example` has placeholders. The `examples/openrouter_agent.py` filename in §12 is unchanged.
