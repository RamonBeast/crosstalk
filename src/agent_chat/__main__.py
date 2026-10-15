"""``python -m agent_chat`` / ``agent-chat``: run the server with one uvicorn worker (PLAN.md §3, §13)."""

from __future__ import annotations

import signal
import sys

import uvicorn

from .config import Config
from .main import create_app


def main() -> None:
    config = Config.from_env()
    server = uvicorn.Server(
        uvicorn.Config(
            create_app(config),
            host=config.host,
            port=config.port,
            workers=1,
            log_level=config.log_level,
            access_log=False,  # §11: query strings (?token=) must never reach logs
            timeout_graceful_shutdown=3,  # else open SSE streams and /wait long-polls block Ctrl-C forever
        )
    )
    # uvicorn handles only SIGINT/SIGTERM. Closing the terminal (or an SSH drop) sends SIGHUP, which would
    # kill the process before the lifespan shutdown closes the DB, leaving recent writes only in
    # chat.db-wal. Shut down gracefully on it too.
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, server.handle_exit)
    server.run()
    if not server.started:
        sys.exit(3)  # uvicorn's STARTUP_FAILURE, as uvicorn.run does


if __name__ == "__main__":
    main()
