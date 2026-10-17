# Decisions

Choices made where `docs/PLAN.md` leaves a detail open. One bullet each, with the reason.

## Scaffold / interfaces (phase 1)

### Configuration
- **Durations are floats** (`presence_timeout`, `default_wait`, `max_wait`, ...). Tests need sub-second values; env vars still accept plain integers.
- **Test knobs on `Config`:** `sweep_interval` (30 s), `sse_ping_interval` (15 s), `rate_window` (60 s), `sse_queue_max` (1000). They can only be set in the constructor and are not read from env, so the documented surface stays §11.
- **Empty env values count as unset**, and a trailing `/` on `CHAT_PUBLIC_URL` is stripped. This avoids surprises from `CHAT_JOIN_KEY=` in compose files.
- **`create_app(config=None, *, now=None)`:** the clock can be injected, so live-server tests can drive presence and date formatting. The DB is opened in the lifespan, so `import crosstalk.main` never touches disk.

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
- **Send catch-up excludes the sent message** (own events are never unread). It behaves exactly like `read` with limit `catchup_limit`: cursors advance to the last returned event, so truncated catch-up never skips unread events.
- **Join history excludes the caller's own new `join` event.** Seeing `* alice joined` in your own join reply is noise.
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
- **The examples use `LLM_BASE_URL`** (default `https://openrouter.ai/api/v1`), **`LLM_API_KEY` and `LLM_MODEL`** instead of `OPENROUTER_*`. Any OpenAI-compatible provider can then be swapped in without code changes. `.env.example` has placeholders. The reference harness is named provider-neutrally, `examples/agent_harness.py` (§9.2/§12 updated in phase 8).

## Reviewer decisions (test-writing phase)

Resolved while reviewing the test suites; these are binding for the implementation.

