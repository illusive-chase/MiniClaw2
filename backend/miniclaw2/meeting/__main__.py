"""Entry point: ``python -m miniclaw2.meeting``."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .config import MeetingConfig
from .local_config import load_meeting_local
from .server.app import create_meeting_app


def _store_root() -> Path:
    import os

    home = os.environ.get("MINICLAW_HOME")
    if home:
        return Path(home).expanduser().resolve()
    return Path.home() / ".miniclaw2"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m miniclaw2.meeting")
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the resolved config and exit without binding a port",
    )
    args = parser.parse_args(argv)
    config = MeetingConfig()
    if args.host:
        config = config.model_copy(update={"bind_host": args.host})
    if args.port:
        config = config.model_copy(update={"bind_port": args.port})
    if args.dry_run:
        print(json.dumps(config.model_dump(), ensure_ascii=False, indent=2))
        return 0
    secret = load_meeting_local(_store_root()).join_secret
    if not secret:
        print(
            "meeting.local.json has no join_secret; start a meeting from the app first",
            file=sys.stderr,
        )
        return 2
    import uvicorn

    app = create_meeting_app(secret, config=config)
    uvicorn.run(app, host=config.bind_host, port=config.bind_port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
