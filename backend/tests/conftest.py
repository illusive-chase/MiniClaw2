"""Keep the whole test session off the developer's real store.

Tests that build their own isolated store already pass an explicit root,
but a bare ``Store()`` resolves ``MINICLAW_HOME`` and otherwise lands on
``~/.miniclaw2``. Touching the real store is never harmless: ``Store()``
stamps ``schema.json`` to the current ``SCHEMA_VERSION``, which turns a
concurrently running older backend read-only, and ``ProjectRegistry``
initialization sweeps every live node to CANCELLED. Point the variable at
a per-test temporary directory so a missing root argument degrades
to an empty throwaway store instead of the developer's own graph.

每个测试开始时解除外部 ContextSpace 覆盖，结束时恢复原环境。
未显式覆盖的 ContextSpace 始终跟随该测试的 MINICLAW_HOME，避免失败测试污染后续用例。
"""

from __future__ import annotations

import os
import tempfile
from collections.abc import Iterator

import pytest


@pytest.fixture(autouse=True)
def _isolate_miniclaw_home() -> Iterator[None]:
    previous = os.environ.get("MINICLAW_HOME")
    previous_context = os.environ.pop("MINICLAW_CONTEXT_HOME", None)
    previous_passcode = os.environ.pop("MINICLAW_PASSCODE", None)
    # An app started under TestClient runs the sync overview loop; keep it off
    # the network, and in particular off this checkout's real source remote.
    previous_probes = os.environ.get("MINICLAW_DISABLE_REMOTE_PROBES")
    os.environ["MINICLAW_DISABLE_REMOTE_PROBES"] = "1"
    with tempfile.TemporaryDirectory(prefix="miniclaw-tests-") as directory:
        os.environ["MINICLAW_HOME"] = os.path.join(directory, "home")
        try:
            yield
        finally:
            if previous_probes is None:
                os.environ.pop("MINICLAW_DISABLE_REMOTE_PROBES", None)
            else:
                os.environ["MINICLAW_DISABLE_REMOTE_PROBES"] = previous_probes
            if previous is None:
                os.environ.pop("MINICLAW_HOME", None)
            else:
                os.environ["MINICLAW_HOME"] = previous
            if previous_context is None:
                os.environ.pop("MINICLAW_CONTEXT_HOME", None)
            else:
                os.environ["MINICLAW_CONTEXT_HOME"] = previous_context
            if previous_passcode is None:
                os.environ.pop("MINICLAW_PASSCODE", None)
            else:
                os.environ["MINICLAW_PASSCODE"] = previous_passcode


@pytest.fixture(autouse=True)
def _isolate_agy_config(tmp_path_factory, monkeypatch) -> None:
    """App startup installs agy's global hook; keep it off ``~/.gemini``."""
    target = tmp_path_factory.mktemp("agy-config")
    monkeypatch.setattr(
        "miniclaw2.providers.agy_hooks.agy_config_dir", lambda: target
    )
