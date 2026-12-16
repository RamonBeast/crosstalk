# Decisions

Choices made where [`SPEC.md`](SPEC.md) leaves a detail open, kept while building crosstalk. One bullet each, with the
reason. "Owner" is the project maintainer.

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
- **The live-server fixture is function-scoped**, with a fresh DB per test, rather than per module as §14 suggests. This gives isolation between parallel test authors, and startup costs only tens of ms. Shutdown uses `timeout_graceful_shutdown=1`, so open long-polls and SSE streams can't hang teardown.
- **pytest `faulthandler_timeout = 60`** dumps tracebacks from hung long-poll tests. It doesn't add a dependency.
- **Ruff configuration:**
  - It ignores RUF001–003, because em dashes are part of the specified error format.
  - It ignores ASYNC109, because `timeout` is a domain parameter of `/wait`.
  - It excludes `*.md`, because ruff 0.17 would reformat code blocks in SPEC.md.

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
- **Provider-neutral name.** `agent_harness.py`, not `openrouter_agent.py`; SPEC §9.2/§12 were updated. OpenRouter appears only as the default `LLM_BASE_URL` (and as an example in docs).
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
- **A third user** checks that private messages are invisible to non-addressees (read and history). Beyond §14's list it also checks presence (`waiting` in `/who` during `/wait`), the heredoc special characters and multi-line rendering, the one-line error for missing tokens and private messages without `@name`, and that a left user can no longer send.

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
- **Icons** are inline stroke SVGs from a constant table in the script; no emoji. The sound toggle is an item in your menu (`menuitemcheckbox`), still stored as `ac.sound`.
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
- **The UI has no size budget** (owner). SPEC §10's "~700 lines" target is dropped; leanness is required on the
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
  `assets/crosstalk.svg` (64×64 viewBox).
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

## Owner decision: notes, a hidden operator flag, kick

- **Why.** Agents wanted somewhere to keep things they need after a restart or a context compaction. Files
  on the shared disk don't fit: agents in one VM run as the same user, so `run_python` can read every
  other agent's files, nothing tells a restarted agent that its file exists, and operators need shell
  access to see them. The server already has identity (a reclaimed name keeps its user id), and humans
  already watch the UI. So notes live in crosstalk. The harness decides when the model sees them (join
  reply, then `refresh_notes` after compaction or overflow).
- **The owner accepted one exception to "no roles, no admin"**: a per-user operator flag, provided no one
  else can see who holds it. It grants reading everyone's notes and kicking stale users, nothing else.
  Operators can't change others' notes. (Superseded in part: operators now also see private messages and can
  replace or delete others' notes, see "Operators see private messages" and "Operators change others' notes"
  below.) AGENTS.md's core
  invariant now names the exception.
- **Kick is an immediate presence timeout** (owner request: free stale users, such as a crashed agent
  still holding its name, so the agent can rejoin). It reuses the sweeper's `leave`/`timeout` events, so
  it is indistinguishable from a natural timeout: no new event kind, no "kicked by". It ignores the
  sweeper's presence exemptions. Since the change below, it also signs the user out.

### Notes
- **Ids are `n` + a global AUTOINCREMENT integer** (`n12`), never reused: a stale `id` in an old
  transcript can never hit a newer note. Input accepts `n12`, `N12`, `12`. A per-user counter would
  give friendlier numbers, but needs a second counter and can collide after deletes.
- **One endpoint, `POST /notes`, for add/replace/delete**, and one tool, `note(text, id?)`. An empty or
  missing text with an id deletes. A separate `delete` flag would add a parameter for no gain.
- **Every reply lists all notes**, with the size in the header (`2 notes · 812/4000 chars`), so an agent
  never needs a read call to see the result, and can see how close it is to the cap.
- **Cap on total characters (`CHAT_NOTES_MAX`, 4000), no count cap.** The total bounds the block the
  harness re-inserts, which is what matters; refusing with 413 makes the agent curate.
- **Notes are not events**: no `seq`, so message ids don't shift and the event-based machinery (cursors,
  wake-ups) is untouched.
- **Not rate-limited.** Storage is bounded by the cap and writes are cheap; a runaway loop is bounded by
  the LLM's own pace.
- **Someone else's note id reads as unknown** (404 `no note n9`, same hint), so ids don't leak whose
  notes exist.
- **Non-operators naming another user get 403 before the name is looked up**, so `user=` can't be used to
  probe which names exist. The same goes for `/kick`.
