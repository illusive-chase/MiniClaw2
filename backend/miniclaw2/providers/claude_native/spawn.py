"""PTY spawn contract for the native Claude Code CLI.

Owns argument construction (§7) and the environment injected into the
child process (§7 / §10).
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path


DISALLOWED_TOOLS = ("EnterPlanMode", "ExitPlanMode")


class ClaudeBinaryNotFoundError(RuntimeError):
    """Raised when we can't locate the ``claude`` binary on PATH."""


def resolve_claude_binary(provider: str = "claude") -> str:
    """Resolve each native CLI independently, caching successful lookups."""
    if provider not in {"claude", "tclaude"}:
        raise ValueError(f"unsupported native Claude provider: {provider}")
    override = os.environ.get(f"MINICLAW_{provider.upper()}_BIN")
    if override:
        return override
    resolved = _CACHED_BINS.get(provider) or shutil.which(provider)
    if resolved is None:
        raise ClaudeBinaryNotFoundError(
            f"'{provider}' binary not found on PATH; install {provider} first"
        )
    _CACHED_BINS[provider] = resolved
    return resolved


_CACHED_BINS: dict[str, str] = {}


def build_argv(
    *,
    binary: str,
    session_id: str,
    resume: bool,
    model: str | None,
    system_prompt_append: str,
    effort: str | None = None,
    tool_allowlist: list[str] | None = None,
    plugin_dir: str | None = None,
    tools_disabled: bool = False,
    replace_system_prompt: bool = False,
) -> list[str]:
    args: list[str] = [binary]
    if resume:
        args += ["--resume", session_id]
    else:
        args += ["--session-id", session_id]
    if model:
        args += ["--model", model]
    if effort:
        args += ["--effort", effort]
    args.append("--dangerously-skip-permissions")
    args += [
        "--settings",
        json.dumps(
            {
                "skipDangerousModePermissionPrompt": True,
                "permissions": {"defaultMode": "bypassPermissions"},
            },
            separators=(",", ":"),
        ),
    ]
    args += ["--disallowed-tools", ",".join(DISALLOWED_TOOLS)]
    if tools_disabled:
        # No built-in tools, no MCP servers, no slash commands: the caller
        # only wants the model's text (the meeting brain's ``@@tool`` lines).
        args += [
            "--tools",
            "",
            "--strict-mcp-config",
            "--disable-slash-commands",
        ]
    if tool_allowlist:
        args += ["--allowed-tools", ",".join(tool_allowlist)]
    if plugin_dir:
        args += ["--plugin-dir", plugin_dir]
    if system_prompt_append:
        flag = "--system-prompt" if replace_system_prompt else "--append-system-prompt"
        args += [flag, system_prompt_append]
    return args


def build_env(
    *,
    hook_url: str,
    hook_token: str,
    node_id: str,
    project_id: str,
    session_id: str,
    data_dir: Path | None = None,
) -> dict[str, str]:
    env = os.environ.copy()
    if data_dir is not None:
        env["CLAUDE_CONFIG_DIR"] = str(data_dir)
    env["MINICLAW_HOOK_URL"] = hook_url
    env["MINICLAW_HOOK_TOKEN"] = hook_token
    env["MINICLAW_NODE_ID"] = node_id
    env["MINICLAW_PROJECT_ID"] = project_id
    env["MINICLAW_SESSION_ID"] = session_id
    return env


PTY_COLS = 200
PTY_ROWS = 50
