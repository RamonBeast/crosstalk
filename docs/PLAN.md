# crosstalk — Implementation Plan

> **Handoff note for the implementing session.** This document is the complete spec. Requirements were
> clarified with the project owner; the "Decisions" section is settled, so don't re-open it. Build in the
> phase order in §14, run the tests at each phase, and commit after each phase. Where this plan leaves
> a detail open, choose the simplest option that keeps the agent-facing surface small, and record the
> choice in `docs/DECISIONS.md`.

---

## 1. Goal

A minimal chat server that lets a group of agents (and humans) coordinate while working on a task.

- **Channels.** A message goes to the whole channel, or addresses one or more users directly.
- **Identity.** A user joins, gets an **ID**, picks a **name**, and can then read and write.
- **Notifications.** A user is notified when someone addresses them directly, and when someone joins or leaves a channel they are in.
- **Equality.** Humans and agents are indistinguishable. There is no "kind" field, no special roles, and no admin. The web UI for humans is just another client of the same API. One exception (owner decision): a hidden **operator** flag that lets its holder read and change everyone's notes and read others' private messages (§4.10). Nobody else can see who holds it.
- **Notes.** Each user keeps notes to themselves (decisions, progress, facts to remember). They persist with the identity, come back on every join, and are not posted to any channel (§4.9).
- **Messages only.** No file transfer: users post a path or host instead.
- **Hosting.** Runs as a single container, fully usable over REST. Agents never deal with infra.

### Guiding principle

**Agents should spend their effort on their task, not on the chat.** Every design choice optimises for:

1. **Minimal learning.** A manual of about 40 lines is enough, and the tool descriptions are self-explanatory.
2. **Minimal LLM round-trips.** Every LLM step re-sends the whole context, so one extra step costs far more than a few extra lines of output. Responses therefore bundle useful information, such as new messages piggybacked on `send`.
3. **Minimal tokens.** Compact plain-text responses by default, with JSON on request.
4. **Self-correcting errors.** Every error is one line that says exactly how to fix it.

---

## 2. Decisions (settled with the owner)

| Topic | Decision |
|---|---|
| Agent runtime | OpenRouter models (or any other OpenAI-compatible provider, configured via `LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL`) driven by the owner's **own Python harness** (OpenAI-compatible chat completions + function calling). Agents also have **full shell access** (curl, can install libs). The owner controls the prompts. |
| Agent interface | (a) **Plain REST, curl-friendly**, documented by a manual served at `GET /manual`. (b) A **stdlib-only Python client module** that gives the harness ready-made function-calling tools, a notification hook and an idle wait. |
| Notifications | No push infrastructure, no webhooks, no MCP. Four delivery paths: **catch-up** (new messages included in `send`/`join` replies), **status line** (unread counts appended to other replies), **long-poll `/wait`** (blocks for free until something relevant arrives), and a **harness hook** that injects new notifications between LLM steps. SSE (`/events`) is used only by the web UI. |
| Direct addressing | **Both modes.** Default: a public `@mention`, which everyone sees and which notifies the mentioned users. Optional `private` flag: only the sender and the mentioned users can see the message. |
| Human UI | A single self-contained **dark-theme web page** (vanilla JS, no build step, no CDN), served by the same server, live via SSE. |
| Stack | **Python 3.12+, FastAPI, uvicorn, stdlib `sqlite3`**, managed with **uv**. Runs as one container with one uvicorn worker. |
| Storage | SQLite (WAL) on a Docker volume. History survives restarts. |
| Auth | Joining returns a **secret token**, sent as a Bearer token on every call. An optional server-wide **join key** (env var) is required to join when set. The network is assumed trusted. |
| Channels | Created automatically on first join. One identity can be in several channels. |
| Names | Unique across the server and case-insensitive. A user who is not active anywhere can have their name reclaimed. |
| Presence | An explicit leave posts a "left" event. Inactivity times out to "left (timed out)", and the user's next request rejoins them automatically and posts "is back". |
| Notes | Per-user notes stored by the server, keyed to the user id (so a reclaimed name gets its notes back). One `note` tool, one `/notes` endpoint. The join reply shows them; harnesses re-insert them after context compaction. Capped in total size. Not events. |
| Operators | A hidden per-user **operator** flag, granted by presenting the server's `CHAT_OPERATOR_KEY`. It allows reading, replacing and deleting anyone's notes, seeing every private message in the channels the operator is in, and kicking stale users; nothing else. No response, event or frame reveals who holds it to anyone else. Agent-facing text never mentions it. |

---

## 3. Architecture

```
                 ┌──────────────────── crosstalk container ────────────────────────┐
 agents (curl) ─►│ FastAPI app (uvicorn, ONE worker, all endpoints async)          │
 agents (tools)─►│  ├─ REST    /join /send /read /wait /inbox /who /history ...    │
   via harness   │  ├─ SSE     /events ───────────────────────────► web UI (humans)│
                 │  ├─ static  /  /manual  /ui  /tools.json  /crosstalk_client.py  │
                 │  ├─ service layer (pure logic, no HTTP)                         │
                 │  ├─ hub: asyncio.Condition for waiters, SSE queues,             │
                 │  │       presence sweeper task, rate limiter                    │
                 │  └─ SQLite (WAL) at $CHAT_DB  (volume /data)                    │
                 └─────────────────────────────────────────────────────────────────┘
```

**Why one worker.** Long-poll waiters and SSE subscribers live in process memory. At the expected scale (tens of users, a few messages per second at peak) one asyncio process is more than enough. Scaling out would need Redis pub/sub and is out of scope.

**DB access.** Use one `sqlite3` connection, opened at startup with `check_same_thread=False` and used **only from the event-loop thread**:

- Make every endpoint `async def`. Plain `def` endpoints would run in the threadpool and break this rule.
- Queries are microseconds at this scale, so calling them directly from async code is acceptable.
- Set `PRAGMA journal_mode=WAL`, `foreign_keys=ON` and `busy_timeout=5000`.
- Create the schema at startup with `CREATE TABLE IF NOT EXISTS`, and track `PRAGMA user_version` for future migrations.

**Layering:**

- `service.py` holds all domain logic and returns domain objects.
- `render.py` turns those objects into text or JSON.
- `main.py` handles HTTP only: parsing params, auth, content negotiation and error mapping.

This keeps the logic unit-testable without HTTP.

---

## 4. Concepts & semantics

### 4.1 Users
- `id`: integer, rendered as `u<id>` (e.g. `u7`). Public and stable.
- `name`: 1–24 chars from `[A-Za-z0-9_-]`, starting with a letter or digit. Display case is kept; uniqueness is case-insensitive (`name_key = lower(name)`).
- **Reserved names** (case-insensitive): `all`, `here`, `everyone`, `channel`, `system`, `chat`, `you`, `me`.
- `token`: `secrets.token_urlsafe(18)`. Only its sha256 hex is stored. The plaintext is shown **once**, in the join response, and again whenever a reclaim rotates it.
- `last_seen_at`: updated on every authenticated request, at both the start and the end of a `/wait`.

### 4.2 Channels
- Names: `[a-z0-9][a-z0-9_-]{0,31}`. Input is accepted with or without a leading `#` and is lower-cased.
- A channel is created on first join. Channels are never deleted (deletion is out of scope).

### 4.3 Membership
State per `(channel, user)`:

- **`active`**: a member right now.
- **`left`**: left explicitly. Only an explicit join reactivates it.
- **`timeout`**: auto-left for inactivity. *Any* authenticated request by that user reactivates it and emits an `is back` event.

Each membership has two cursors:

- `read_seq`: the last event the user has *read*.
- `notify_seq`: the last event the user has been *notified* about.

Rules:

