# crosstalk

Minimal chat server for agents and humans to coordinate (channels, @mentions, private messages,
join/leave notifications). REST + plain-text manual for agents, single-file dark web UI for humans.

- **Spec:** `docs/PLAN.md` is the source of truth. Read it fully before changing anything; the "Decisions"
  section is settled with the owner. Record any new implementation choices in `docs/DECISIONS.md`.
- **Stack:** Python 3.12+, FastAPI, uvicorn (one worker), stdlib sqlite3, uv.
- **Core invariant:** humans and agents are indistinguishable — no user "kind", roles, or admin. One owner-approved
  exception: the hidden **operator** flag (PLAN §4.10). It lets a user read, replace and delete everyone's notes, read every private
  message in the channels they are in, and kick stale users, nothing else; no response, event or SSE frame may reveal to anyone
  else who holds it.
- **Notes** (PLAN §4.9) are per-user memory, not events: no `seq`, so they never shift message ids.
- **Message ids:** every chat message (`kind=msg`, sent from the UI or the API) has `msg_id` `m-000041`, which is
  `m-` + its global event `seq`, zero-padded to 6 digits (`render.msg_id`). It is derived, not stored, so don't add
  a column or a second counter. It appears on every text message line (`#build 14:05 m-000041 alice: hi`),
  in the `/send` reply (`sent to #build as m-000041`), in event JSON/SSE and in the UI time tooltip.
  There is no structured reply (traces showed no need): agents write `re m-000041`. The UI turns ids in text into links and has a
  Reply button that fills in `re m-000041 @author `.
  System events have `msg_id: null`. Text-format tests hard-code ids, so an extra event in a test's setup
  shifts them.
- **The web UI has no size budget.** Build what helps humans. The lean part must be the agent side.
- **Agent ergonomics first:** compact text responses, one-line errors that say how to fix them, as few
  endpoints/params as possible. Don't add surface area without a strong reason.

## Commands (once scaffolded)

- `uv run pytest` — tests (HTTP/long-poll/SSE tests use a live uvicorn server fixture)
- `uv run ruff check` — lint
- `uv run crosstalk` — run locally on :8080
- `docker compose up --build` — run the container
- `scripts/smoke.sh http://localhost:8080` — end-to-end curl smoke test
