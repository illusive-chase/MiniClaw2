"""Host-local environment wrapper for the Antigravity CLI (``agy``).

Mirrors ``codex_env``: one file at the store root, never synced, sourced by
a shell before ``agy acp`` is exec'd. Codex keeps its own file, so the two
CLIs can load different environments.
"""

from __future__ import annotations

from pathlib import Path

from .env_wrapper import (
    EnvWrapperConfig,
    env_wrapper_status,
    load_env_wrapper,
    save_env_wrapper,
)

AGY_ENV_FILENAME = "agy_env.local.json"

AgyEnvConfig = EnvWrapperConfig

__all__ = [
    "AGY_ENV_FILENAME",
    "AgyEnvConfig",
    "agy_env_path",
    "agy_env_status",
    "load_agy_env",
    "save_agy_env",
]


def agy_env_path(root: Path) -> Path:
    return root / AGY_ENV_FILENAME


def load_agy_env(root: Path) -> EnvWrapperConfig:
    return load_env_wrapper(agy_env_path(root))


def save_agy_env(root: Path, config: EnvWrapperConfig) -> EnvWrapperConfig:
    return save_env_wrapper(agy_env_path(root), config)


def agy_env_status(root: Path) -> dict[str, object]:
    return env_wrapper_status(agy_env_path(root))
