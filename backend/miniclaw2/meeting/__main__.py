"""Entry point: ``python -m miniclaw2.meeting``."""

from __future__ import annotations

import argparse
import json
import os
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
        "--workspace-url",
        default=None,
        help="base URL of the main MiniClaw2 app (HTTP workspace port)",
    )
    parser.add_argument(
        "--store-root",
        default=None,
        help="MiniClaw2 store root (defaults to $MINICLAW_HOME or ~/.miniclaw2)",
    )
    parser.add_argument(
        "--stt",
        default=None,
        help="speech-to-text spec, e.g. whisper:small or parakeet:v3",
    )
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
    if args.stt:
        config = config.model_copy(
            update={"speech": config.speech.model_copy(update={"stt": args.stt})}
        )
    if args.dry_run:
        print(json.dumps(config.model_dump(), ensure_ascii=False, indent=2))
        return 0
    store_root = Path(args.store_root).expanduser().resolve() if args.store_root else _store_root()
    secret = load_meeting_local(store_root).join_secret
    if not secret:
        print(
            "meeting.local.json has no join_secret; start a meeting from the app first",
            file=sys.stderr,
        )
        return 2
    workspace_url = args.workspace_url
    if not workspace_url:
        from .launcher import default_workspace_url

        workspace_url = default_workspace_url()
    import logging

    import uvicorn

    logging.basicConfig(
        level=logging.WARNING,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("miniclaw2.meeting").setLevel(logging.INFO)

    # The meeting process owns the Claude/TClaude PTY sessions its brain
    # spawns, so the installed hooks must call back here (its own bind port),
    # never the main app's hook port inherited through the environment.
    from ..providers.claude_native import hook_runtime
    from ..providers.claude_native.hook_installer import install_hooks
    from ..providers.claude_native.paths import default_data_dir

    hook_runtime.ensure_token()
    hook_runtime.set_port(config.bind_port)
    os.environ["MINICLAW2_HOOK_PORT"] = str(config.bind_port)
    for provider in ("claude", "tclaude"):
        try:
            install_hooks(default_data_dir(provider) / "settings.json")
        except Exception:  # noqa: BLE001 - best effort; hooks may already exist
            pass

    app = create_meeting_app(
        secret,
        config=config,
        store_root=store_root,
        workspace_url=workspace_url,
    )
    uvicorn.run(app, host=config.bind_host, port=config.bind_port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
