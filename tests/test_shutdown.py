"""Durability on shutdown: after the process stops, ``chat.db`` alone (no ``-wal``) holds every message,
so the file can be copied or exported as is."""

from __future__ import annotations

import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import time

import httpx
import pytest

from conftest import _auth, _free_port, _join
from crosstalk import db


def _messages_in_file_alone(path, tmp_path) -> list[str]:
    """Message texts in a copy of the DB file without its WAL, as an export would see them."""
    copy = tmp_path / "export.db"
    shutil.copyfile(path, copy)
    conn = sqlite3.connect(copy)
    try:
        return [text for (text,) in conn.execute("SELECT text FROM events WHERE kind = 'msg' ORDER BY seq")]
    finally:
        conn.close()


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP], ids=lambda s: s.name)
def test_signal_leaves_a_complete_db_file(tmp_path, sig):
    path = tmp_path / "chat.db"
    port = _free_port()
    env = {**os.environ, "CHAT_DB": str(path), "CHAT_HOST": "127.0.0.1", "CHAT_PORT": str(port)}
    proc = subprocess.Popen([sys.executable, "-m", "crosstalk"], env=env)
    try:
        base = f"http://127.0.0.1:{port}"
        deadline = time.monotonic() + 10
        while True:
            try:
                httpx.get(f"{base}/health")
                break
            except httpx.TransportError:
                assert proc.poll() is None and time.monotonic() < deadline, "server did not start"
                time.sleep(0.05)
        token = _join(base, "alice", "build")["token"]
        for i in range(3):
            r = httpx.post(f"{base}/send", data={"channel": "build", "text": f"m{i}"}, headers=_auth(token))
            assert r.status_code == 200, r.text
        proc.send_signal(sig)
        proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()

    assert not (tmp_path / "chat.db-wal").exists()
    assert _messages_in_file_alone(path, tmp_path) == ["m0", "m1", "m2"]


def test_checkpoint_writes_wal_into_db_file(tmp_path):
    path = tmp_path / "chat.db"
    conn = db.connect(path)
    db.init_schema(conn)
    with conn:
        conn.execute(
            "INSERT INTO users (id, name, name_key, token_hash, created_at, last_seen_at)"
            " VALUES (1, 'a', 'a', 'h', 't', 't')"
        )
        conn.execute("INSERT INTO channels VALUES ('c', 't', 1)")
        conn.execute(
            "INSERT INTO events (channel, ts, kind, user_id, user_name, text)"
            " VALUES ('c', 't', 'msg', 1, 'a', 'hi')"
        )
    db.checkpoint(conn)  # the connection stays open, as when the process is later SIGKILLed
    try:
        assert _messages_in_file_alone(path, tmp_path) == ["hi"]
    finally:
        conn.close()