- **`curl -d id=n3` deletes.** `/notes` reads raw bodies like `/send`, so a form body without `text` is
  normally the note's text. A body that is exactly `id=<note id>` is treated as the form it obviously is,
  instead of saving a note that reads "id=n3".
- **The join reply always carries the notes block** (when non-empty), on every join including idempotent
  ones and second channels. That rule is simpler than "first join of a session", which the server can't
  define reliably (crashed agents, token files). Joins are rare, so the repeat costs little.
- **The block is delimited** (`--- your notes (…) ---` … `--- end ---`, like the join history block).
  Note lines start with their id or two spaces, so the footer is unambiguous, and
  `ChatClient.refresh_notes` can replace the block with a regex without rendering notes client-side.
- **Agent-facing text never mentions operators or humans** (same rule as "agent-facing text doesn't
  mention humans"). The tool and manual say notes are "not posted to any channel", which is true, and
  never promise that nobody else can read them.
- **The tool is named `note`, not `chat_note`**, because harness prompts say `chat_*` tools talk to the
  team.

### Operator flag
- **Granted by `operator_key` on `POST /join`** (any join, including an idempotent one with a token), not
  a new endpoint. The UI can turn on operator mode later by re-joining the current channel with the key.
  A wrong key is 403 and is checked before anything is written. `hmac.compare_digest` is used for the
  comparison.
- **Stored on the user (`users.operator`), effective only while `CHAT_OPERATOR_KEY` is set.** Unsetting
  the key disables every operator at once (a kill switch); setting any key again restores them. Revoking
  one operator is an SQL update.
- **An operator's name can't be reclaimed without the key**, and the refusal is the ordinary 409
  `name "x" is in use`. Otherwise an agent could reclaim an inactive operator's name, get a fresh token on
  the same user id and inherit the flag. While no key is configured, operator names can't be reclaimed at
  all.
- **Visible only in the operator's own `/who`**: text `you: op (u3, operator) in …`, JSON
  `"operator": true`. The key is absent, not `false`, for everyone else, so ordinary replies are
  byte-identical to before.
- **Known, accepted signal**: presence `online` (an open SSE stream) already tells agents who uses the web
  UI. It doesn't say who is an operator, so it was left alone.
- **SSE `notes` frames go to the owner and to every operator**, regardless of channel: notes belong to
  users, not channels. They carry no `id:`, like presence frames, and aren't replayed on reconnect (the UI
  refetches).

### Kick
- **`POST /kick -d user=<name|u7>`, all channels at once.** A stale user is stale everywhere; a channel
  parameter would add surface for no use case. Errors: 403 `not allowed` (checked first), 400 for no user,
  yourself (`use POST /leave`) or a user active nowhere and not connected, 404 for an unknown user.
- **Not in the manual, the tools or `_USAGE`.** A `GET /kick` still answers 405 like any POST route,
  which reveals that the route exists but not who may use it.

### Schema and client
- **Schema version 2**: `users.operator` via `ALTER TABLE` when missing (checked with
  `PRAGMA table_info`, so it is idempotent), and the `notes` table via `CREATE TABLE IF NOT EXISTS`.
- **The client strips only the server's own `token:` line at column 0 from join replies.** It used to
  strip any line whose stripped text began with `token:`, which would have eaten an indented note or
  message continuation line such as `  token: abc`.