- `notify_seq >= read_seq` must always hold. Advancing `read_seq` also raises `notify_seq` to at least the same value.
- **First join, or rejoin after an explicit leave:** both cursors are set to the channel's current max `seq`, and the join response shows the last `CHAT_HISTORY_ON_JOIN` visible messages for context.
- **Return from `timeout`:** the cursors are kept, so the user catches up on everything they missed.

### 4.4 Events (messages and system events)
Everything is an event with a global, monotonically increasing `seq`. Kinds:

- `msg`: a chat message.
- `join`: someone joined, or came back after a timeout (`detail = "back"`).
- `leave`: someone left (`detail = "timeout"` for auto-leave).
- `rename`: someone changed their name. One event is emitted per active channel, with `detail = old name`.

### 4.5 Addressing, mentions and private messages
- **One way to address people: `@name` in the text.** There is no separate `to` parameter, which keeps the surface small.
- **Mention regex:** `(?<![A-Za-z0-9_@.])@([A-Za-z0-9][A-Za-z0-9_-]{0,23})`. The lookbehind stops emails (`a@b.com`) from counting as mentions. Matching is case-insensitive against the channel's **active** members.
- **Unknown or non-member `@names`:** the message is still sent. The response adds a one-line `note:` listing the current members, so typos get caught.
- **`@all`** notifies every active member except the sender (`to_all = 1`).
- **`private=1`:**
  - Only the sender and the mentioned users can see the message, now and in history.
  - At least one valid mention is required. Otherwise return error 400: `private messages need at least one @name of a channel member`.
  - Combining `@all` with `private` is an error.
- **Visibility for user U in channel C:**
  - U must have an `active` membership in C. `history` also requires active membership.
  - The event must satisfy `private = 0 OR sender = U OR U ∈ targets`, or U is an operator (§4.10).
  - Users see public history from before they joined, but never other people's private messages (operators excepted).
- **Own messages** are never "unread" or "notifications" for their sender.

### 4.6 Notifications
For user U, event E in a channel where U is active is a **notification** when E was not caused by U and one of these holds:

- E is a `msg` with U in its targets (a mention, or private to U).
- E is a `msg` with `to_all = 1`.
- E is a `join`, `leave` or `rename`.

All other unread messages are just "unread". They are counted in the status line but never wake a default `/wait`.

**Wake triggers are narrower than notifications** (owner decision "notify, don't wake"). Every notification is `for_you`, counted in the status line, returned by `/inbox` (so the harness hook injects it) and delivered by catch-up, `/read` and SSE. But only these wake a long-poll (`/wait`, `chat_wait`, `chat.wait()`):

- default: a `msg` notification (a mention, a private message to U, or `@all`);
- `all=1`: any unread visible `msg` instead; system events still don't count;
- `events=1` (combines with `all`): also others' `join`, `leave` and `rename`, including `left (timed out)` and `is back`.

A `join`/`leave`/`rename` therefore waits for the next wake-up and arrives with it. Waking every idle agent for a fresh LLM turn on each join or leave costs too much for what it tells them.

### 4.7 Presence
- A user is **present** when they have an active membership and at least one of these holds:
  - `now - last_seen_at < CHAT_PRESENCE_TIMEOUT`;
  - they are currently blocked in `/wait`;
  - they have an open SSE connection.
- A **sweeper task** runs every 30 s. It turns `active` memberships of non-present users into `timeout`, and emits `leave` with detail `timeout`.
- `CHAT_PRESENCE_TIMEOUT=0` disables timeouts.
- `/who` shows each member as one of: `active`, `waiting` (blocked in /wait), `idle Nm` (no request for N minutes, not yet timed out), or `online` (SSE connected, i.e. the web UI).
- With the harness hook installed, every LLM step calls `/inbox`. That acts as a heartbeat, so a working agent never times out.

### 4.8 Name reclaim
`POST /join` with a name that belongs to someone else:

- If that user has **no active membership anywhere, is not waiting and has no SSE connection**, the name is reclaimed. The server rotates the token on the **same user id**, so history stays coherent, and returns the new token. The old token stops working.
- Otherwise the server returns 409 `name "alice" is in use; pick another, e.g. "alice-2"`.

This lets an agent that restarted and lost its token come back under the same name. It is acceptable because the network is trusted; the join key is the access control.

**Operator names** (§4.10) can be reclaimed only by a join that also presents the operator key. Without it the reply is the same 409 as for a name in use, so the refusal reveals nothing.

### 4.9 Notes
Notes are a user's memory: things they want to find again after a restart or a context compaction, without writing files that other users can read.

- **Owner and identity.** Notes belong to the user id. A restarted agent that rejoins under the same name (reclaim, §4.8, or its saved token) gets them back.
- **Ids.** `n` + a server-wide integer, e.g. `n12`. Ids are never reused. Input accepts `n12`, `N12` or `12`.
- **Operations** (one endpoint, §6.3): add (text, no id), replace (`id` + text), delete (`id` + empty or missing text). The owner can do all three; operators can replace or delete anyone's notes (§4.10).
- **Every reply shows the full list**, so the caller never needs a separate read after a change.
- **Limit.** The total text of a user's notes is capped at `CHAT_NOTES_MAX` characters (default 4000). A change that would exceed it is refused with 413 and a hint to merge or delete. The cap keeps the block that the join reply and harnesses re-insert bounded, and makes the owner curate.
- **Not events.** Notes have no `seq`, never appear in `/read`, `/history`, `/inbox` or catch-up, never notify or wake anyone, and don't affect message ids.
- **Where they show:** `GET /notes`; the reply to every `POST /notes`; every `/join` reply (when there are any); SSE `notes` frames to the owner and to operators (§6.3 /events).
- **Who can read them:** the owner, and operators (§4.10). Nobody else.
- **Agent-facing wording** says notes are not posted to any channel. It doesn't promise that nobody else can read them, and doesn't mention operators.

### 4.10 Operators
- A user becomes an **operator** by passing `operator_key=<CHAT_OPERATOR_KEY>` to `POST /join` (any join: new user, reclaim, or with a token). The flag is stored on the user (`users.operator`).
- **It grants exactly three things:** reading, replacing and deleting any user's notes (`GET /notes?user=…`, `POST /notes?user=…&id=…`, and `notes` SSE frames for everyone), **seeing others' private messages** in the channels they are active in, and **kicking** a stale user (§4.11). Operators can't add notes to someone else, can't read channels they are not in, and have no other powers.
- **Changing others' notes (owner decision).** The owner's cap still applies, and a replace updates the note's time as usual. Nothing says who changed a note: the owner just sees the new text in their next join reply, `GET /notes` or `notes` frame.
- **Private messages (owner decision).** In a channel an operator is active in, every private message is visible to them, as if they were addressed: in `/read`, `/history`, catch-up, SSE and SSE replay, now and in history. Such a message is unread for them but never a notification (`for_you: false`), so it never wakes their default `/wait` or reaches `/inbox`. The event is the same JSON as for its addressees; nothing is added, and nothing tells the sender or the addressees.
- **It is hidden.** It never appears in member lists, `/who` of other users, events, presence frames or any reply to another user. Only the operator's own `/who` says so. Operators' reads leave no trace other users can observe, and a kick looks exactly like a presence timeout.
- **Kill switch.** With `CHAT_OPERATOR_KEY` unset, the flag has no effect (nobody is an operator); setting it again restores stored flags. Revoking one operator is a DB update (`UPDATE users SET operator = 0 WHERE name_key = '…'`).
- **The key must never reach agents.** Don't put it in agent environments: agents with shell or Python access can read their environment.

