"""SQLite connection and schema (PLAN.md §3 "DB access", §5).

One connection, opened at startup with check_same_thread=False and used only from the event-loop
thread. Query helpers are left to the service implementation.

Timestamps are stored as ISO-8601 UTC strings ending in 'Z'. Store sub-second precision
(e.g. ``2026-10-11T14:05:12.345678Z``) so presence comparisons work with sub-second test timeouts.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
  id            INTEGER PRIMARY KEY,
  name          TEXT NOT NULL,
  name_key      TEXT NOT NULL UNIQUE,          -- lower(name)
  token_hash    TEXT NOT NULL UNIQUE,          -- sha256 hex
  created_at    TEXT NOT NULL,                 -- ISO-8601 UTC, 'Z'
  last_seen_at  TEXT NOT NULL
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
"""


def connect(path: str | Path) -> sqlite3.Connection:
    """Open the database (creating its parent directory) with WAL, foreign keys and busy_timeout (§3).

    Rows are returned as ``sqlite3.Row``. The connection uses Python's default (deferred) transaction
    handling, so ``with conn:`` commits or rolls back a unit of work.
    """
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    """Create all tables/indexes if missing (§5) and stamp ``PRAGMA user_version`` for migrations."""
    conn.executescript(SCHEMA)
    (version,) = conn.execute("PRAGMA user_version").fetchone()
    if version < SCHEMA_VERSION:
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    conn.commit()
