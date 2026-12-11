"""Idempotently install MiniClaw2's ``ask_question`` hook for agy.

agy reads lifecycle hooks from ``~/.gemini/config/hooks.json``, a JSON
object keyed by hook name. MiniClaw2 owns exactly one key, ``miniclaw2``,
and rewrites it on every backend start; every other key is left as is.
The bridge script is copied next to the file so the hook does not depend
on the package location.
"""

from __future__ import annotations

import json
import os
import shlex
import sys
from pathlib import Path
from typing import Any

from .agy import AGY_ASK_TOOL

HOOK_NAME = "miniclaw2"
_BRIDGE_SCRIPT = "agy_hook_bridge.py"
# The hook blocks while the user decides, so it needs a long timeout.
# agy's default is 30 seconds.
_ASK_HOOK_TIMEOUT_SECONDS = 2_147_000


def agy_config_dir() -> Path:
    return Path.home() / ".gemini" / "config"


def install_agy_hooks(config_dir: Path | None = None) -> Path:
    root = config_dir or agy_config_dir()
    root.mkdir(parents=True, exist_ok=True)
    target = root / "hooks.json"
    hooks = _read_object(target)
    hooks[HOOK_NAME] = {
        "PreToolUse": [
            {
                "matcher": AGY_ASK_TOOL,
                "hooks": [
                    {
                        "type": "command",
                        "command": _bridge_command(root),
                        "timeout": _ASK_HOOK_TIMEOUT_SECONDS,
                    }
                ],
            }
        ]
    }
    _atomic_write(target, json.dumps(hooks, indent=2) + "\n")
    return target


def _bridge_command(root: Path) -> str:
    python = Path(sys.executable).resolve(strict=True)
    source = Path(__file__).resolve().parents[1] / _BRIDGE_SCRIPT
    bridge_dir = root / "miniclaw2"
    bridge_dir.mkdir(parents=True, exist_ok=True)
    bridge = bridge_dir / _BRIDGE_SCRIPT
    _atomic_write(bridge, source.read_text(encoding="utf-8"))
    return f"{shlex.quote(str(python))} {shlex.quote(str(bridge))}"


def _read_object(path: Path) -> dict[str, Any]:
    """Read the user's hooks file; refuse to clobber one we cannot parse."""
    if not path.exists():
        return {}
    text = path.read_text(encoding="utf-8")
    if not text.strip():
        return {}
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError(f"{path} is not a JSON object; not installing agy hooks")
    return data


def _atomic_write(path: Path, content: str) -> None:
    tmp = path.with_suffix(path.suffix + ".miniclaw2.tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)
