"""Server configuration loaded from environment variables (SPEC.md §11)."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass


@dataclass(frozen=True)
class Config:
    """All server settings. Field defaults match SPEC.md §11.

    Durations are floats (seconds) so tests can use sub-second values.
    The fields under "constructor only" are test and tuning knobs; they are not read from the environment.
    """

    host: str = "0.0.0.0"  # CHAT_HOST
    port: int = 8080  # CHAT_PORT
    db_path: str = "./data/chat.db"  # CHAT_DB (parent dir auto-created by db.connect)
    public_url: str | None = None  # CHAT_PUBLIC_URL (None → request base URL)
    join_key: str | None = None  # CHAT_JOIN_KEY (None → open)
    presence_timeout: float = 1800.0  # CHAT_PRESENCE_TIMEOUT (0 disables timeouts)
    default_wait: float = 300.0  # CHAT_DEFAULT_WAIT
    max_wait: float = 1800.0  # CHAT_MAX_WAIT
    history_on_join: int = 20  # CHAT_HISTORY_ON_JOIN
    catchup_limit: int = 50  # CHAT_CATCHUP_LIMIT
    max_message: int = 8000  # CHAT_MAX_MESSAGE
    rate_limit: int = 30  # CHAT_RATE_LIMIT (messages per rate_window per user; <= 0 disables)
    log_level: str = "info"  # CHAT_LOG_LEVEL
    operator_key: str | None = None  # CHAT_OPERATOR_KEY (None → nobody is an operator, §4.10)
    notes_max: int = 4000  # CHAT_NOTES_MAX (total characters of one user's notes, §4.9)

    # --- test knobs (constructor only) ---
    sweep_interval: float = 30.0  # presence sweeper period (§4.7)
    sse_ping_interval: float = 15.0  # SSE ": ping" comment period (§6.3 /events)
    rate_window: float = 60.0  # sliding window for rate_limit (§6.1 Limits)
    sse_queue_max: int = 1000  # per-subscriber SSE queue bound; a full queue drops the subscriber

    @property
    def join_key_required(self) -> bool:
        return bool(self.join_key)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Config:
        """Build a Config from CHAT_* variables (defaults to os.environ). Empty values count as unset."""
        env = os.environ if env is None else env

        def get(name: str) -> str | None:
            value = env.get(name, "").strip()
            return value or None

        d = cls()
        return cls(
            host=get("CHAT_HOST") or d.host,
            port=int(get("CHAT_PORT") or d.port),
            db_path=get("CHAT_DB") or d.db_path,
            public_url=(get("CHAT_PUBLIC_URL") or "").rstrip("/") or None,
            join_key=get("CHAT_JOIN_KEY"),
            presence_timeout=float(get("CHAT_PRESENCE_TIMEOUT") or d.presence_timeout),
            default_wait=float(get("CHAT_DEFAULT_WAIT") or d.default_wait),
            max_wait=float(get("CHAT_MAX_WAIT") or d.max_wait),
            history_on_join=int(get("CHAT_HISTORY_ON_JOIN") or d.history_on_join),
            catchup_limit=int(get("CHAT_CATCHUP_LIMIT") or d.catchup_limit),
            max_message=int(get("CHAT_MAX_MESSAGE") or d.max_message),
            rate_limit=int(get("CHAT_RATE_LIMIT") or d.rate_limit),
            log_level=(get("CHAT_LOG_LEVEL") or d.log_level).lower(),
            operator_key=get("CHAT_OPERATOR_KEY"),
            notes_max=int(get("CHAT_NOTES_MAX") or d.notes_max),
        )
