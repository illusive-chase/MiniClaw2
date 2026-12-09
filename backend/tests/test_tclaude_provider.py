from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from miniclaw2.app import create_app
from miniclaw2.domain import GateSubtype, Node, Project, ReviewTarget
from miniclaw2.events import TextDelta
from miniclaw2.providers.base import AgentProviderContext, AgentProviderEvent, ReviewSpec
from miniclaw2.providers.claude_native import ClaudeNativeSession, hook_runtime
from miniclaw2.providers.claude_native.hook_installer import install_hooks
from miniclaw2.providers.claude_native.input import SubmitResult
from miniclaw2.providers.claude_native.paths import default_data_dir, jsonl_path
from miniclaw2.providers.claude_native.spawn import (
    ClaudeBinaryNotFoundError,
    _CACHED_BINS,
    resolve_claude_binary,
)
from miniclaw2.providers.tclaude import TClaudeProvider
from miniclaw2.registry import ProjectRegistry
from miniclaw2.runner import _make_provider
from miniclaw2.store import Store


async def _ask(_payload):
    return {}


def test_config_roots_and_binary_overrides_are_independent(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    assert default_data_dir() == tmp_path / ".claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "custom-claude"))
    assert default_data_dir() == tmp_path / "custom-claude"
    assert default_data_dir("tclaude") == tmp_path / ".tclaude"
    monkeypatch.setenv("MINICLAW_CLAUDE_BIN", "/opt/claude")
    monkeypatch.setenv("MINICLAW_TCLAUDE_BIN", "/opt/tclaude")
    assert resolve_claude_binary() == "/opt/claude"
    assert resolve_claude_binary("tclaude") == "/opt/tclaude"


def test_binary_cache_never_reuses_claude_for_tclaude(monkeypatch) -> None:
    monkeypatch.delenv("MINICLAW_CLAUDE_BIN", raising=False)
    monkeypatch.delenv("MINICLAW_TCLAUDE_BIN", raising=False)
    with patch.dict(_CACHED_BINS, {}, clear=True), patch(
        "miniclaw2.providers.claude_native.spawn.shutil.which",
        side_effect=lambda name: "/bin/claude" if name == "claude" else None,
    ):
        assert resolve_claude_binary() == "/bin/claude"
        with pytest.raises(ClaudeBinaryNotFoundError, match="'tclaude' binary not found"):
            resolve_claude_binary("tclaude")


def test_regular_claude_keeps_default_credential_location(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setenv("MINICLAW_CLAUDE_BIN", "/opt/claude")
    captured = {}

    def spawn(argv, cwd, env):
        captured.update(env)
        hook_runtime.signal_session_ready(env["MINICLAW_SESSION_ID"])
        return SimpleNamespace(isalive=lambda: True, terminate=lambda **_: None)

    async def run():
        session = ClaudeNativeSession(
            cwd=str(tmp_path), node_id="claude-node", project_id="p", ask_dispatcher=_ask,
        )
        try:
            await session.start()
        finally:
            await session.close()

    with (
        patch("miniclaw2.providers.claude_native._spawn_pty", side_effect=spawn),
        patch.object(ClaudeNativeSession, "_drain_pty_output", new_callable=AsyncMock),
    ):
        asyncio.run(run())
    assert "CLAUDE_CONFIG_DIR" not in captured


def test_hooks_install_into_both_profiles_without_replacing_user_settings(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "custom-claude"))
    paths = [default_data_dir(name) / "settings.json" for name in ("claude", "tclaude")]
    original = {"model": "opus", "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "custom-stop"}]}]}}
    for path in paths:
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(original))
        install_hooks(path)
        first = path.read_bytes()
        install_hooks(path)
        assert path.read_bytes() == first
        result = json.loads(first)
        assert result["model"] == "opus"
        assert result["hooks"]["Stop"][0]["hooks"][0]["command"] == "custom-stop"
        for event in ("PreToolUse", "SessionStart", "Stop", "SubagentStart", "SubagentStop"):
            commands = [hook["command"] for group in result["hooks"][event] for hook in group["hooks"]]
            own = [cmd for cmd in commands if "claude_hook_bridge.py" in cmd]
            assert len(own) == 1
            assert str(path.parent / "miniclaw2") in own[0]

    registry = ProjectRegistry(Store(tmp_path / "store"))
    with patch("miniclaw2.app.install_hooks") as installer, TestClient(create_app(registry)):
        assert [call.args[0] for call in installer.call_args_list] == paths


@pytest.mark.parametrize("resume", [False, True])
def test_native_session_uses_tclaude_profile_for_spawn_keys_and_transcript(tmp_path, monkeypatch, resume) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "other-claude"))
    monkeypatch.setenv("MINICLAW_TCLAUDE_BIN", "/opt/tclaude")
    monkeypatch.delenv("CLAUDE_CODE_SUBMIT_KEY", raising=False)
    root = tmp_path / ".tclaude"
    root.mkdir()
    (root / "keybindings.json").write_text(json.dumps({
        "keybindings": [{"context": "Chat", "bindings": [{"key": "meta+enter", "action": "chat:submit"}]}],
    }))
    sid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    path = jsonl_path(str(tmp_path), sid, root)
    path.parent.mkdir(parents=True)

    def record(text):
        return json.dumps({
            "type": "assistant", "sessionId": sid,
            "message": {"id": text, "role": "assistant", "content": [{"type": "text", "text": text}]},
        }) + "\n"

    if resume:
        path.write_text(record("旧回合"))
    other = jsonl_path(str(tmp_path), sid, tmp_path / "other-claude")
    other.parent.mkdir(parents=True)
    other.write_text(record("其他 provider 的回合"))
    captured = {}
    pty = SimpleNamespace(isalive=lambda: True, terminate=lambda **_: None)

    def spawn(argv, cwd, env):
        captured.update(argv=argv, cwd=cwd, env=env)
        hook_runtime.signal_session_ready(sid)
        return pty

    async def run():
        session = ClaudeNativeSession(
            provider="tclaude", cwd=str(tmp_path), node_id="tclaude-node",
            project_id="p", ask_dispatcher=_ask, model="opus", effort="high",
            session_id=sid if resume else None, plugin_dir=tmp_path / "plugin",
        )
        try:
            await session.start()
            assert session._input._submit_key.label == "meta+enter"
            with path.open("a") as out:
                out.write(record("新回合"))
            assert hook_runtime.signal_turn_complete("tclaude-node", sid)
            events = [event async for event in session.stream_events()]
            assert [event.event.text for event in events if isinstance(event.event, TextDelta)] == ["新回合\n"]
            assert events[-1].kind == "done"
        finally:
            await session.close()

    with (
        patch("miniclaw2.providers.claude_native.uuid4", return_value=sid),
        patch("miniclaw2.providers.claude_native._spawn_pty", side_effect=spawn),
        patch.object(ClaudeNativeSession, "_drain_pty_output", new_callable=AsyncMock),
    ):
        asyncio.run(run())
    argv = captured["argv"]
    assert argv[0] == "/opt/tclaude"
    assert argv[argv.index("--resume" if resume else "--session-id") + 1] == sid
    assert argv[argv.index("--model") + 1] == "opus"
    assert argv[argv.index("--effort") + 1] == "high"
    assert argv[argv.index("--plugin-dir") + 1] == str(tmp_path / "plugin")
    assert captured["env"]["CLAUDE_CONFIG_DIR"] == str(root)
    assert captured["env"]["MINICLAW_SESSION_ID"] == sid