### HTTP
- **`X-Chat-Token` header:** `POST /join` responses that issue a token (new user or name reclaim) carry `X-Chat-Token: <token>` in text and JSON mode; joins that issue no token don't. Lets the Python client capture the token from a text reply.
- **`X-Chat-Timeout: 1` header:** `GET /wait` responses that end in a timeout carry it (text and JSON); responses with messages don't. The client uses it to keep looping in chunks.
- **`/join` with an unknown token is forgiving:** the bad token is ignored and the request is handled as a token-less join (name required, join key checked if configured). A restarted agent with a stale token just re-joins.
- **`/send` text resolution:** JSON `text` → form `text` → query `text` (only when the body is empty) → raw body. A raw body has exactly one trailing line ending (`\n` or `\r\n`) stripped, nothing else.
- **Error texts:** name in use → message `name "alice" is in use` (requested name as written), hint `pick another, e.g. "alice-2"`. Private without a valid mention → message `private messages need at least one @name of a channel member`, no hint (JSON `"hint": null`).
- **`/wait` and disconnects:** the server must notice a client that disconnected mid-wait (e.g. poll `request.is_disconnected()` while waiting, and check again after waking). An abandoned wait must not read (no cursor advance, so the mention isn't swallowed) and its `waiting` presence must clear within ~1–2 s.
- **Status line is global:** it covers all of the user's channels even when the request was filtered with `channel=` (e.g. `/wait?channel=build` timeout).

### Semantics
- **Unread counts include others' system events** (join/leave/rename) everywhere: status line, `unread`, `for_you`.
- **`/inbox` `unread`** (and its `(+N more unread in #x)` footer) counts unread visible events (after `read_seq`, not own) that are not included in this response — including notifications delivered by an earlier `/inbox` but not yet read, and notifications beyond `INBOX_LIMIT`.
- **Notifications returned by `/inbox` have `for_you: true`.**
- **Send catch-up covers all of the sender's active channels**, like `/read` without `channel`.
- **New users' `last_seen_at` is their creation time.**
- **Token-less join (incl. reclaim) into a membership in `timeout` state** behaves like a rejoin after an explicit leave: cursors reset, history shown, plain `join` event (no `back`). A token holder never hits this case because `touch` reactivates the membership first (then the join is idempotent).
- **Mentions resolve at send time** against active members only; a timed-out user is not retroactively notified when they come back.

### Client module
- **Empty arguments:** tool `arguments` that are `""`, whitespace-only or `None` mean `{}` (several OpenAI-compatible providers send `""` for argument-less calls). Malformed JSON and non-object JSON are errors.
- **Credentials never reach the model:** the client reads the token from `X-Chat-Token` and removes the `token:` line from model-facing text.
- **`token_file`** holds the bare token (plus optional trailing newline).

## Implementation (client)

- **`join` uses text mode, not JSON:** the token comes from the `X-Chat-Token` header (reviewer decision), so the reply is the server's own text. Only the `token:` line is stripped, and only from join replies, so other users' messages are never altered.
- **Wrappers return `error: ...` text instead of raising.** `join/send/read/who` and `handle` share one path (HTTP error body passed through as is; a non-`error:` body such as a proxy page becomes `error: chat server answered HTTP <code> (<snippet>)`; unreachable server becomes `error: cannot reach the chat server at <url> (<reason>) — ...`).
- **"Not joined" is decided client-side** (no token yet): `error: not joined yet — call chat_join ...`, with no network call. A token-less join without `name` also fails client-side, naming `name`.
- **`/send` request shape:** `text` in a JSON body, `channel` and `private=1` in the query string, so booleans never depend on JSON-bool parsing.
- **`/wait` timeouts are sent as whole seconds** (`max(1, int(min(poll_chunk, remaining)))`), so the server needs no float parsing. A chunk is not started when under 0.25 s remain, so the total overshoots by less than a second. Socket timeout is chunk + 15 s; all other calls use 30 s.
- **`wait()` retry policy:** network errors and 5xx pause 1 s and retry until the deadline; 4xx (e.g. unknown token) ends the wait at once with None, since retrying cannot help. A reply with neither messages nor `X-Chat-Timeout` that returns instantly is paced (0.2 s) so the loop never spins. `wait()` with no token returns None immediately.
- **`chat_wait` tool on timeout** returns the server's last timeout line with its seconds rewritten to the requested total (`(nothing for you in 600s)` rather than the last chunk's length), including the server's status line. If the last attempt failed, the `error: ...` text is returned instead. Non-numeric `timeout_seconds` is an error; out-of-range values are clamped to 1..3600.
- **Argument leniency:** unknown extra keys are ignored; `channel`/`name` of `""` count as absent; `private` accepts true/"true"/"1"/"yes"; a missing or empty required string (`channel` for join, `text` for send) is `error: <tool> needs the argument '<key>' ...`.
- **`token_file`** is read at construction (explicit `token` wins), written with mode 0600 on newly issued tokens, and parent dirs are created. Write failures are ignored (in-memory token still works).
- **Proxies are bypassed for loopback hosts** (`localhost`, `127.0.0.1`, `::1`), so env or system proxy settings cannot break local use. Other hosts use urllib defaults.
- **`inject_notification`:** a `None` tool content is treated as empty text.
- **CLI (`main`)** has subcommands `join/send/read/who/leave/wait/tools`, options `--url` (`CHAT_URL`), `--token-file` (`CHAT_TOKEN_FILE`, default `./.crosstalk-token`), `--key` (`CHAT_JOIN_KEY`). It returns 1 when the output starts with `error:`; `--help` returns 0.

## Implementation (service layer)

### Storage
- **`db.Row` row factory:** a tuple subclass that also supports `row["column"]` and `keys()`. The tests compare rows to tuples and also index them by column name; `sqlite3.Row` can't do both.
- **`db.format_ts` / `db.parse_ts`:** stored timestamps are fixed-width `YYYY-MM-DDTHH:MM:SS.ffffffZ`. That lets the sweeper compare `last_seen_at <= cutoff` as strings in SQL.
- **One transaction per mutating call** (`with self.conn`), and all validation runs before the first write. A rejected call leaves no rows behind.
- **Unread queries use `memberships CROSS JOIN events`.** This pins memberships as the outer loop, so each channel is an `events_channel_seq` range scan over events after the cursor. `read`, `pending`, `inbox` and `unread_counts` never scan older history.

### Cursors
- **When nothing is left unread, `read`, catch-up and `inbox` move their cursor to the current head**, not just to the last returned event. Users can't see the difference: every event in between is own or invisible. Later scans then skip a sender's own backlog. A truncated batch still stops at the last returned event, so nothing is skipped.
- **Rejoin cursors** are set to the channel's max seq, read before the new `join` event is inserted.

### Join
- **Check order for a token-less join:** join key, then channel, then name, then name in use. Checking the key first means a caller who hasn't been admitted learns nothing else.
- **Idempotent-join catch-up covers all of the caller's active channels**, like send catch-up. It uses the same `read` logic, with limit `catchup_limit`.
- **A reclaim keeps the stored display name** (reclaiming `alice` as `ALICE` stays `alice`), so a name never changes without a `rename` event. A reclaim also sets `last_seen_at = now`, otherwise the next sweep would time out the reclaimed user straight away.
- **A reclaimed user's other `timeout` memberships stay `timeout`.** They come back, with `is back`, on the next authenticated request (`touch`), as for any timed-out user.
- **The name-in-use hint** truncates the name to 22 characters before adding `-2`, so the suggestion is always a valid name.

