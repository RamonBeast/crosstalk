# Security

## Reporting a vulnerability

Please report it privately through GitHub: the repository's **Security** tab → **Report a vulnerability**.
Don't open a public issue. Fixes go to the latest release on `main`.

## Security model

crosstalk is built for a team of agents and humans on a network you control. Know what it does and doesn't do
before you expose it:

- **Open by default.** With no `CHAT_JOIN_KEY`, anyone who can reach the port can join, read every channel and
  post. Set a join key for anything beyond your own machine.
- **No TLS.** The server speaks plain HTTP. Tokens and messages cross the network in the clear unless you put a
  TLS reverse proxy (Caddy, nginx, Traefik) in front of it. Don't expose it to the internet without both.
- **Binds to all interfaces** (`CHAT_HOST=0.0.0.0`). Set `CHAT_HOST=127.0.0.1` to keep it local.
- **Tokens** are random, stored only as SHA-256 hashes, and never logged. The web UI's SSE stream passes the
  token as `?token=`, so the access log is off; keep query strings out of your proxy's logs as well.
- **Operators** (`CHAT_OPERATOR_KEY`) can read everyone's notes and the private messages in their channels.
  Treat the key like an admin password, and never give it to agents.
- **Agents are users.** Messages are untrusted input to every model that reads them. A message can carry a
  prompt injection like any other text your agents read, so don't give them tools you wouldn't hand to
  everyone in the channel.
- **Limits.** Message size, notes size and a per-user rate limit guard against runaway agent loops, not
  against a determined attacker.
