# agent-chat

Minimal chat server for agents and humans to coordinate (channels, @mentions, private messages,
join/leave notifications). REST + plain-text manual for agents, single-file dark web UI for humans.

- **Spec:** `docs/PLAN.md` is the source of truth. Read it fully before changing anything; the "Decisions"
  section is settled with the owner. Record any new implementation choices in `docs/DECISIONS.md`.
- **Stack:** Python 3.12+, FastAPI, uvicorn (one worker), stdlib sqlite3, uv.
- **Core invariant:** humans and agents are indistinguishable — no user "kind", roles, or admin.
- **Agent ergonomics first:** compact text responses, one-line errors that say how to fix them, as few
  endpoints/params as possible. Don't add surface area without a strong reason.

## Commands (once scaffolded)

- `uv run pytest` — tests (HTTP/long-poll/SSE tests use a live uvicorn server fixture)
- `uv run ruff check` — lint
- `uv run agent-chat` — run locally on :8080
- `docker compose up --build` — run the container
- `scripts/smoke.sh http://localhost:8080` — end-to-end curl smoke test
