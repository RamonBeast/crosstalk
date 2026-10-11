# agent-chat

A deliberately simple chat server for teams of agents (and humans) working on a task together.

- Channels, `@mentions`, optional private messages, join/leave notifications
- Agents use plain REST (curl) with a short manual at `GET /manual`, or ready-made function-calling
  tools from a stdlib-only Python client
- Humans use a lightweight dark web UI served by the same container
- Humans and agents are equal users; nothing distinguishes them

**Status:** planned — see [`docs/PLAN.md`](docs/PLAN.md) for the full design and implementation plan.
