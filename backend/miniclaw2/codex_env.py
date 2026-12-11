"""Host-local environment wrapper for the Codex app-server.

The generic sourcing machinery and config model live in ``env_wrapper``;
this module only names Codex's file so existing imports and the store's
sync inventory stay stable.
"""

from __future__ import annotations

from pathlib import Path

from .env_wrapper import (
    EnvWrapperConfig,
    env_wrapper_status,
    load_env_wrapper,
    save_env_wrapper,
    wrap_command,
    wrapper_shell,
)

CODEX_ENV_FILENAME = "codex_env.local.json"

CodexEnvConfig = EnvWrapperConfig

__all__ = [
    "CODEX_ENV_FILENAME",
    "CodexEnvConfig",
    "codex_env_path",
    "codex_env_status",
    "load_codex_env",
    "save_codex_env",
    "wrap_command",
    "wrapper_shell",
]


def codex_env_path(root: Path) -> Path:
    return root / CODEX_ENV_FILENAME


def load_codex_env(root: Path) -> EnvWrapperConfig:
    return load_env_wrapper(codex_env_path(root))


def save_codex_env(root: Path, config: EnvWrapperConfig) -> EnvWrapperConfig:
    return save_env_wrapper(codex_env_path(root), config)


def codex_env_status(root: Path) -> dict[str, object]:
    return env_wrapper_status(codex_env_path(root))