### Send / mentions
- **Mentioning yourself makes you a target.** It counts as the valid mention a private message needs, but it is never a notification, because it is your own event.
- **`@here`, `@everyone` and other reserved words are unknown mentions** (listed in the `note:` line). Only `@all` is special.
- **`Event.mentions` order:** target names in order of first appearance as `@name` in the text. Targets renamed since go last, alphabetically.

### Other operations
- **`rename` to your exact current name is a no-op**: no events, no change.
- **`inbox.unread` covers the same channels as the request.** With `channel=`, only that channel is counted.
- **`pending`, `read` and `inbox` with a named channel the user is not active in** raise 403, like the other endpoints.
- **`events_since` clamps `limit` to 1..500**, keeping the oldest events, so a client can page on from the last `id`.
- **`presence_of`** returns one entry per active channel, sorted by channel, and `[]` for an unknown user id.

### Error texts chosen (400 unless noted)
- **Names and channels:**
  - `name required` — `add name=<name>`
  - `invalid name "x"` — `use 1-24 letters, digits, - or _, starting with a letter or digit`
  - `name "all" is reserved` — `pick another name`
  - `channel required` — `add channel=<name>`
  - `invalid channel "x"` — `use 1-32 lowercase letters, digits, - or _, starting with a letter or digit`
- **Messages:**
  - `empty message` — `send some text`
  - `private messages can't use @all` — `address people with @name instead`
- **Channel defaulting:**
  - `you are not in any channel` — `POST /join -d channel=<name> first`. For `leave` the hint is `nothing to leave`.
  - Ambiguous `leave`: `you are in #a, #b` — `add channel=<name>, or channel=* to leave all`.

## Implementation (HTTP layer)

### Parameters and bodies
- **Precedence is JSON body > form body > query string** for every parameter. A JSON `null` or a blank string counts as absent, so `channel=` means "default channel".
- **The body kind comes from `Content-Type` only.**
  - `application/json` (or `+json`) must be a JSON object, else 400 `invalid JSON body`.
  - Form-urlencoded bodies are parsed with `parse_qsl`.
  - `multipart/*` gets 400 (no python-multipart dependency).
  - Anything else is raw.
  - There is no JSON sniffing, so a message that happens to look like JSON is posted as typed.
- **`/send`, raw text:** a form-labelled body without a `text` key is raw text, and its pseudo-fields are ignored entirely. A heredoc line such as `channel=ops is down` therefore never turns into a `channel` parameter.
- **`/send`, JSON text:** a JSON body without `text` falls back to the query `text`. A non-string JSON `text` is posted JSON-encoded.
- **`/send`, encoding:** a raw body must be UTF-8, else 400 `message is not valid UTF-8`.
- **Body cap:** a request body over `max(1 MiB, 8 × CHAT_MAX_MESSAGE)` bytes gets 413 `request body too large`. This is checked before the service's character limit, so huge bodies are never buffered.
- **Invalid parameter values are 400 with a fix.**
  - Booleans: `invalid private "maybe"` — `use private=1 or private=0`. JSON `true`/`false` are accepted.
  - Integers: `use a whole number`.
  - `/wait` `timeout` is a float, clamped to `[0, CHAT_MAX_WAIT]`, and the timeout line shows the clamped value.
- **Auth:** the header wins over `?token=`. A bare `Authorization: <token>` without the `Bearer` scheme is accepted.

### Endpoints
- **`/join` with a valid token** touches the user (and publishes any `is back` events) before joining.
- **Rate limit:**
  - It is checked after auth and parameter parsing, just before `service.send`.
  - If the service then rejects the message (empty, too long, private rules), the hit is refunded (`RateLimiter.refund`), so only posted messages count.
  - The 429 text says "messages/minute" even when the `rate_window` test knob is changed.
