"""``python -m agent_chat`` / ``agent-chat``: run the server with one uvicorn worker (PLAN.md §3, §13)."""

from __future__ import annotations

import uvicorn

from .config import Config
from .main import create_app


def main() -> None:
    config = Config.from_env()
    uvicorn.run(
        create_app(config),
        host=config.host,
        port=config.port,
        workers=1,
        log_level=config.log_level,
        access_log=False,  # §11: query strings (?token=) must never reach logs
        timeout_graceful_shutdown=3,  # else open SSE streams and /wait long-polls block Ctrl-C forever
    )


if __name__ == "__main__":
    main()