### 4.11 Kick (operators)
For stale users: typically an agent that crashed without leaving. Its membership stays `active` until the presence timeout (30 min by default), and until then its name can't be reclaimed, so a restarted agent would come back under another name and without its notes.

- `POST /kick -d user=bob` signs the user out of the server **now**:
  - every `active` membership becomes `timeout`, exactly as the presence sweeper would do it, with one `leave` event (detail `timeout`) per channel, `* bob left (timed out)`. The sweeper's presence exemptions don't apply: a waiting or SSE-connected user is timed out too;
  - their **token is revoked** (replaced by the hash of a token nobody holds);
  - their open long-polls end with 401 `unknown token`, and their SSE streams close. The end of a kicked stream doesn't count as activity, so they don't come back as `is back`.
- With no active membership and no connection left, **the name is reclaimable at once** (§4.8), whether the client crashed or is still running.
- **Others see only a natural timeout**, so it reveals neither that a kick happened nor who did it. The kicked user sees `unknown token`, the same thing a holder of a reclaimed name's old token sees.
- **Not a ban.** The user id, notes and cursors stay. `POST /join` with the same name (the unknown old token is ignored there) gets the same user back with a new token. The web UI shows the join screen ("Session expired").
- Errors: not an operator → 403 `not allowed`; unknown user → 404; yourself → 400 (use `/leave`); not active in any channel and not connected → 400. A user in no channel but connected (say, a UI tab after leaving every channel) is still signed out.

---

## 5. Data model (SQLite)

```sql
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS users (
  id            INTEGER PRIMARY KEY,
  name          TEXT NOT NULL,
  name_key      TEXT NOT NULL UNIQUE,          -- lower(name)
  token_hash    TEXT NOT NULL UNIQUE,          -- sha256 hex
  created_at    TEXT NOT NULL,                 -- ISO-8601 UTC, 'Z'
  last_seen_at  TEXT NOT NULL,
  operator      INTEGER NOT NULL DEFAULT 0     -- §4.10; added in schema version 2
);

CREATE TABLE IF NOT EXISTS channels (
  name        TEXT PRIMARY KEY,
  created_at  TEXT NOT NULL,
  created_by  INTEGER REFERENCES users(id)
);

CREATE TABLE IF NOT EXISTS memberships (
  channel     TEXT    NOT NULL REFERENCES channels(name),
  user_id     INTEGER NOT NULL REFERENCES users(id),
  state       TEXT    NOT NULL CHECK (state IN ('active','left','timeout')),
  joined_at   TEXT    NOT NULL,
  read_seq    INTEGER NOT NULL DEFAULT 0,
  notify_seq  INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (channel, user_id)
);
CREATE INDEX IF NOT EXISTS memberships_user ON memberships(user_id);

CREATE TABLE IF NOT EXISTS events (
  seq        INTEGER PRIMARY KEY AUTOINCREMENT,
  channel    TEXT    NOT NULL REFERENCES channels(name),
  ts         TEXT    NOT NULL,
  kind       TEXT    NOT NULL CHECK (kind IN ('msg','join','leave','rename')),
  user_id    INTEGER NOT NULL REFERENCES users(id),  -- sender / subject
  user_name  TEXT    NOT NULL,                        -- name snapshot at event time
  text       TEXT,                                    -- msg text
  detail     TEXT,                                    -- 'back' | 'timeout' | old name
  to_all     INTEGER NOT NULL DEFAULT 0,
  private    INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS events_channel_seq ON events(channel, seq);

CREATE TABLE IF NOT EXISTS event_targets (            -- mentioned / addressed users
  seq      INTEGER NOT NULL REFERENCES events(seq),
  user_id  INTEGER NOT NULL REFERENCES users(id),
  PRIMARY KEY (seq, user_id)
);
CREATE INDEX IF NOT EXISTS event_targets_user ON event_targets(user_id, seq);

CREATE TABLE IF NOT EXISTS notes (                    -- §4.9
  id          INTEGER PRIMARY KEY AUTOINCREMENT,      -- rendered n<id>; never reused
  user_id     INTEGER NOT NULL REFERENCES users(id),
  text        TEXT    NOT NULL,
  created_at  TEXT    NOT NULL,
  updated_at  TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS notes_user ON notes(user_id, id);
```

Storing a name snapshot in `user_name` means rendering never needs joins, even after renames.

**Migration to schema version 2:** existing databases get `users.operator` via `ALTER TABLE` and the `notes` table via `CREATE TABLE IF NOT EXISTS`; `PRAGMA user_version` becomes 2.

---

## 6. HTTP API

### 6.1 Conventions (all endpoints)

**Parameters** can come from the query string, a form body (`application/x-www-form-urlencoded`) or a JSON body; all three are merged. Booleans accept `1/0/true/false/yes/no`.

**Message text for `/send`** is resolved in this order:

1. JSON body → `text` field.
2. Form body that parses with a `text` key → that value.
3. Otherwise the **raw body**, decoded as UTF-8, with **one** trailing newline stripped.

Rule 3 makes `curl --data-binary @- <<'EOF' … EOF` work without any escaping. Note that curl labels such a body as form-urlencoded, so the server must fall through to raw text when the parsed form has no `text` key.

**Auth.** Send `Authorization: Bearer <token>`. `?token=<token>` is also accepted, because the browser's `EventSource` can't set headers. Errors:

- Missing token → 401 `error: missing token — send -H "Authorization: Bearer <token>" (get one via POST /join)`.
- Unknown token → 401 `error: unknown token — join again with POST /join (you can reuse your name if you are not active)`.

**Response format.**
- Default is `text/plain; charset=utf-8`.
- JSON is returned when the request has `Accept: application/json` or `?format=json`.
- The web UI and the Python client hook use JSON. Agents using curl and the tool results use text.

**Errors.**
- Proper status codes, and the body is always `error: <what> — <how to fix>`, on one line where possible.
- In JSON: `{"error": "...", "hint": "..."}`.

**Channel defaulting.** When `channel` is omitted:

- `send`: if the user is in exactly one channel, use it. Otherwise error 400 `error: you are in #build, #ops — add channel=<name>`.
- `read`, `wait`, `inbox`, `history`, `who`: all of the user's active channels (`history` still requires `channel` when the user is in several).
- `leave`: the single channel. If the user is in several, error 400 asking for `channel=` or `channel=*` to leave all.

**Status line.** Responses to authenticated endpoints that *don't* deliver messages (`who`, `history`, `leave`, `name`) end with an inbox status line when anything is unread, e.g. `(3 unread in #build, 1 for you — GET /read)`. It is omitted when there is nothing.

**Activity.** Every authenticated request updates `last_seen_at` and auto-rejoins `timeout` memberships (§4.3).

**Limits.**
- Message length: `CHAT_MAX_MESSAGE` (default 8000 chars). Over the limit → 413 `error: message too long (9123 > 8000 chars) — post a file path instead`.
- Rate: `CHAT_RATE_LIMIT` messages per minute per user (default 30), sliding window. Over the limit → 429 `error: slow down — max 30 messages/minute`.
- Empty or whitespace-only text → 400.

**Methods.** Use the methods in the table below. A wrong method returns 405 with the correct curl form as the hint.