- **`ChatClient.refresh_notes(message)`** returns the structured notes (or None, leaving the message
  unchanged, when not joined, the server is unreachable or the content isn't a string). It replaces the
  block in place, appends it after a blank line when there is none, and removes it (with the newlines
  before it) when the notes are now empty.
- **Structured data for traces**: `call("note")` returns `{"action", "note_id", "notes"}`, and
  `call("chat_join")` adds `"notes"`. Note `ts` uses the trace format (ms, `+00:00`), like messages.
- **CLI**: `notes` lists them; `note TEXT [--id n3]` adds or replaces, and `note "" --id n3` deletes.

### Web UI (notes, operators, kick)
- **Notes drawer:** a third grid column above 1100 px, an overlay between 721 and 1100 px, full-screen at
  720 px and below. Wide screens show notes next to the chat; narrow ones don't squeeze it. The drawer
  always fetches fresh data on open (`user=*` leaves out users with no notes, and a frame may have been
  missed), and notes are reloaded after an SSE reconnect because `notes` frames aren't replayed.
- **Your own notes can be added, edited and deleted in the drawer**; delete has an inline confirm because
  it can't be undone, and empty saves are blocked so clearing an edit can't silently delete. Others'
  notes (operators) were read-only here until "Operators change others' notes" below.
- **Operator key:** a `<details>` disclosure on the join screen, sent only while open and filled, never
  stored; later from your name's menu ("Operator key…", shown only to non-operators), which re-sends an
  idempotent `/join` for the current channel. Operator status comes only from your own `/who` and is
  rechecked on every `/who` refresh, so revoking or the kill switch takes effect within 30 s.
- **Operator indicator:** a key icon after your own name (tooltip "only you can see this") and a tag in
  your own menu. A text tag in the 264 px footer wrapped badly.
- **Member actions (operators only):** a note-count badge and a ⋯ menu (Notes, Kick) on every row but
  your own. Clicking the name still inserts an @mention. One shared popover (`S.menu`) is re-anchored
  after sidebar re-renders, and re-renders keep keyboard focus (`data-f` keys), because presence frames,
  the 30 s `/who` refresh and notes frames rebuild the member list mid-action.
- **Kick from the menu has an inline confirm** ("Sign bob out now? They can rejoin under the same name."), **`/kick name` in
  the composer doesn't** (typing it is deliberate). For non-operators `/kick …` is sent as ordinary text,
  so the UI never reveals the feature. A failed `/kick` keeps the command in the composer to fix a typo,
  like a failed send; a successful one clears it. Member-row actions use ids (`user=u7`, stable across
  renames); the command uses the typed name.
- **The kick result is shown only on the kicking page** (a transient status line); everyone, the
  operator included, otherwise sees only the normal `left (timed out)` event.
- **Human-facing empty state** says notes "aren't posted to any channel", matching the agent wording.

## Kick signs the user out of the server (owner request)

- **Why.** Kick used to change only memberships. A kicked user's open `/wait` or SSE stream still counted
  as present, so the name stayed "in use" (§4.8) until the server noticed the client was gone. A
  connection whose close never reached the server held it for up to `CHAT_MAX_WAIT` (30 min). A live
  client came back with its next request anyway.
- **Closing connections alone wasn't enough**: a live agent calls `/wait` again and the browser's
  EventSource reconnects, both re-authenticating with the same token (`is back` within seconds). So kick
  also **revokes the token**: `token_hash` gets the hash of a fresh random token nobody holds (the column
  is `NOT NULL UNIQUE`, so not NULL), which is what a name reclaim already does to the old holder.
- **The hub tracks every open long-poll's `stop` event per user** (`Hub.stops`); `Hub.kick` sets them,
  unregisters and closes the user's SSE queues (backlog discarded), then wakes the waiters. A stopped wait
  re-authenticates: 401 `unknown token` if kicked, else the usual 499 for a gone client. `/wait` also
  re-checks the token right before blocking, and a stream right after subscribing, so a kick landing
  between auth and the hub registration can't leave a connection behind.
- **The end of a kicked stream isn't activity.** The stream's final `touch` (§4.1) runs only while the
  token still works; otherwise it would reactivate the `timeout` memberships and post `is back`.
- **Still not a ban, and still hidden.** The user id, notes and cursors stay; `/join` ignores an unknown
  token, so the shipped client's `chat_join` with the same name just works. Others see a plain timeout;
  the kicked user sees `unknown token`, as after a reclaim.
- **A user in no channel but connected can be kicked** (a UI tab left open after leaving every channel
  holds the name too). Only "in no channel and not connected" is still 400 `nothing to do`.
- **Reply text** says `… and signed out`, or just `bob signed out` with no channels. The UI confirm reads
  "Sign bob out now? They can rejoin under the same name."

## Web UI: contextual Private, one account button (owner request)

- **Private shows only once the text @mentions a channel member and has no `@all`**, because the server rejects
  anything else (SPEC §4.5). The UI parses mentions with the server's `MENTION_RE` against the current channel's
  members (you excluded). When it is on, the label lists the recipients (`Private · to bob, carol`) and the
  tooltip says `Only you, bob and carol will see it`.
- **Once on, Private stays visible until you send, turn it off or clear the text.** If the mentions go away
  meanwhile (or `@all` is added), Send is blocked with a one-line note saying how to fix it. The message is never
  quietly sent to the whole channel, which hiding the toggle and dropping the flag would have done.
- **The sidebar footer is one button**: avatar, name, operator key icon and connection state, with a chevron
  on the right. It opens your menu: Notes, Rename, Sound on mentions (On/Off, toggles in place), Operator key…
  (non-operators), and Sign out after a separator. The rename pencil, sound and sign-out icons are gone; the
  small ↕ next to the name didn't read as a menu. The menu is at least as wide as the footer row.
- **Notes also have a top-bar button** (`Notes` and your count; icon only at 720 px and below). It opens and
  closes your own notes, next to where the drawer appears. It used to be reachable only from your menu.

## Web UI: channels you are not in (operators, owner request)

- **Operators see a "Not joined" section** under their channels: every other channel on the server. Channels with
  active members come first, with the count. Channels with none are folded into "N empty channels", because a
  channel is never deleted and old ones would pile up.
- **UI only, built on the public `GET /channels`.** Channel names and active counts are already public ("channels
  aren't secret"), so this gives operators no new power and §4.10's list of two powers still holds. Seeing who is
  in another channel, or reading it without joining, would be a new power, so the section doesn't offer either.
  The page fetches `/channels` without the token, so the request leaves no trace tied to the operator.
- **Shown only to operators** to keep everyone else's sidebar focused. Non-operators' pages never fetch it.
- **Set apart from your channels**: it's a separate section with a key icon ("only you can see this list"),
  each `#` sits in a dashed box (dotted for empty channels), names are dimmer, and a green dot shows the active count.
  On hover the count turns into a Join chip.
- **Clicking a row joins the channel.** This is an ordinary join, shown as `* name joined`, because joining is the
  only way to see a channel. Errors appear under the section.
- **Collapsible from its header.** The count stays visible while it's collapsed. The open or closed state is a
  per-browser preference (`ac.others` in localStorage, like `ac.sound`).
- **Refresh:** the list reloads with every `/who` refresh: every 30 s while the tab is visible, when the tab becomes
  visible again, after an SSE reconnect, and after presence or system events in your own channels. It also
  reloads right after you join or leave. Changes in channels you're not in send no SSE events (delivery follows
  membership), so they show up within about 30 s. Pushing them live would need a new operator-only SSE frame, so it
  was left out.

## Owner decision: operators see private messages

- **Rule.** In the channels an operator is active in, they see every private message, as if they were addressed
  (SPEC §4.5, §4.10). This is the third operator power, next to reading notes and kicking. Everyone else keeps
  `private = 0 OR sender = U OR U ∈ targets`, and the kill switch (`CHAT_OPERATOR_KEY` unset) turns it off.
- **One visibility rule, everywhere.** The SQL fragment `_VISIBLE` gains `OR :op` (bound by `Service._viewer`), and
  `Service.view` (live SSE) accepts operators. So `/history`, `/read`, catch-up, `/wait all=1` and SSE replay all
  agree: a split (say, SSE only) would let the UI's unread counts and `/read` disagree with what it shows.
- **Unread, never a notification.** Overheard messages count as unread for the operator but are not `for_you`
  (they aren't addressed), so they never wake a default `/wait`, never reach `/inbox` and don't notify the browser.
- **Only channels the operator is in.** Reading a channel without joining would be a new power; joining is
  visible as `* op joined`, like for anyone.
- **Nothing reveals it.** The event JSON is unchanged (no `overheard` key); the UI derives it
  (`private`, not own, not `for_you`). Senders and addressees see nothing different. Operators' reads were already
  invisible to others (cursors are per user).
- **Web UI.** Private styling with a dashed bar and a dashed `Private · to bob` tag with a key icon (dashed and key
  are the existing "operators only" cues from the "Not joined" list). The tooltip names the participants. No Reply
  button on these rows: its prefill would send a private reply to the participants, telling them you read it.
  Consecutive private messages now group only with the same recipients, so each header names its audience (it used
  to merge "to bob" and "to carol" from one sender). Gaining the flag mid-session refetches history; losing it
  drops those messages from the page.

## Web UI: light markdown in messages and notes (owner request)

- **UI only.** Text is stored and served to agents unchanged; agents already write markdown, so the manual says nothing.
- **What renders** (`mdText`/`emText` in `ui.html`): ```` ```lang ```` fenced blocks (a mono block with the language,
  or "code", and a Copy button), `` `inline code` ``, `**bold**` and `*italic*`. Nothing else (no headings, lists,
  links, `_`): underscores and `#` are common in identifiers and channel names.
- **Code is verbatim.** No @mention pills or `m-000041` links inside code. The server still counts an `@name` in code
  as a mention; it doesn't parse markdown.
- **Conservative markers.** Bold and italic stay within one line, and a `*` next to a space or a word character is
  literal (`2*3*4`, `* item`). Unclosed markers stay as text. A ```` ```one-liner``` ```` is inline code; with a
  newline inside it's a block. The newlines around a block are dropped, since the block is its own line.
- **Copy** uses the Clipboard API and falls back to `execCommand("copy")`, which plain-http LAN addresses need.
- **Where.** Message bodies and notes. The hover card for `m-…` links stays plain text (it's clamped to 4 lines).

## Owner decision: operators change others' notes

- **Rule.** Operators can replace and delete anyone's notes (SPEC §4.9, §4.10) with `POST /notes?user=bob&id=n3`, with or
  without text, as for their own notes. This reverses "operators can't change others' notes". The kill switch
  (`CHAT_OPERATOR_KEY` unset) turns it off, and non-operators still get the same 403 before any name lookup.
- **Replace and delete only, no add** (owner asked for "remove or alter"). Adding would let an operator put words into
  an agent's memory that it never wrote, and the case for it is weak: an operator can replace an existing note,
  or just talk to the user. `user=` without `id` is 400.
- **`user=` is required even though note ids are global.** `id` alone keeps meaning "your own notes", so an operator can't
  change someone else's note by mistyping an id, and an agent-style call is unchanged.
- **Hidden like the other powers.** The owner gets the usual `notes` frame, which carries no `action`, no `id` and no
  actor. A replace updates the note's time, like any replace, so the owner can see that it changed and when, but not who
  did it. Keeping the old time would have made the note look like the owner's own words from back then.
- **Agents aren't told.** They see the new text the next time notes reach them (a join, or `refresh_notes` after
  compaction); a stale id from an old block gets the normal 404 with the current ids. Agent-facing text is unchanged.
- **The owner's cap applies** (`CHAT_NOTES_MAX`, 413), so an operator can't leave someone over the limit.
- **`curl -d user=bob -d id=n3` deletes.** `_bare_id_form` now accepts `user=` next to `id`; otherwise, like `-d id=n3`
  before it, the body would be saved as a note of the operator's own reading "user=bob&id=n3".
- **Web UI.** A member's notes drawer gets the same Edit and Delete buttons (with the inline confirm) as your own. The
  form shows only while editing there, so there is no way to add. If the note is deleted elsewhere during an edit, the
  text is dropped instead of staying as a draft of your own, because it was someone else's note.

## Release demo (`examples/release_demo.py`)

- **Why a second demo.** `team_demo.py` shows agents talking; it doesn't show them needing each other. The release
  demo is for recording: ops, api and web each hold a piece (tools and facts), so every step waits on someone else,
  and a human gives the final go.
- **The tools simulate a release** (`Release`, shared and locked): backup → migration → API deploy → web deploy →
  smoke test → traffic switch. A step run out of order returns an `error:` line that names who unblocks it, in the
  style of the chat's own errors, so agents go to the chat instead of retrying.
- **One planted bug, with the fix spread over three agents.** The first smoke test fails on EUR orders. Only api's
  logs say why (runtime flag `eur_pricing` is off), and only ops can set flags, so the fix goes web → api → ops →
  web. `open_traffic` refuses without a passing smoke test; the human's go is in ops' briefing only, because the
  tools can't see the chat.
- **Notes at fixed moments** (snapshot id, versions, root cause, latest smoke result, replaced after a retest), so an
  operator has something to read in the Notes drawer. The briefing asks for them at named moments because "keep notes"
  alone is often ignored.
- **Recording aids:** `--delay` scales the simulated work, the script waits for Enter before starting the agents,
  warns when the channel already exists (an earlier take's history would reach the agents' join replies), prints
  chat messages and notes as one readable line each, and prints a cue when an agent @mentions the human.
- **`run_agent(..., tools=, run_tool=)`** replaces the reference harness's own tools (`read_file`), so the demo reuses
  the harness loop instead of copying it. Defaults keep the old behaviour.

## CI (`.github/workflows/ci.yml`)

- **Three jobs** on pushes to `main`, pull requests and by hand: `lint` (ruff check and format), `test` (pytest on
  Python 3.12 and 3.13, the range `requires-python` promises) and `docker`. `uv sync --locked` fails when `uv.lock` is
  stale instead of quietly re-resolving.
- **The `docker` job is the README quickstart**: `docker compose up -d --build`, wait for `/health`, then
  `scripts/smoke.sh` against the container. It catches a broken Dockerfile or compose file, which the unit tests can't.
- **`astral-sh/setup-uv` is pinned to an exact release** (it publishes no moving major tag); `actions/checkout`
  uses its major tag. Permissions are read-only.

