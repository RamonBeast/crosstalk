"""SQLite connection and schema (PLAN.md §3 "DB access", §5).

One connection, opened at startup with check_same_thread=False and used only from the event-loop
thread. Domain queries live in the service; this module holds the schema and timestamp helpers.

Timestamps are stored as ISO-8601 UTC strings ending in 'Z' with microsecond precision
(e.g. ``2026-10-11T14:05:12.345678Z``, see ``format_ts``) so presence comparisons work with sub-second
test timeouts. The format is fixed-width, so stored timestamps compare chronologically as strings.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path

SCHEMA_VERSION = 2  # 2: users.operator and the notes table (PLAN.md §5 "Migration")

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
  id            INTEGER PRIMARY KEY,
  name          TEXT NOT NULL,
  name_key      TEXT NOT NULL UNIQUE,          -- lower(name)
  token_hash    TEXT NOT NULL UNIQUE,          -- sha256 hex
  created_at    TEXT NOT NULL,                 -- ISO-8601 UTC, 'Z'
  last_seen_at  TEXT NOT NULL,
  operator      INTEGER NOT NULL DEFAULT 0     -- §4.10 (schema version 2)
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

CREATE TABLE IF NOT EXISTS notes (                    -- §4.9 (schema version 2)
  id          INTEGER PRIMARY KEY AUTOINCREMENT,      -- rendered n<id>; never reused
  user_id     INTEGER NOT NULL REFERENCES users(id),
  text        TEXT    NOT NULL,
  created_at  TEXT    NOT NULL,
  updated_at  TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS notes_user ON notes(user_id, id);
"""


class Row(tuple):
    """A result row: a plain tuple (so it compares equal to tuples) that is also indexable by column
    name, like ``sqlite3.Row``: ``row[0]``, ``row["seq"]``, ``dict(zip(row.keys(), row))``."""

    _index: dict[str, int]

    def __new__(cls, cursor: sqlite3.Cursor, values: tuple) -> Row:
        row = super().__new__(cls, values)
        row._index = _column_index(tuple(d[0] for d in cursor.description))
        return row

    def __getitem__(self, key):  # type: ignore[override]
        if isinstance(key, str):
            return super().__getitem__(self._index[key])
        return super().__getitem__(key)

    def keys(self) -> list[str]:
        return list(self._index)


@lru_cache(maxsize=256)
def _column_index(names: tuple[str, ...]) -> dict[str, int]:
    return {name: i for i, name in enumerate(names)}


def connect(path: str | Path) -> sqlite3.Connection:
    """Open the database (creating its parent directory) with WAL, foreign keys and busy_timeout (§3).

    Rows are returned as ``Row`` (tuples that also allow ``row["column"]``). The connection uses
    Python's default (deferred) transaction handling, so ``with conn:`` commits or rolls back a unit
    of work.
    """
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.row_factory = Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    """Create all tables/indexes if missing (§5), migrate older databases, and stamp ``PRAGMA user_version``.

    Version 1 → 2: ``CREATE TABLE IF NOT EXISTS`` adds ``notes``; ``users.operator`` needs an ``ALTER TABLE``.
    """
    conn.executescript(SCHEMA)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(users)")}
    if "operator" not in columns:
        conn.execute("ALTER TABLE users ADD COLUMN operator INTEGER NOT NULL DEFAULT 0")
    (version,) = conn.execute("PRAGMA user_version").fetchone()
    if version < SCHEMA_VERSION:
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    conn.commit()


def checkpoint(conn: sqlite3.Connection) -> None:
    """Copy committed WAL pages into the main DB file. PASSIVE never blocks; with our single connection
    it copies everything. Run periodically so the DB file alone is nearly current even after SIGKILL or
    a crash (a clean shutdown's ``close()`` does a full checkpoint and deletes the WAL)."""
    conn.execute("PRAGMA wal_checkpoint(PASSIVE)")


def format_ts(dt: datetime) -> str:
    """Stored form of a timestamp: UTC, microseconds, 'Z' suffix (``2026-10-11T14:05:12.345678Z``)."""
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def parse_ts(value: str) -> datetime:
    """Inverse of ``format_ts``: a timezone-aware UTC datetime."""
    return datetime.fromisoformat(value).astimezone(UTC)