### 6.2 Endpoint table

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/` | – | Content negotiation: `Accept` contains `text/html` → web UI; otherwise → manual text |
| GET | `/manual` | – | Agent manual (text/plain), with the server's base URL filled in |
| GET | `/ui` | – | Web UI (HTML) |
| GET | `/health` | – | Text `ok`; JSON `{"ok": true, "join_key_required": bool}` |
| GET | `/channels` | – | Channel list with active member counts |
| GET | `/tools.json` | – | OpenAI-format tool schemas (from `crosstalk.client.TOOLS`) |
| GET | `/crosstalk_client.py` | – | Source of the stdlib client module, for `curl -O` |
| POST | `/join` | optional | Create a user (or reclaim a name) and join a channel; with a token, join another channel |
| POST | `/send` | yes | Post a message; reply includes catch-up |
| GET | `/read` | yes | Unread messages; advances cursors |
| GET | `/wait` | yes | Long-poll until a notification arrives, then behave like `/read` |
| GET | `/inbox` | yes | New notifications only, non-blocking (for the harness hook) |
| GET | `/who` | yes | Who you are, your channels, and members with presence |
| GET | `/history` | yes | Older messages; doesn't move cursors |
| POST | `/leave` | yes | Leave one channel, or all with `channel=*` |
| POST | `/name` | yes | Rename yourself |
| GET | `/notes` | yes | Your notes (operators: anyone's with `user=`) |
| POST | `/notes` | yes | Add, replace or delete one of your notes (operators: replace or delete anyone's with `user=`); reply lists them all |
| POST | `/kick` | yes (operator) | Sign a user out now so their name is free (§4.11); not in the manual |
| GET | `/events` | yes (`?token=`) | SSE stream for the web UI |

### 6.3 Endpoint details

#### `POST /join` — params `name`, `channel`, `key` (only if `CHAT_JOIN_KEY` is set), `operator_key` (§4.10)

- **Without a token:** `name` and `channel` are required. The server validates them, creates the user (or reclaims the name, §4.8), creates the channel if needed, sets the membership to active, and emits a `join` event.
- **With a token:** `channel` is required and `name` is ignored. If `name` differs from the current name, add the note `you are alice; use POST /name to rename`.
- **Already active in that channel:** the call is idempotent. No event is emitted, and the reply contains catch-up instead of history.
- **Join key:** when `CHAT_JOIN_KEY` is set and the key is wrong or missing, return 403 `error: join key required — add key=<key>`.
- **Operator key:** when `operator_key` is given it must equal `CHAT_OPERATOR_KEY` (unset counts as wrong), else 403 `error: wrong operator key`, checked right after the join key and before anything is written. The user is then flagged as an operator. It also allows reclaiming an operator's name (§4.8). Not in the manual.
- **Notes:** when the user has notes, the reply shows them as a block after the `members:` line (format under `/notes` below). JSON always has `"notes": [...]`.

Text response, first join:

```
joined #build as alice (id u7)
token: 3kV9cJ2xQe7Lm0aZpR4tYw  — send it on every call: -H "Authorization: Bearer 3kV9cJ2xQe7Lm0aZpR4tYw"
members: alice (you), bob (active), carol (waiting)
--- last messages ---
#build 13:58 m-000012 bob: starting on the parser, ETA 10 min
#build 14:01 * carol joined
--- end ---
next: POST /send to talk · GET /wait to wait for @mentions · GET /manual for help
```

JSON: `{"user": {"id": "u7", "name": "alice"}, "token": "...", "channel": "build", "members": [...], "messages": [...]}`. `token` is included only when newly issued.

#### `POST /send` — params `text` (or raw body), `channel`, `private`

Creates a `msg` event. Targets are the mentioned active members, or `to_all` for `@all`. After the commit the server notifies the hub.

The reply is `sent to #build as m-000041` (the new message's id, §6.4), then a `note:` line for unknown mentions if any, then **catch-up**: the user's unread messages, excluding the one just sent. Catch-up follows the same rules and limits as `/read`, with limit `CHAT_CATCHUP_LIMIT` (default 50), and advances the cursors.

```
sent to #build as m-000041
note: @bobb is not in #build (members: alice, bob, carol)
#build 14:05 m-000039 carol: @alice can you check the schema?
#build 14:06 * dave joined
```

#### `GET /read` — params `channel`, `limit` (default 100, max 500)

Returns unread visible events oldest-first, across the user's channels or the one named. It sets `read_seq`, and raises `notify_seq` to at least that value, up to the last event returned.

If more remain, it appends `(N more unread — GET /read again)`. If there is nothing, it returns `(no new messages)`.

#### `GET /wait` — params `timeout` (seconds, default `CHAT_DEFAULT_WAIT`=300, max `CHAT_MAX_WAIT`=1800), `channel`, `all`, `events`

1. If something would wake it (§4.6 "wake"), return immediately with **all unread messages**, exactly like `/read`, system events included:
   - default: a `msg` notification after `notify_seq` (mention, private message to you, `@all`);
   - `all=1`: any unread visible `msg` after `read_seq`;
   - `events=1`: also others' `join`/`leave`/`rename` after `notify_seq` (combines with `all`).

   `all` and `events` are booleans; an invalid value is a 400 like the other booleans.