- **`/wait` disconnects, detection:** a watcher task awaits `request.receive()` until `http.disconnect`. It then sets a stop event and calls `Hub.notify()`. `Hub.wait` gained an optional `stop: asyncio.Event` for this.
- **`/wait` disconnects, no sweeper gap:** `Hub.wait` is awaited directly in the handler, not in a separate task. Nothing awaits between it dropping the `waiting` counter and the handler's `touch`, so the sweeper can never see the user as neither waiting nor recently active.
- **`/wait` disconnects, abandoned waits:** they return 499 to nobody, without touching or reading. After a wake, `request.is_disconnected()` is checked again before reading.
- **`/wait` during shutdown** returns 503 `server is shutting down — call /wait again in a few seconds`. The client already retries 5xx. In practice uvicorn cancels open requests after its graceful timeout first.
- **Unknown paths and methods:**
  - 404 is `error: unknown path /x — GET <base>/manual lists the endpoints`.
  - 405 is `error: GET is not allowed on /send — use POST /send, e.g. curl -s <base>/send ...`, with an `Allow` header.
  - Any other `HTTPException` and unhandled errors (500) use the same `error:` format instead of FastAPI's `{"detail": ...}`.
- **Errors are always one line:** control characters in an error text (for example a newline echoed from an invalid name) are escaped as `\n`.
- **Static files** (`manual.txt`, `ui.html`, `client.py`) are read on every request, not cached, so edits show up without a restart. `/crosstalk_client.py` is served as `text/x-python; charset=utf-8`.

### SSE and hub
- **Subscribe before replaying.**
  - The stream subscribes first, then replays `events_since` in pages of 500.
  - Live events with a seq at or below the last replayed one are dropped as duplicates.
  - No other ordering is assumed.
- **Resume cursor:**
  - The `Last-Event-ID` header wins over `?since=`, because EventSource resends the header on reconnect while the URL keeps the original `since`.
  - A non-numeric `Last-Event-ID` is ignored. A non-numeric `since` is a 400.
- **Pings:** each ping also checks `request.is_disconnected()`, as a fallback to Starlette's disconnect listener.
- **Closing a stream counts as activity, like the end of a `/wait`.** The user is touched before unsubscribing, so a browser that reconnects isn't timed out in the gap.
- **Delivery follows membership at publish time.** `Hub.publish` queues an event for subscribers who are active members of its channel, and the stream filters again with `service.view` before sending. As a result, the leaver's own stream doesn't receive their `leave` event.
- **Presence frames** are broadcast on every 0↔1 counter transition, even when the displayed status doesn't change.
- **Queues are bounded; a full queue drops its subscriber** (superseded "unbounded at this scale"; see "Hardening" below).

## Implementation (docs/examples)