@pytest.mark.parametrize("review", [False, True])
def test_provider_routes_turn_review_ask_and_resume_through_shared_session(tmp_path, review) -> None:
    captured = {}
    gates = []

    async def request_gate(gate):
        gates.append(gate)
        return {"response": {"answers": {"选择模型？": {"answers": ["Opus"]}}}}

    class Session:
        session_id = "resumed-tclaude-session"
        last_assistant_text = "审查完成。"

        def __init__(self, **kwargs):
            captured.update(kwargs)

        async def start(self):
            pass

        async def send(self, prompt, *, confirmation_text=None):
            captured.update(prompt=prompt, confirmation_text=confirmation_text)
            captured["answer"] = await captured["ask_dispatcher"]({
                "hook_request_id": "ask-tclaude",
                "tool_input": {"questions": [{
                    "question": "选择模型？", "header": "模型",
                    "options": [{"label": "Opus", "description": "使用 Opus"}],
                }]},
            })
            return SubmitResult(submitted=True)

        async def stream_events(self):
            yield AgentProviderEvent(kind="done", final_state="done")

        async def close(self):
            captured["closed"] = True

    node = Node(project_id="p", prompt="执行任务", model_preset_id="tclaude-opus", provider_session_id=Session.session_id)
    context = AgentProviderContext(
        project=Project(root_path=str(tmp_path), model_preset_id="tclaude-opus"),
        node=node, request_gate_handler=request_gate, launch_instructions="启动说明",
        system_context="项目上下文",
    )
    provider = _make_provider(node.provider)
    assert isinstance(provider, TClaudeProvider)
    assert provider.name == "tclaude"

    async def run():
        stream = provider.run_review(context, ReviewSpec(target=ReviewTarget())) if review else provider.run(context)
        return [event async for event in stream]

    with patch("miniclaw2.providers.claude.ClaudeNativeSession", Session):
        events = asyncio.run(run())
    assert captured["provider"] == "tclaude"
    assert captured["model"] == "opus"
    assert captured["effort"] == "high"
    assert captured["session_id"] == Session.session_id
    assert "项目上下文" in captured["system_prompt_append"]
    assert captured["closed"]
    assert gates[0].subtype is GateSubtype.ASK_USER
    assert gates[0].provider_request_id == "ask-tclaude"
    assert captured["answer"]["hookSpecificOutput"]["updatedInput"]["answers"] == {"选择模型？": "Opus"}
    assert events[0].session_id == Session.session_id
    assert events[-1].kind == "done"
    if review:
        assert captured["prompt"].startswith("/code-review ")
        assert next(event for event in events if event.kind == "review").report.raw_markdown == Session.last_assistant_text
    else:
        assert captured["prompt"] == node.prompt
        assert captured["confirmation_text"] == node.prompt