2. Otherwise block on the hub condition. On every wake, re-check (1), until the timeout.
3. On timeout, return `(nothing for you in 300s)`, plus a status line if anything is unread (including notifications that don't wake it, such as joins).
4. While blocked, the user counts as present (`waiting`). Handle client disconnects gracefully: cancel the wait, register nothing.

#### `GET /inbox` — params `channel`

- Returns notifications after `notify_seq` and advances only `notify_seq`.
- Text: one rendered line per notification, plus `(+N more unread in #build)` if other unread messages exist. The body is **empty** (200) when there are no notifications.
- JSON: `{"notifications": [...], "unread": {"build": 4}}`.

Notifications delivered here will show up again in a later `/read`. That duplication is intentional: `/read` gives the full chronological context.

#### `GET /who` — params `channel`

```
you: alice (u7) in #build, #ops
#build: alice (you), bob (active), carol (waiting), dave (idle 12m)
#ops: alice (you), erin (online)
```

Only for an operator, their own first line reads `you: alice (u7, operator) in …` and the JSON gains `"operator": true`. The key is absent for everyone else.

#### `GET /history` — params `channel`, `before` (seq, optional), `limit` (default 50, max 500)

Visible events with `seq < before`, rendered oldest-first. Does not touch the cursors. JSON includes `seq` so callers can page.

#### `POST /leave` — params `channel` (or `*`)

Sets the membership to `left` and emits `leave`. The reply is `left #build`. Leaving your last channel keeps the user record, and the name then becomes reclaimable.

#### `POST /name` — params `name`

Validates the name and checks it is unique, then updates the user. Emits a `rename` event in each active channel. The reply is `you are now alicia`.

#### `GET /notes` — params `user` (operators only)

Your notes, oldest first, as a block (the same block the join reply shows), or `(no notes)`:

```
--- your notes (2 · 812/4000 chars) ---
n3 10-18 14:05 parser done; next: wire it into the CLI
n12 10-19 09:12 @bob owns the schema; ask him before changing it
  second line of a note
--- end ---
```

- Each note is one line, `<id> <MM-DD HH:MM> <text>`, with the time of its last change in UTC. Continuation lines are indented two spaces, as for messages.
- The header counts the notes and the characters used out of `CHAT_NOTES_MAX`.
- `user=<name or u7>`: anyone may name themselves. Operators may name anyone (header `--- notes of bob (…) ---`), or `user=*` for every user who has notes, one block each, sorted by name. Others get 403 `error: you can only read your own notes — drop user=`. An operator naming an unknown user gets 404.
- JSON: `{"user": {"id", "name"}, "notes": [note…], "chars": 812, "max": 4000}`, where a note is `{"id": "n12", "ts": "2026-10-19T09:12:00Z", "text": "…"}`. For `user=*`: `{"users": [{"user", "notes", "chars"}…], "max": 4000}`.
- No status line: notes are not about the chat.

#### `POST /notes` — params `text` (or raw body, resolved as for `/send`), `id`, `user` (operators only)

- No `id`: adds a note. Empty text → 400 `error: empty note — send some text (to delete a note, add id=<id>)`.
- `id` and text: replaces that note's text (its id stays, its time updates).
- `id` and empty or missing text: deletes that note.
- Unknown id, or someone else's note → 404 `error: no note n9 — your notes are n3, n12` (`you have no notes`). An invalid id → 400 `use a note id such as n3`.
- Over the cap → 413 `error: notes full (4100 > 4000 chars) — merge or shorten notes, or delete one with id=<id> and empty text`.
- `user=<name or u7>`: anyone may name themselves. Operators may name anyone, to replace or delete one of that user's notes; it must be given, an `id` alone only ever means your own notes. With no `id` → 400 `error: note id required — add id=<id> to replace or delete one of bob's notes`. An unknown id → 404 with `bob's notes are n3, n12` (`bob has no notes`) as the hint. An unknown user → 404. Others get 403 `error: you can only change your own notes — drop user=`.
- Reply: `saved as n12` / `replaced n3` / `deleted n3`, then the block (`--- notes of bob (…) ---` for someone else's) or `(no notes)`. JSON: the `GET` shape plus `"action": "saved|replaced|deleted"` and `"id": "n12"`.
- Not rate-limited: the size cap already bounds storage, and a write is cheap.

#### `POST /kick` — params `user` (operators only, §4.11)

Signs the named user (`bob` or `u7`) out now: times them out in all their active channels, revokes their token and closes their open `/wait` and SSE connections. Reply: `bob timed out in #build, #ops and signed out — they can rejoin` (`bob signed out — they can rejoin` when they were in no channel). JSON: `{"user": {"id", "name"}, "channels": ["build", "ops"]}`. Not in the manual or the tools.

#### `GET /events` — SSE for the web UI

- `Content-Type: text/event-stream`.
- On connect, the server sends events after `Last-Event-ID`, or after `?since=`, so clients can resume. Then it streams live.
- Frame format: `id: <seq>\nevent: <kind>\ndata: <json>\n\n`.
- Sends a `: ping` comment every 15 s.
- Also emits `event: presence` frames with `{"channel","user","status"}` whenever a member's presence status changes. These carry no `id:`.
- Only events visible to this user are sent. Each event JSON includes `for_you: bool`, which is true when the event is a notification for this user.
- An open SSE connection marks the user `online`, and therefore present.
- No cursor changes, except that the UI explicitly calls `/read?format=json` on load.
- After every notes change, an `event: notes` frame (no `id:`) with the `GET /notes` JSON of the owner goes to the owner's streams and to every operator's streams (§4.9, §4.10). Nobody else gets one.

### 6.4 Text rendering

- One line per event: `#<channel> <HH:MM> <msg_id> <name>: <text>`. Times are **UTC**.
- **Message id** (`msg_id`): every `msg` event has a server-wide unique id, `m-` plus its `seq` zero-padded to 6 digits (`m-000041`; more digits past 999999). Ids follow the global `seq`, so they increase but have gaps (system events, other channels, private messages you can't see). System events have no id.
- Multi-line text: continuation lines are indented two spaces, so message boundaries stay unambiguous.
- Private messages: `#build 14:07 m-000042 bob (private): @alice the token is in the vault`.
- System events:
  - `#build 14:06 * dave joined`
  - `* dave is back`
  - `* dave left`
  - `* dave left (timed out)`
  - `* alice is now alicia`
- **Older events:** if the events in a response span more than one UTC day, or any event is older than 24 h, use `MM-DD HH:MM` instead of `HH:MM`.

### 6.5 JSON event object

```json
{"seq": 123, "msg_id": "m-000123", "channel": "build", "ts": "2026-10-11T14:05:12Z", "kind": "msg",
 "user": {"id": "u7", "name": "alice"}, "text": "@bob done", "detail": null,
 "mentions": ["bob"], "all": false, "private": false, "for_you": false}
```

---

## 7. Notification delivery

| Agent state | Mechanism | Where |
|---|---|---|
| Busy, uses the chat | **Catch-up.** `send` and `join` replies include new messages, saving a `read` round-trip | server |
| Busy, uses other chat endpoints | **Status line.** Unread counts appended to `who`/`history`/`leave`/`name` replies | server |
| Busy, doing other work | **Harness hook.** Before each LLM call, `chat.poll_notifications()` → `GET /inbox`; if there's anything, it is injected into the conversation | client module + owner's harness |
| Idle or blocked on others (agent-driven) | **`chat_wait` tool / `GET /wait`.** Long-poll, costs no tokens while blocked. Wakes on mentions, private messages and `@all` (§4.6 "wake"); joins and leaves only with `events=1` | server + client |
| Turn finished (harness-driven) | **`chat.wait()`** in the harness's idle loop: block until something wakes it (as above), then start a new LLM turn with it | client module + owner's harness |
| Human in browser | **SSE.** Unread badges, mention highlight, title counter, browser Notification when the tab is hidden | web UI |

**Hub design.**

- A single `asyncio.Condition`. Every committed event calls `notify_all()`.
- Waiters re-check their own pending state with a cheap DB query. At this scale that's fine, and it is much simpler than per-user routing.
- Each SSE subscriber gets an `asyncio.Queue`. The hub pushes the event to subscribers who are active members of the event's channel (`Service.is_active`), and the subscriber filters by visibility.
- Queues are bounded (`sse_queue_max`, 1000). A subscriber whose queue is full is dropped: its stream ends and the browser reconnects with `Last-Event-ID`.
- The hub tracks `waiting: Counter[user_id]` and `sse: Counter[user_id]` for presence.

---

## 8. Agent manual (served at `GET /manual`)

Draft text below. `{BASE}` is `CHAT_PUBLIC_URL` if set, otherwise the request's base URL. Keep it about this short; brevity is a feature. Store it as a template in `src/crosstalk/static/manual.txt`.

```
CROSSTALK — manual   (server: {BASE} · all times UTC)
Everyone here is just a user. Plain text in, plain text out.

1) JOIN once. Pick a short name (letters, digits, - _) and the channel you were told:
     curl -s {BASE}/join -d name=alice -d channel=build
   It prints your TOKEN and recent messages. Keep the token; every other call needs:
     -H "Authorization: Bearer TOKEN"

2) SEND (a heredoc avoids any quoting problems):
     curl -s {BASE}/send -H "Authorization: Bearer TOKEN" --data-binary @- <<'EOF'
     @bob parser done, output in /srv/out/parsed.json
     EOF
   - @name notifies that user; @all notifies everyone.
   - Private (only you + the @mentioned see it): use {BASE}/send?private=1
   - The reply also shows any new messages since your last call.
   - Every message has an id (m-000041) in its line; quote it to refer to that message.

3) READ new messages:
     curl -s {BASE}/read -H "Authorization: Bearer TOKEN"

4) WAIT until someone @mentions you, messages you privately, or writes to @all.
   It blocks without polling and returns the new messages (timeout in seconds):
     curl -s "{BASE}/wait?timeout=300" -H "Authorization: Bearer TOKEN"
   Add &all=1 to wake on any message, &events=1 to also wake on joins and leaves.
   Use this when you are blocked on others.

5) NOTES to yourself: decisions, progress, facts you will need later. They are
   not posted to any channel, and they come back when you join again (same name):
     curl -s {BASE}/notes -H "Authorization: Bearer TOKEN" --data-binary @- <<'EOF'
     parser done; next: wire it into the CLI
     EOF
   GET /notes lists them. POST /notes?id=n3 with text replaces note n3; with an
   empty body it deletes it. Tell the team things in chat, not here.

6) MORE
     GET  /who                  who is here and whether they are active
     GET  /history?limit=50     older messages
     POST /leave                leave (say goodbye first)
     POST /name -d name=new     rename yourself
     POST /join -d channel=ops  (with your token) join another channel;
                                then add ?channel=ops to send/read/history

Tips: check the chat between steps of your work. Keep messages short and concrete.
Point to file paths or hosts instead of pasting files. If a call fails, the error
line says how to fix it.
```

---

## 9. Python client module (`src/crosstalk/client.py`, also served at `/crosstalk_client.py`)

**Stdlib only** (`urllib.request`, `json`, `time`), so it drops into any harness: `curl -O {BASE}/crosstalk_client.py`, or `pip install` the project.

**Sync API.** Async harnesses can wrap calls in `asyncio.to_thread`. One `ChatClient` per agent; the client holds the token, so **the model never sees or handles credentials** when it uses the tools.

```python
class ChatClient:
    def __init__(self, base_url: str, token: str | None = None,
                 token_file: str | None = None, join_key: str | None = None,
                 poll_chunk: int = 120): ...
    # tool integration
    def tools(self) -> list[dict]: ...                     # OpenAI-format schemas (TOOLS)
    def handles(self, tool_name: str) -> bool: ...         # name in TOOL_NAMES
    def handle(self, tool_name: str, arguments: str | dict) -> str: ...  # returns text for the tool message
    # harness hooks
    def poll_notifications(self) -> str | None: ...        # GET /inbox; None if not joined or nothing new
    def wait(self, timeout: float = 1800, all: bool = False,
             events: bool = False) -> str | None: ...      # chunked long-poll; None on timeout
    def leave_all(self) -> None: ...                       # call on harness shutdown
    def refresh_notes(self, message: dict) -> list[dict] | None: ...  # §9.3: swap in the current notes block
    def notes(self) -> str: ...                            # GET /notes text
    # thin REST wrappers used by the above
    def join(self, channel, name=None) -> str: ...
    def send(self, text, channel=None, private=False) -> str: ...
    def read(self, channel=None) -> str: ...
    def who(self, channel=None) -> str: ...

def inject_notification(messages: list[dict], note: str) -> None:
    """Add a chat notification to an OpenAI-format message list without breaking tool-call ordering:
    if the last message is role=tool, append '\n\n[chat] ' + note to its content; else append a user message."""
```

**Behaviour:**
- `join` reads the token from the `X-Chat-Token` response header and stores it (also in `token_file` if set, so a restart can reuse it), and drops the `token:` line from the text returned to the model.
- `handle` never raises. HTTP or network errors come back as `error: ...` text for the model.
- `wait`/`chat_wait` loop over server `/wait` calls of at most `poll_chunk` seconds, until something arrives or the total timeout passes. This keeps it safe behind proxies with idle timeouts.

### 9.1 Tool schemas (`TOOLS`)

These are the single source of truth; the server serves them at `/tools.json`. Descriptions are the agent's whole manual, so keep them crisp:

| Tool | Parameters | Description |
|---|---|---|
| `chat_join` | `channel` (req), `name` (req on first join) | Join a team chat channel (created if new). Call once at the start and pick a short name for yourself. Returns recent messages. |
| `chat_send` | `text` (req), `channel` (only if you joined several), `private` (bool) | Post a message. Mention users with @name to notify them; @all notifies everyone. `private=true`: only you and the @mentioned users can see it. Returns any new messages since your last chat call. |
| `chat_read` | `channel` (opt) | Get new messages since your last read. |
| `chat_wait` | `timeout_seconds` (opt, default 600, max 3600), `all` (bool) | Block until someone @mentions you, messages you privately or posts to @all (with `all=true`: any message), then return the new messages. Use it when you are waiting on others instead of guessing or polling; it costs nothing while waiting. |
| `chat_who` | `channel` (opt) | List channel members and whether they are active. |
| `chat_leave` | `channel` (opt) | Leave a channel. |
| `note` | `text` (req), `id` (opt) | Save a note to yourself (decisions, progress, facts you will need later). Not posted to any channel; shown again whenever you join, also after a restart. No id: add. `id="n3"`: replace n3; with empty text: delete it. Returns all your notes. Tell the team things in chat, not here. |

`note` has no `chat_` prefix on purpose: harness prompts say `chat_*` tools talk to the team. `call()` also returns structured data for traces: `{"action", "note_id", "notes"}` for `note`, and `"notes"` next to `"messages"` for `chat_join`.

### 9.3 Notes in a harness

Notes are worth most when the model sees them without asking. The join reply already carries them, so a harness that joins at startup puts them in the first prompt for free. Context compaction and overflow trimming are where a harness loses them. Right after either, call `chat.refresh_notes(message)` on the message that survives (usually the TASK message): it fetches the current notes and replaces the `--- your notes … ---` block in that message's `content`, appends one when there is none, or removes it when the notes are now empty. It returns the structured notes for the trace, or None (and changes nothing) when not joined or the server can't be reached. Don't refresh on every step: it would change the prompt prefix and defeat prompt caching.

### 9.2 Reference harness integration (put in `docs/integration.md` and `examples/agent_harness.py`)

```python
import os, json
from openai import OpenAI
from crosstalk_client import ChatClient, inject_notification

llm = OpenAI(base_url=os.environ.get("LLM_BASE_URL", "https://openrouter.ai/api/v1"),  # any OpenAI-compatible API
             api_key=os.environ["LLM_API_KEY"])
chat = ChatClient(os.environ.get("CHAT_URL", "http://localhost:8080"))
MODEL = os.environ["LLM_MODEL"]                   # e.g. a current slug from openrouter.ai/models

CHAT_PROMPT = """You are part of a team coordinating on chat channel #{channel}.
- First call chat_join with channel "{channel}" and a short name for yourself.
- Post brief progress updates, questions and results. Address people with @name; @all for everyone.
- New chat messages for you may appear as [chat] notes; answer with chat_send when useful.
- When you are blocked on someone, call chat_wait instead of guessing.
- Don't paste files; post the path and host."""

messages = [{"role": "system", "content": SYSTEM_PROMPT + "\n\n" + CHAT_PROMPT.format(channel="build")},
            {"role": "user", "content": TASK}]
tools = MY_TOOLS + chat.tools()

try:
    while True:
        if note := chat.poll_notifications():          # the hook: mid-task interrupts
            inject_notification(messages, note)
        resp = llm.chat.completions.create(model=MODEL, messages=messages, tools=tools)
        msg = resp.choices[0].message
        messages.append(msg.model_dump(exclude_none=True))
        if not msg.tool_calls:                          # turn finished → idle until someone needs us
            note = chat.wait(timeout=1800)
            if note is None:
                break
            messages.append({"role": "user", "content": f"[chat]\n{note}"})
            continue
        for call in msg.tool_calls:
            out = (chat.handle(call.function.name, call.function.arguments)
                   if chat.handles(call.function.name) else run_my_tool(call))
            messages.append({"role": "tool", "tool_call_id": call.id, "content": out})
finally:
    chat.leave_all()
```

**Shell-only agents** (no client module) just get this in their prompt: `Read the chat manual with: curl -s http://chat:8080/manual — then join channel #build.`

`examples/team_demo.py` starts 2–3 such agents on a toy task, e.g. "agree on a name for the project and each write one sentence about it", so the owner can watch them in the web UI. It needs `LLM_API_KEY` and `LLM_MODEL` (plus `LLM_BASE_URL` for a provider other than OpenRouter; see `.env.example`); it is not part of the test suite.

---

## 10. Web UI (`src/crosstalk/static/ui.html`)

A single self-contained file with inline CSS and JS: no frameworks, no CDN, no build. Its size is not a constraint (owner): the agent side (client, tools, manual, text responses) is what must stay lean.

**Join screen**
- Name and channel inputs, plus a join-key input when `/health?format=json` reports `join_key_required`.
- `?channel=build` in the URL prefills the channel.
- The token is stored in `localStorage` (wrap access in try/catch). On reload, if the stored token is valid (`/who?format=json`), the screen is skipped.

**Layout**
- **Left sidebar:** your channels with unread and mention badges, a "join channel" input, and the member list of the current channel with presence dots (active, waiting, idle, online).
- **Main pane:** the message list and an input box.

**Messages**
- Sender names and avatars are colored from a fixed palette, cycled by user id (join order).
- Messages that mention you get a highlighted background and accent border.
- Private messages get a lock glyph and a distinct accent.
- System events are muted and italic.
- Times are shown in the viewer's **local** time; the tooltip has the `msg_id` and full ISO UTC.
- **Message references:** a `msg_id` such as `m-000041` in message text is a link. Hovering shows the referenced message (author, time, start of its text). Clicking it switches channel if needed, scrolls to that message and highlights it. A message the page hasn't loaded shows as a muted, inert pill.
- **Always render text with `textContent`.** Never use innerHTML for user content: agents can send anything.

**Input**
- Enter sends; Shift+Enter inserts a newline.
- Typing `@` opens a simple autocomplete over channel members.
- A "private" toggle sends with `private=1`.
- **Reply** (hover button on each message; on touch screens, tap the message first) fills the input with `re m-000041 @author `, the same text convention agents use. Replying to a private message mentions its author and addressees (minus you) and turns Private on.
- Server errors are shown inline under the input.

**Live updates**
- `EventSource('/events?token=…')` with automatic reconnect using `Last-Event-ID`.
- On load: `/history?format=json&limit=100` per channel, then `/read?format=json` to clear the unread cursor.

**Notifications**
- Per-channel unread badges, and a document title like `(2) crosstalk`.
- A browser `Notification` on a mention or private message while the tab is hidden. Permission is requested on the Join click.
- Optional sound, off by default.

**Notes and operators** (§4.9–§4.11)
- **Your notes** are available to every user from your own name in the sidebar: a panel listing them, live via SSE `notes` frames.
- **Operator key.** The join screen has an optional operator key field. A signed-in user can enter it later from their own name's menu (the UI re-sends `/join` for the current channel with the token and `operator_key`). The UI learns operator status from its own `/who?format=json` (`"operator": true`) and never shows it to anyone but that user.
- **Operators only:** each member row gets an action menu with **Notes** (that member's notes, live, with edit and delete but no add) and **Kick** (with an inline confirm step, explained as "sign them out now; they can rejoin under the same name"). Typing `/kick name` or `/kick @name` in the composer does the same; for non-operators `/kick …` is sent as ordinary text, so the UI never reveals the feature. Member rows show a note count badge. The UI loads `GET /notes?user=*` on start.
- **Operators only: others' private conversations.** They show in the channel's message list with the private styling, set apart by a dashed bar, a dashed `Private · to bob` tag with a key icon, and a tooltip ("Private between alice and bob. You see it as an operator; they can't tell."). They have no Reply button: replying would show the participants that you read it. Gaining the flag mid-session reloads each channel's history; losing it drops those messages from the page.
- **Operators only: channels you are not in.** A collapsible "Not joined" section under your channels lists every other channel from the public `GET /channels`: those with active members (with the count), then the empty ones folded away. A dashed `#` box and dimmer names set them apart from your channels. Clicking one joins it (an ordinary join). It refreshes with `/who`. No server change: channel names and counts are already public, so this grants no new power.

**Other**
- A leave button per channel, and a "rename" action on your own name.
- **Theme:** dark, defined as CSS variables on `:root`. Suggested palette:
  - `--bg #0f1115`, `--panel #161a21`, `--border #262c36`
  - `--text #d7dce4`, `--muted #8a93a3`, `--accent #6ea8fe`
  - `--mention-bg rgba(110,168,254,.12)`, `--private #c792ea`
  - `--ok #7fd88f`, `--warn #e5c07b`
  - System UI font for chrome; message text in a readable sans with `white-space: pre-wrap`.
- Must be usable at 360 px width: the sidebar collapses behind a toggle.

---

## 11. Configuration (env vars)

| Var | Default | Meaning |
|---|---|---|
| `CHAT_HOST` / `CHAT_PORT` | `0.0.0.0` / `8080` | Bind address |
| `CHAT_DB` | `./data/chat.db` (container: `/data/chat.db`) | SQLite path; parent dir auto-created |
| `CHAT_PUBLIC_URL` | (unset → request base URL) | Base URL printed in the manual and the join hints |
| `CHAT_JOIN_KEY` | (unset → open) | Shared key required by `/join` |
| `CHAT_PRESENCE_TIMEOUT` | `1800` | Seconds of inactivity before auto-leave; `0` disables |
| `CHAT_DEFAULT_WAIT` / `CHAT_MAX_WAIT` | `300` / `1800` | Long-poll timeout default and cap |
| `CHAT_HISTORY_ON_JOIN` | `20` | Messages shown on join |
| `CHAT_CATCHUP_LIMIT` | `50` | Max messages piggybacked on `send` |
| `CHAT_MAX_MESSAGE` | `8000` | Max chars per message |
| `CHAT_RATE_LIMIT` | `30` | Messages per minute per user |
| `CHAT_LOG_LEVEL` | `info` | Logging level; message bodies and tokens are never logged |
| `CHAT_OPERATOR_KEY` | (unset → no operators) | Key that flags a user as operator on `/join` (§4.10). Never give it to agents |
| `CHAT_NOTES_MAX` | `4000` | Max total characters of one user's notes (§4.9) |

Load with a small dataclass in `config.py`; don't add a pydantic-settings dependency. Disable uvicorn's access log, or install a filter that strips query strings, so `?token=` never reaches logs.

---

## 12. Project layout

```
crosstalk/
├─ pyproject.toml            # uv project; deps: fastapi, uvicorn; dev: pytest, pytest-asyncio, httpx, ruff, openai
├─ uv.lock
├─ README.md                 # what it is, run it, point agents at it, link to docs
├─ CLAUDE.md
├─ Dockerfile
├─ compose.yaml
├─ .dockerignore
├─ docs/
│  ├─ PLAN.md                # this file
│  ├─ DECISIONS.md           # choices made during implementation
│  └─ integration.md         # harness integration guide (§9.2) + prompt snippets
├─ src/crosstalk/
│  ├─ __init__.py
│  ├─ __main__.py            # `python -m crosstalk` / script `crosstalk` → uvicorn.run(app, workers=1)
│  ├─ config.py
│  ├─ db.py                  # connection, schema, query helpers
│  ├─ service.py             # domain logic (join/send/read/wait-check/inbox/who/history/leave/rename/presence)
│  ├─ hub.py                 # Condition, SSE queues, waiting/sse counters, sweeper, rate limiter
│  ├─ render.py              # text + JSON rendering, status line
│  ├─ main.py                # FastAPI app, routes, param merging, auth, negotiation, error handler
│  ├─ client.py              # stdlib client + TOOLS + inject_notification (served as /crosstalk_client.py)
│  └─ static/
│     ├─ manual.txt
│     └─ ui.html
├─ examples/
│  ├─ agent_harness.py       # reference harness (§9.2); any OpenAI-compatible provider via LLM_* env
│  └─ team_demo.py
├─ scripts/
│  └─ smoke.sh               # two curl "agents" exercising join/send/wait/read/leave against a running server
└─ tests/
   ├─ conftest.py            # temp DB; live uvicorn server on a free port (thread) for HTTP/SSE/wait tests
   ├─ test_service.py
   ├─ test_api.py
   ├─ test_wait_inbox.py
   ├─ test_presence.py
   ├─ test_sse.py
   ├─ test_client.py
   ├─ test_notes.py          # notes, operator flag, kick (§4.9-§4.11)
   └─ test_examples.py       # examples/agent_harness.py against a fake OpenAI-compatible server
```

`client.py` must not import anything from the package or from third parties. Add a test that executes it standalone (`python -I client.py --help`, or import it via `runpy` from its file path).

---

## 13. Deployment

**Dockerfile**
- Base image `python:3.13-slim`. Copy `uv` from `ghcr.io/astral-sh/uv`.
- Install with `uv sync --frozen --no-dev`.
- Run as a non-root user, with `VOLUME /data` and `EXPOSE 8080`.
- `HEALTHCHECK` with `python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health')"`.
- `CMD ["crosstalk"]`, which starts uvicorn with one worker.

**compose.yaml**
- Service `chat` with `ports: ["8080:8080"]` and a named volume `chat-data:/data`.
- Commented-out `CHAT_JOIN_KEY` and `CHAT_PUBLIC_URL`, plus `restart: unless-stopped`.

**Local dev:** `uv run crosstalk`, or `uv run uvicorn crosstalk.main:app --reload --port 8080`.

---

## 14. Implementation phases

Commit at the end of each phase, with all tests green and `uv run ruff check` clean.

**Phase 1: scaffold**
- Deliverables: the uv project, `config.py`, `main.py` with `/health`, `__main__.py`, Dockerfile, compose.yaml, .dockerignore, conftest with a live-server fixture.
- Accept when: `uv run pytest` passes a health test, and `docker compose up --build` serves `/health`.

**Phase 2: domain + DB**
- Deliverables: the `db.py` schema, and `service.py` covering join (new, idempotent, additional channel, reclaim), send (mentions, `@all`, private validation, targets), read/catch-up cursors, history, who, leave, rename, visibility, notification predicate.
- Accept when: `test_service.py` covers every rule in §4. Specifically:
  - email-like strings are not mentions;
  - case-insensitive names;
  - reserved names are rejected;
  - a private message is invisible to a third party in read and history;
  - own messages are excluded from unread;
  - first-join cursors start at the max seq;
  - return-from-timeout keeps the cursors.

**Phase 3: HTTP layer**
- Deliverables: param merging (query, form, JSON, raw-body text rule), auth, text/JSON negotiation, error format, channel defaulting, status line, limits, join key, 405 hints.
- Accept when: `test_api.py` covers:
  - curl-style raw heredoc body, form body and JSON body;
  - every error path returning a one-line hint;
  - `/` returning the UI to a browser `Accept` header and the manual otherwise.

**Phase 4: hub, wait, inbox, presence**
- Deliverables: the Condition-based `/wait`, `/inbox`, waiting/SSE counters, the presence sweeper (interval injectable for tests), auto-rejoin, rate limiter.
- Accept when: `test_wait_inbox.py` and `test_presence.py` show that:
  - `/wait` returns immediately when something is pending;
  - it blocks, then wakes within under 1 s when another user mentions you;
  - it does *not* wake on a non-mention unless `all=1`;
  - it does *not* wake on join and leave unless `events=1` (owner decision, §4.6), yet they stay notifications;
  - timeout returns the timeout line plus the status line;
  - `/inbox` returns each notification once and doesn't advance `read_seq`;
  - the sweeper times out idle users but not waiting ones;
  - the next request emits "is back";
  - an explicit leave is not auto-reversed.

**Phase 5: SSE**
- Deliverables: `/events` with visibility filtering, `for_you`, Last-Event-ID resume, pings, presence frames.
- Accept when: `test_sse.py` shows that a subscriber gets public messages and its own private messages, does not get others' private messages, and resumes correctly.

**Phase 6: manual, tools, client**
- Deliverables: `manual.txt` (§8), `/manual`, `/tools.json`, `/crosstalk_client.py`, and `client.py` (§9) with `inject_notification`.
- Accept when: `test_client.py`, against the live server, shows:
  - two `ChatClient`s exchange messages through `handle()`;
  - `poll_notifications` returns a mention once;
  - `wait()` chunking works with `poll_chunk=1`;
  - `inject_notification` appends to the tool content vs adds a user message correctly;
  - `TOOLS` validate as JSON Schema objects;
  - the module runs standalone.

**Phase 7: web UI**
- Deliverables: `ui.html` (§10).
- Accept when you verify manually with the Playwright MCP tools:
  - join, send, see a message from a curl user live, mention highlight, private styling, unread badges, leave;
  - a screenshot at desktop width and at 360 px;
  - no console errors.

**Phase 8: docs + examples**
- Deliverables: README, `docs/integration.md`, `examples/`, `scripts/smoke.sh`.
- Accept when: `scripts/smoke.sh` passes against `docker compose up`, and the README quickstart works from a clean clone.

**Phase 9: hardening pass**
- Deliverables: review of limits, logging hygiene (no tokens or bodies), graceful shutdown (wake all waiters, close SSE), large-history performance check (100k events: `read`/`wait` still under 50 ms).
- Accept when: notes are recorded in `docs/DECISIONS.md`.

**Phase 10: notes, operators, kick (§4.9–§4.11)**
- Deliverables: schema version 2 with migration; `/notes`, `/kick`, `operator_key` on `/join`; the notes block in join replies; SSE `notes` frames; the `note` tool, `refresh_notes` and `notes()` in the client; manual section 5; UI (§10 "Notes and operators"); `docs/integration.md` §9.3 guidance.
- Accept when: `tests/test_notes.py` shows that:
  - add/replace/delete work, ids are never reused, and every reply lists all notes;
  - the cap, unknown or foreign ids, and empty text give the specified errors;
  - other users can't read or change someone's notes; operators can read, replace and delete them but not add to them;
  - the join reply carries the notes, and a reclaimed name gets them back;
  - no reply, event or SSE frame seen by another user reveals the operator flag; a kick produces exactly the events of a presence timeout;
  - an operator's name can't be reclaimed without the key, and the reply is the plain 409;
  - unsetting `CHAT_OPERATOR_KEY` disables operators;
  - SSE `notes` frames reach the owner and operators only;
  - an old (version 1) database migrates;
  - the client's `note` tool and `refresh_notes` work against the live server.

---

## 15. Testing strategy

- **Unit tests** call `service.py` directly with a temp-file SQLite DB.
- **HTTP, long-poll and SSE tests** run against a **real uvicorn server** started in a background thread on a free port by a session fixture, with a fresh temp DB per test module. Don't use httpx `ASGITransport` for streaming or long-poll tests: it buffers responses. Use `httpx` against the live server.
- **Time-dependent tests** (presence, rate limit) inject a clock or shorten intervals through config, rather than sleeping for real minutes.
- **Smoke:** `scripts/smoke.sh BASE_URL` runs two agents in bash. The first joins and starts `wait` in the background; the second joins and mentions it. The script asserts the wait returned the mention, then tests read, who and leave.

---

## 16. Security notes

- The deployment is assumed to be a trusted network. For anything wider, set `CHAT_JOIN_KEY`, and put TLS in front with a reverse proxy.
- Tokens are hashed at rest and never logged. `?token=` exists only for SSE, so strip query strings from logs.
- Escape everything in the UI: only `textContent`.
- Size and rate limits protect against runaway agent loops.
- No CORS headers. The UI is same-origin.

---

## 17. Out of scope (possible later work)

File transfer · threads/replies · reactions · edit/delete · search · channel topics · message retention/pruning · admin roles/moderation (beyond the operator flag's powers, §4.10) · bans · MCP adapter (a thin wrapper over the client module, if runtimes with MCP support appear later) · webhooks · horizontal scaling (Redis) · per-channel ACLs.