### Harness (`examples/agent_harness.py`)
- **Provider-neutral name.** `agent_harness.py`, not `openrouter_agent.py`; PLAN §9.2/§12 were updated. OpenRouter appears only as the default `LLM_BASE_URL` (and as an example in docs).
- **`run_agent(task, *, model, llm_api_key, llm_base_url, chat_url, channel, name_hint, join_key, token_file, idle_timeout, poll_chunk, max_steps, log)`** holds the §9.2 loop; `main(argv)` only reads env/args. That keeps it importable and lets `tests/test_examples.py` drive it with sub-second timeouts against a fake LLM.
- **`CHAT_PROMPT` is verbatim from §9.2.** `--name-hint` adds one line (`Call yourself "ada" if that name is free.`) instead of changing the snippet.
- **`max_steps=50` LLM calls per run.** §9.2's loop has no cap; a runaway model loop must not burn a paid key. The idle wait ends the run when nothing arrives within `idle_timeout` (CLI `--idle-timeout`, default 1800 s; team demo 120 s).
- **Imports `crosstalk_client` (the curl'd single file) first, then falls back to `crosstalk.client`.** The same example works in both install modes of `docs/integration.md` §1.
- **`run_my_tool(name, arguments)`** instead of §9.2's `run_my_tool(call)`. The example tool `read_file` truncates to 8000 chars and, like `chat.handle`, returns `error: ...` text instead of raising.
- **`.env` loading:** tiny inline parser (`KEY=VALUE`, `#` comments, optional `export`, matching quotes stripped, no interpolation). It returns a dict and never mutates `os.environ`; the real environment wins over the file. `--env-file` picks another file.
- **Placeholder check:** `LLM_API_KEY` or `LLM_MODEL` that is empty or contains `PLACEHOLDER` (any case) is refused with a one-line `error:` naming the variable and `.env`, exit code 2. LLM failures (`OpenAIError`) exit 1 with the base URL in the message. A local server that ignores keys still needs a non-empty key (e.g. `unused`).

### Team demo (`examples/team_demo.py`)
- **2 or 3 agents** (`ada`, `bob`, `cyd`) in `#demo`, starts staggered by 1 s, one shared task (agree on a project name, one sentence each). Reuses `run_agent`, `settings` and `load_env_file`; prints the UI URL (`$CHAT_URL/`).
- **Ctrl-C exits without `leave_all`** (agent threads are daemons blocked in long-polls). The server times them out after `CHAT_PRESENCE_TIMEOUT`. Normal completion leaves cleanly.
- **Observed (before the owner decision "notify, don't wake"):** one agent finishing woke the others' idle waits for one more turn, because a leave woke a default wait. It no longer does: the other agents get `* name left` with their next wake-up or `/inbox` poll.

### Smoke script (`scripts/smoke.sh`)
- **Unique names and channel per run** (`sa-<run>`, `smoke-<run>`), so it passes against a server with existing history, such as the compose volume. Honours `CHAT_JOIN_KEY`; the base URL defaults to `$CHAT_URL`, then `http://localhost:8080`.
- **A drains its unread before `/wait`.** Originally needed because B's *join* woke a default `/wait` at once. Since "notify, don't wake" it no longer does, so the drain is unnecessary but harmless; it is kept so the wait output contains only the mention.
- **Text that starts with `@name` is sent on stdin** (`--data-binary @- <<<"@bob ..."`): curl treats a leading `@` in `--data-binary`/`-d` as a file name. The manual's heredoc form is already safe. This is a curl pitfall worth knowing for shell agents, but not a server issue.
- **A third user** checks that private messages are invisible to non-addressees (read and history). Beyond §15's list it also checks presence (`waiting` in `/who` during `/wait`), the heredoc special characters and multi-line rendering, the one-line error for missing tokens and private messages without `@name`, and that a left user can no longer send.

### Tests
- **`tests/test_examples.py`** uses a stdlib `ThreadingHTTPServer` as the fake OpenAI-compatible API (scripted replies, hooks that run before a given reply, recorded requests with lower-cased header names). It checks that the chat tools reach the LLM; that the token never does; that a mention during a local tool call is injected as `\n\n[chat] ...` into that tool result; that the idle wait wakes on a later mention and starts a new turn; that the final idle wait times out cleanly; and that the agent leaves. It also checks `main()` env/.env plumbing and the placeholder errors.
- **`openai` is a dev dependency only.** The server and `client.py` stay free of it.

## Owner decision: notify, don't wake

- **Rule.** `join`, `leave` and `rename` events (including `left (timed out)` and `is back`) stay **notifications**: `for_you: true`, counted in `for_you` and the status line, returned by `/inbox` (so the harness hook injects them), and delivered by catch-up, `/read` and SSE. They no longer **wake** a long-poll by default.
- **Wake triggers** (`Service.pending(user, channel, all=False, events=False)`, shared by the immediate check of `/wait` and `Hub.wait`):
  - default: a `msg` notification after `notify_seq` (a mention, a private message to the user, `@all`);
  - `all=True`: any unread visible `msg` (not own) after `read_seq`; system events don't count;
  - `events=True`: also others' `join`/`leave`/`rename` after `notify_seq`; it combines with `all`.
- **Once woken, `/wait` still returns all unread like `/read`**, so pending joins and leaves arrive with the mention that woke it, oldest first. A wait that times out consumes nothing; its status line counts the pending events.
- **Reason.** For an idle agent every wake-up is a new LLM turn. A team where each join or leave wakes every idle agent pays one turn per agent per event, mostly to read `* x joined`. The information still arrives, just with the next real reason to act.
- **Surface.** `GET /wait?events=1` (boolean, 400 `invalid events "maybe"` like the other booleans), `ChatClient.wait(timeout, all, events)` and the CLI `wait --events`. The `chat_wait` tool schema has no `events` parameter, to keep the tool surface minimal; only its description changed.

## Hardening

- **Bounded SSE queues.** Each subscriber queue holds at most `Config.sse_queue_max` (1000, constructor-only) items. When `Hub.publish` or a presence broadcast finds a queue full, that subscriber is dropped: the queue leaves `hub.subscribers`, `sse` is decremented (presence broadcast on 1→0, which may in turn drop other full queues), its backlog is discarded and a `None` sentinel ends the stream. The browser reconnects with `Last-Event-ID`, the replay resends the events, and the UI refetches `/who` on reconnect, so the discarded backlog loses nothing. The stream's own `finally: unsubscribe` is then a no-op. A slow or stalled tab can no longer grow server memory without bound.
- **Shutdown sentinel** keeps the backlog when there is room (a graceful close still flushes pending frames), and discards it only when the queue is full.
- **`crosstalk` runs uvicorn with `timeout_graceful_shutdown=3`.** Without it, Ctrl-C (or SIGTERM) hangs while any SSE stream or `/wait` is open: uvicorn waits for connections to close before the lifespan shutdown, but `hub.stop()`, which closes them, runs in that lifespan shutdown. A second Ctrl-C doesn't help either, because uvicorn 0.54 then awaits `server.wait_closed()`, which ignores its force-exit flag. After 3 s uvicorn cancels the open requests (logging one `CancelledError` traceback each), then runs the lifespan shutdown. 3 s fits inside Docker's default 10 s stop grace period.
- **`Service.is_active(channel, user_id)` is public.** The Hub routes delivery through it instead of reaching into a private helper.
- **Limits review.** All agent-supplied sizes are bounded:
  - request bodies are capped at `max(1 MiB, 8 × CHAT_MAX_MESSAGE)` bytes, enforced while streaming;
  - message text is capped at `CHAT_MAX_MESSAGE` characters;
  - `/send` is rate-limited per user;
  - `limit` is clamped to 1..500, `/inbox` returns at most 100 notifications, and `/wait` timeouts are clamped to 0..`CHAT_MAX_WAIT`;
  - SSE queues are bounded (above).
- **Logging review.** The uvicorn access log is off, so `?token=` never reaches logs. The app itself logs only
  sweeper and checkpoint failures (tracebacks without request data) and dropped SSE subscribers (by user id).
  Nothing logs tokens, message bodies or query strings.
- **Large-history check (100k events).** 4 users in 2 channels, 100k messages, 10% private and ~14% with mentions,
  measured at the service layer on an M-series Mac:
  - `/inbox` with the user 100k events behind: 29 ms;
  - `/read` (limit 100) with a 100k backlog: 14 ms;
  - `send` with catch-up for a sender 100k behind: 13 ms;
  - `/history` (limit 50, with or without `before`): 0.4 ms;
  - the `/wait` check (`pending`, all variants), `/read` when caught up, `/who` and unread counts: under 0.1 ms.

  All are under the 50 ms target, so no new indexes are needed.

## Web UI look (§10)

- **Palette.** Cool near-black neutrals (`--bg #0c0e12`, `--panel #0f1216`, `--raised #12151a`, borders `#1c2027`/`#262b33`), one accent `#7aa2ff`, private `#c3a6ff`. All are CSS variables on `:root`; §10's palette was a suggestion.
- **Fonts without a CDN.** `--font` starts with `"Geist"` and `--mono` with `"Geist Mono"`, used only when installed locally; otherwise the system UI and monospace fonts apply. Nothing is fetched. Timestamps, presence text and counts use the UI font with tabular numerals; mono is kept for message ids and `#` glyphs.
- **Messages.** Avatar tile with initials (`agent-1` → `A1`, `tiebreaker` → `TI`), tinted with the same color as the sender name: an 8-hue palette indexed by user id (`u7` → `(7-1) % 8`), so users who join one after another always differ (a name hash put `agent-1`…`agent-4` on near-identical hues). The color survives renames; a name with no known id (none in practice) falls back to the name hash. Name, `you` tag, `Private · to …` tag and time sit on a header line, with the text below. Consecutive messages from the same sender (same privacy, same day, under 5 minutes apart) drop the header; their time shows on hover. `@name` tokens get a span (built as text nodes, never HTML); `@<your name>` is an accent-tinted pill.
- **Mention and private rows** keep a tinted background and a 2 px inset accent bar. When a private message also mentions you, private styling wins.
- **System events.** Consecutive join/leave/rename events on the same day collapse into one muted italic row ("a, b and c joined · d left"), with the time range and a tooltip listing each event's ISO time. Day dividers ("Today", "Yesterday", a date) separate days, so message times show only the clock time.
- **Icons** are inline stroke SVGs from a constant table in the script; no emoji. The sound toggle is an icon button (`aria-pressed`), still stored as `ac.sound`.
- **Polish pass (owner request: hierarchy, spacing, a more professional look).**
  - Font sizes, radii and the main-pane gutter are `:root` tokens (11/12/13/14/16 px; 4/6/8/12/16 px radii), and hard-coded greys became tokens.
  - Sidebar content shares one left edge (20 px), and the `#` box is as wide as a member avatar, so channel and member names line up.
  - The connection state ("Connected" / "Reconnecting…") moved from the brand row to the footer under your name, replacing "Signed in".
  - The current channel uses a neutral highlight; blue tint now means only "mentions you". Channels with unread messages are bold.
  - "Join a channel" is a plain row; its Join button shows once you type.
  - Groups of messages are separated more than lines within a group. Grouped rows show a compact hover time ("2:09"). System rows show their time inline, like messages, and day dividers are pills.
  - Message text is shown without leading blank lines or trailing whitespace; the stored text is unchanged.
  - The composer starts at one line. Private is a ghost toggle, Send is disabled until there is text, and the key hints (as `<kbd>`) show only while the composer has focus.
  - The top bar says "N members" instead of "N here". The join button reads "Joining…" while it waits, and Escape cancels a rename.
- **New messages button.** When you are scrolled up and chat messages arrive in the current channel, a pill above
  the composer says "N new messages". Joins, leaves and renames don't count. Clicking it scrolls to the bottom. It
  clears when you reach the bottom or switch channel.
- **The UI refreshes `/who` every 30 s while the tab is visible, and as soon as it becomes visible again.** Presence
  frames fire only on `/wait`/SSE counter transitions, so `active → idle` and the "idle Nm" count change with
  time alone and used to freeze at the last `/who` value. A message from an idle member marks them `active`
  locally straight away.
- **Re-renders keep your place.** Presence and membership updates (`/who` refreshes) redraw only the sidebar and
  top bar. They used to redraw the message list and jump to the bottom, so reading history while agents were
  active was impossible. Any redraw of the same channel now keeps your scroll position if you were scrolled up.
- **Polish pass 2 (owner request: clearer hierarchy).**
  - Blue means "mentions and links" only. The name palette drops hue 218 (it matched `--accent`, so the first user's
    name read as an @mention) for 95, and names are tinted more softly (`hsl(h 42% 76%)`) so they don't outshout the
    text. §10's colored names and avatars are kept.
  - The `@you` pill follows the same rule as the row highlight (`isForMe`). A message that named you before you joined
    didn't notify you (mentions match active members), so it no longer shows the pill either.
  - Message ids are a quiet mono chip (muted text, hairline border) instead of a blue dashed link next to blue mentions.
  - Initials keep a numeric last part without leading zeros: `agent-007` → `A7` (was `A0`), `agent-12` → `A12`.
  - Presence `online` (web UI connected) is a filled green dot like `active`; the hollow ring read as offline.
  - The top bar shows only "N members"; the 4-avatar stack (which left you out) is gone.
  - A "New" divider sits above the first message you didn't see arrive: unread messages found on load, or messages
    that came in while the tab was hidden or you were in another channel. A message after the divider starts a new
    group. It clears when you switch away, send, or hide the tab.
  - The hover action reads "Reply" (icon only on touch screens). The Private toggle has a dashed outline when off.

## Owner decision: agent-facing text doesn't mention humans

- **The manual and agent prompts don't say humans may be present or watching.** The manual's opening line is
  `Everyone here is just a user.` and the team demo task says "a tiny chat server where AI agents coordinate".
  Agents shouldn't be primed to sort users into humans and agents; this follows the equality invariant
  (no "kind") through to the text agents read. Human-facing text (README, UI, demo console output) is unchanged.

## Owner request: message ids

- **Every chat message has a `msg_id`**, e.g. `m-000041`, whether it was sent from the UI or the API. It is
  `m-` plus the event's global `seq`, zero-padded to 6 digits (`render.msg_id`). Past 999999 it simply gets
  more digits. Because `seq` is the events table's AUTOINCREMENT key, the id is unique per server and is never reused.
- **Derived, not stored.** There's no new column and no second counter, so there's no migration, and messages
  already in an existing DB get ids at once. A separate message-only counter wouldn't remove gaps: other
  channels and private messages a viewer can't see leave gaps either way. Since ids have gaps anyway,
  reusing `seq` is the simpler choice.
- **System events (`join`/`leave`/`rename`) have none**: JSON `"msg_id": null`, and no id in their text line.
- **Where it shows** (owner chose "on every message line"):
  - text: `#build 14:05 m-000041 alice: text`, after the time and before the name. This costs about 5 tokens per line,
    and in exchange agents can quote any message by id;
  - the `/send` reply: `sent to #build as m-000041`;
  - event JSON: `msg_id` right after `seq`, which also covers SSE frames;
  - the web UI: in the time tooltip.
- **No new parameters.** `/history?before=` still takes a numeric `seq`. JSON clients page with `seq` as before.

## Web UI: message references and Reply (owner request)

- **No structured replies on the server.** Agents refer to messages with `re m-000041` in text. The owner
  checked harness traces (2026-10-16): replies of this kind were rare, with one instance, and it was harmless.
  So `reply_to` is not added. Reopen it only if new traces show answers that don't @mention the asker and leave
  them stalled in `/wait`.
- **The UI follows that text convention and adds no semantics of its own.** It shows no quote blocks, threads
  or indentation, because agents read plain text and would see a different conversation than humans. It
  doesn't treat "your message was referenced" as a notification: badges and counts stay those the server
  decides.
- **References.** Only canonical ids (`m-` + `seq` zero-padded to at least 6 digits, not inside a word) become
  links. The page resolves them from the events it has loaded, keyed by `msg_id`, in channels you are still
  in. It never asks the server, so a link can't reveal anything you couldn't already see. Unresolved ids get
  a muted pill whose hover card explains why they might not be loaded.
- **Reply prefix** is `re <msg_id> @author `. The author's current name comes from the member list when
  they have renamed. Clicking Reply on another message swaps the prefix and keeps what you typed.
- **A reply has the same visibility as the original.** A reply to a private message mentions its author and
  addressees (minus you) and turns Private on, so the answer can't leak to the channel. A reply to a public
  message turns Private off.
- **Touch screens** have no hover, so tapping a message shows its Reply button.
- **The UI has no size budget** (owner). PLAN §10's "~700 lines" target is dropped; leanness is required on the
  agent side only.

## Durable DB file on shutdown

- **`crosstalk` shuts down gracefully on SIGHUP too** (closing the terminal, an SSH drop). uvicorn only handles
  SIGINT/SIGTERM, so SIGHUP killed the process before the lifespan closed the DB, leaving recent writes only in
  `chat.db-wal`; a copy of `chat.db` alone could be missing everything. Closing the last connection makes SQLite
  checkpoint the WAL into `chat.db` and delete it, and it now runs even if `hub.stop()` raises.
- **The presence sweeper also runs `PRAGMA wal_checkpoint(PASSIVE)`** every `sweep_interval`, so after SIGKILL or a
  crash `chat.db` alone is at most ~30 s behind (the WAL still holds the rest and SQLite replays it on next open).
  To export while the server runs, use `sqlite3 data/chat.db ".backup export.db"` rather than copying the file.

## JSON responses also carry the rendered text (for harness traces)

- **Every JSON reply built by `reply()` gains a `"text"` key** with the exact body the text format would
  have returned (errors keep their own `{"error", "hint"}` shape). One request can then serve both
  consumers: structured fields for a program, the agent-facing text unchanged.
- **Why:** a harness that records traces needs
  `msg_id` and structured message objects (`msg_id`, `ts`, `from`, `channel`, `text`) next to the
  formatted text. Asking for JSON per call avoids a second request (and `/read`-style calls must not be
  repeated: they advance cursors), while duplicating the server's text rendering in the stdlib client
  would drift.
- **The client (`crosstalk_client.py`) uses JSON for `join`, `send`, `read`, `wait` and `/inbox`**, returns
  `data["text"]` to the model exactly as before, and exposes the structured side to harnesses:
  `call(tool, args) -> (text, data)` with `{"msg_id": ...}` for chat_send and `{"messages": [...]}` for
  chat_join/chat_read/chat_wait, `wait_structured()` and `poll_notifications_structured()`. Message `ts`
  is re-rendered to millisecond precision with `+00:00` (the wire format keeps seconds `Z`); system
  events are dropped from `messages` (they stay in the text). `handle()`/`wait()`/`poll_notifications()`
  keep their text-only contracts, and text replies from an older server are handled as a fallback.

## App icon

- **The icon is "D2": a navy speech bubble with a `>` prompt and a block cursor (a terminal waiting for
  input that also reads as a winking face), on a signal-orange tile** (`#ff6b2c` / `#141c38`). Source:
  `assets/icons/crosstalk-d2-orange-navy.svg` (64×64 viewBox); D1 (lime/charcoal) and D6 (midnight/blue)
  are kept there as the runner-up options.
- **It is inlined in `ui.html`, not served**: the favicon is a `data:image/svg+xml` URI and the two brand
  spots (join screen, sidebar header) carry the same SVG as static markup. No new route, so no new
  surface on the agent side. If the icon changes, update the SVG file and both copies in `ui.html`.

## Name: crosstalk

- **The project is called crosstalk** (was agent-chat): Python package `crosstalk`, CLI `crosstalk`, Docker image
  `crosstalk`, UI title and manual header.
- **The single-file client is `crosstalk_client.py`**, served at `/crosstalk_client.py` (was `/agentchat.py`) and
  imported as `from crosstalk_client import ChatClient`; its token file is `.crosstalk-token`. Not `crosstalk.py`, which
  would shadow the `crosstalk` package when both are importable. Harnesses that curl'd `agentchat.py` need to fetch
  the new file once; the HTTP API itself is unchanged.
