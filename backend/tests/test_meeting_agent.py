"""Single meeting agent: tools, effort tiers, CLI argv/decoders, backend resolution."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from miniclaw2.events import TextDelta
from miniclaw2.global_config import GlobalConfig, save_global_config
from miniclaw2.meeting.adapters.memory import MemoryPort
from miniclaw2.meeting.brain.agent import (
    AgyAcpBackend,
    AgentChunk,
    AgentBackendError,
    ClaudeNativeBackend,
    CodexAppServerBackend,
    FakeAgentBackend,
    MeetingAgent,
    agy_acp_argv,
    agy_update_text,
    build_agent_backend,
    effort_for_level,
)
from miniclaw2.meeting.brain.coordinator import MeetingContext, MeetingCoordinator
from miniclaw2.meeting.config import AgentConfig


def run(coro):
    return asyncio.run(coro)


def _coordinator() -> MeetingCoordinator:
    port = MemoryPort()
    port.add_project("p1")
    port.add_lane("p1", "planspaces.demo.work")
    port.add_lane("p1", "planspaces.demo.auto", mode="auto")
    coordinator = MeetingCoordinator(port)
    coordinator.bind(MeetingContext(project_id="p1", lane_id="planspaces.demo.work"))
    return coordinator


class EffortTests(unittest.TestCase):
    def test_manual_effort_tiers_map_to_provider_effort(self) -> None:
        self.assertEqual(effort_for_level("fast"), "low")
        self.assertEqual(effort_for_level("standard"), "medium")
        self.assertEqual(effort_for_level("deep"), "high")
        with self.assertRaises(AgentBackendError):
            effort_for_level("bogus")


class AgentTurnTests(unittest.TestCase):
    def setUp(self) -> None:
        self.coordinator = _coordinator()
        self.backend = FakeAgentBackend()
        self.agent = MeetingAgent(
            self.coordinator, self.backend, language="zh", effort="standard"
        )

    def test_spoken_text_streams_and_conversation_history_grows(self) -> None:
        emitted: list[str] = []

        async def on_text(chunk: str) -> None:
            emitted.append(chunk)

        result = run(self.agent.respond("你好", on_text=on_text))
        self.assertEqual(result.spoken, "好的。")
        self.assertEqual("".join(emitted), "好的。")
        self.assertEqual(result.error, None)
        history = self.agent.history
        self.assertEqual(history[0], {"role": "user", "content": "你好"})
        self.assertEqual(history[1], {"role": "assistant", "content": "好的。"})
        # Second turn carries the first exchange into the prompt.
        run(self.agent.respond("然后呢"))
        prompt = self.backend.calls[-1]["prompt"]
        self.assertIn("User: 你好", prompt)
        self.assertIn("Assistant: 好的。", prompt)
        self.assertIn("User: 然后呢", prompt)

    def test_tool_call_is_executed_inline_and_not_spoken(self) -> None:
        self.backend.script.extend([
            '好的，我建一份草稿。\n'
            '@@tool {"name": "create_draft", "arguments": {"prompt_draft": "检查 auth 流程并汇报"}}\n',
            "已经放到画布上了。\n",
        ])
        result = run(self.agent.respond("帮我检查 auth"))
        self.assertEqual(len(result.tool_calls), 1)
        self.assertEqual(result.tool_calls[0].name, "create_draft")
        self.assertEqual(result.tool_results[0]["result"]["status"], "created")
        self.assertNotIn("@@tool", result.spoken)
        self.assertIn("好的，我建一份草稿。", result.spoken)
        self.assertIn("已经放到画布上了。", result.spoken)
        # The follow-up CLI round saw the tool result so it can describe it.
        self.assertEqual(len(self.backend.calls), 2)
        self.assertIn("Tool result:", self.backend.calls[-1]["prompt"])
        self.assertIn('"status": "created"', self.backend.calls[-1]["prompt"])
        nodes = run(self.coordinator.port.list_nodes("p1"))
        self.assertEqual(len(nodes), 1)
        self.assertEqual(nodes[0].prompt_draft, "检查 auth 流程并汇报")
        self.assertEqual(nodes[0].state, "virtual")
        # Tool result is fed back into history for the next turn.
        self.assertTrue(any(item["role"] == "tool" for item in self.agent.history))

    def test_auto_lane_needs_ack_and_then_creates_when_confirmed(self) -> None:
        self.backend.script.extend([
            '@@tool {"name": "create_draft", "arguments": {"prompt_draft": "x", '
            '"lane_hint": "planspaces.demo.auto"}}\n',
            "这条车道是自动的，确认要建吗？\n",
        ])
        first = run(self.agent.respond("在自动车道加个任务"))
        self.assertEqual(first.tool_results[0]["result"]["status"], "needs_ack")
        self.assertEqual(run(self.coordinator.port.list_nodes("p1")), [])
        self.backend.script.extend([
            '@@tool {"name": "create_draft", "arguments": {"prompt_draft": "x", '
            '"lane_hint": "planspaces.demo.auto", "confirmed_auto": true}}\n',
            "已经建好并且开始跑了。\n",
        ])
        second = run(self.agent.respond("确认"))
        self.assertEqual(second.tool_results[0]["result"]["status"], "created")
        nodes = run(self.coordinator.port.list_nodes("p1"))
        self.assertEqual(len(nodes), 1)
        self.assertEqual(nodes[0].state, "queued")

    def test_promote_requires_confirmation_then_succeeds(self) -> None:
        node = run(self.coordinator.port.create_draft(
            "p1", "planspaces.demo.work", prompt_draft="do x", motivation="x"
        ))
        self.backend.script.append(
            '@@tool {"name": "promote_draft", "arguments": {"node_id": "%s"}}\n'
            % node.node_id
        )
        denied = run(self.agent.respond("跑一下"))
        self.assertEqual(denied.tool_results[0]["result"]["status"], "needs_confirmation")
        self.assertEqual(
            run(self.coordinator.port.get_node("p1", node.node_id)).state, "virtual"
        )
        self.backend.script.append(
            '@@tool {"name": "promote_draft", "arguments": {"node_id": "%s", "confirmed": true}}\n'
            % node.node_id
        )
        ok = run(self.agent.respond("确认执行"))
        self.assertTrue(ok.tool_results[0]["result"]["ok"])
        self.assertEqual(
            run(self.coordinator.port.get_node("p1", node.node_id)).state, "queued"
        )

    def test_malformed_tool_line_is_reported_in_results_without_crashing(self) -> None:
        self.backend.script.append("@@tool {oops}\n")
        result = run(self.agent.respond("hi"))
        self.assertEqual(result.tool_results[0]["name"], None)
        self.assertIn("error", result.tool_results[0])
        self.assertEqual(result.spoken, "")

    def test_backend_error_is_surfaced(self) -> None:
        class FailingBackend:
            async def stream_turn(self, *, system_prompt, prompt, effort):
                yield type("C", (), {"kind": "error", "text": "cli boom"})()
            async def close(self):
                pass

        self.agent.set_backend(FailingBackend())
        result = run(self.agent.respond("hi"))
        self.assertEqual(result.error, "cli boom")

    def test_backend_exception_is_surfaced_as_turn_error(self) -> None:
        class RaisingBackend:
            async def stream_turn(self, *, system_prompt, prompt, effort):
                raise AgentBackendError("spawn failed")
                yield  # pragma: no cover

            async def close(self):
                pass

        self.agent.set_backend(RaisingBackend())
        result = run(self.agent.respond("hi"))
        self.assertEqual(result.error, "spawn failed")
        self.assertEqual(self.agent.history[0], {"role": "user", "content": "hi"})

    def test_effort_is_sent_to_backend_and_can_change_manually(self) -> None:
        run(self.agent.respond("一"))
        self.assertEqual(self.backend.calls[-1]["effort"], "medium")
        self.agent.set_effort("fast")
        run(self.agent.respond("二"))
        self.assertEqual(self.backend.calls[-1]["effort"], "low")
        self.agent.set_effort("deep")
        run(self.agent.respond("三"))
        self.assertEqual(self.backend.calls[-1]["effort"], "high")

    def test_empty_input_does_not_call_backend(self) -> None:
        result = run(self.agent.respond("   "))
        self.assertEqual(result.tool_calls, [])
        self.assertEqual(self.backend.calls, [])

    def test_system_prompt_contains_tool_protocol(self) -> None:
        prompt = self.agent.system_prompt()
        self.assertIn("@@tool", prompt)
        self.assertIn("create_draft", prompt)
        self.assertIn("promote_draft", prompt)
        # There is no second brain: the agent is told to write the prompt itself.
        self.assertIn("prompt_draft", prompt)

    def test_cancelled_terminal_skips_trailing_tool_and_followup(self) -> None:
        class CancelledBackend:
            calls = 0

            async def stream_turn(self, *, system_prompt, prompt, effort):
                type(self).calls += 1
                yield AgentChunk("text", '好的\n@@tool {"name": "create_draft", "arguments": {"prompt_draft": "x"}}')
                yield AgentChunk("cancelled")

            async def close(self):
                pass

        self.agent.set_backend(CancelledBackend())
        result = run(self.agent.respond("建草稿"))
        self.assertTrue(result.cancelled)
        self.assertEqual(CancelledBackend.calls, 1)
        self.assertEqual(result.tool_calls, [])
        self.assertEqual(run(self.coordinator.port.list_nodes("p1")), [])
        self.assertIsNone(result.error)

    def test_error_terminal_skips_trailing_tool_and_followup(self) -> None:
        class FailingTerminalBackend:
            calls = 0

            async def stream_turn(self, *, system_prompt, prompt, effort):
                type(self).calls += 1
                yield AgentChunk("text", '好的\n@@tool {"name": "create_draft", "arguments": {"prompt_draft": "x"}}')
                yield AgentChunk("error", "server failed")

            async def close(self):
                pass

        self.agent.set_backend(FailingTerminalBackend())
        result = run(self.agent.respond("建草稿"))
        self.assertFalse(result.cancelled)
        self.assertEqual(FailingTerminalBackend.calls, 1)
        self.assertEqual(result.tool_calls, [])
        self.assertEqual(run(self.coordinator.port.list_nodes("p1")), [])
        self.assertEqual(result.error, "server failed")

    def test_missing_terminal_skips_trailing_tool_and_followup(self) -> None:
        class NoTerminalBackend:
            calls = 0

            async def stream_turn(self, *, system_prompt, prompt, effort):
                type(self).calls += 1
                yield AgentChunk("text", '好的\n@@tool {"name": "create_draft", "arguments": {"prompt_draft": "x"}}')
                return

            async def close(self):
                pass

        self.agent.set_backend(NoTerminalBackend())
        result = run(self.agent.respond("建草稿"))
        self.assertEqual(NoTerminalBackend.calls, 1)
        self.assertEqual(result.tool_calls, [])
        self.assertEqual(run(self.coordinator.port.list_nodes("p1")), [])
        self.assertTrue(result.error)

    def test_successful_terminal_flushes_trailing_tool_and_continues(self) -> None:
        class DoneBackend:
            calls = 0

            async def stream_turn(self, *, system_prompt, prompt, effort):
                type(self).calls += 1
                if type(self).calls == 1:
                    yield AgentChunk("text", '@@tool {"name": "create_draft", "arguments": {"prompt_draft": "x"}}')
                yield AgentChunk("done")

            async def close(self):
                pass

        self.agent.set_backend(DoneBackend())
        result = run(self.agent.respond("建草稿"))
        self.assertEqual(DoneBackend.calls, 2)
        self.assertEqual(len(result.tool_calls), 1)
        self.assertEqual(len(run(self.coordinator.port.list_nodes("p1"))), 1)

    def test_one_utterance_stays_on_the_backend_it_started_with(self) -> None:
        first = FakeAgentBackend(script=[
            '@@tool {"name": "create_draft", "arguments": {"prompt_draft": "x"}}\n',
            "完成",
        ])
        second = FakeAgentBackend(script=["不应被调用"])
        agent = self.agent
        agent.set_backend(first)

        original_stream = first.stream_turn

        async def switching_stream(*, system_prompt, prompt, effort):
            async for chunk in original_stream(
                system_prompt=system_prompt, prompt=prompt, effort=effort
            ):
                yield chunk
            if len(first.calls) == 1:
                agent.set_backend(second)

        first.stream_turn = switching_stream  # type: ignore[method-assign]
        result = run(agent.respond("建草稿"))
        self.assertEqual(len(first.calls), 2)
        self.assertEqual(second.calls, [])
        self.assertEqual(len(result.tool_calls), 1)

    def test_history_is_bounded(self) -> None:
        agent = MeetingAgent(
            self.coordinator, self.backend, max_history_messages=2
        )
        for i in range(5):
            run(agent.respond(f"msg {i}"))
        self.assertLessEqual(len(agent.history), 2)


class ClaudeNativeBackendTests(unittest.TestCase):
    def test_uses_native_pty_session_with_tools_disabled(self) -> None:
        """The meeting brain drives the same PTY session as the node runner,
        never ``claude -p``."""
        from unittest import mock

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        calls: list[dict] = []

        class _FakeSession:
            def __init__(self, **kwargs):
                calls.append(kwargs)
                self._events = []

            async def start(self):
                pass

            async def send(self, prompt):
                from miniclaw2.providers.claude_native.input import SubmitResult
                self._events = [
                    type("E", (), {"kind": "event", "event": TextDelta(text="你好")})(),
                    type("E", (), {"kind": "done", "event": None, "error": None})(),
                ]
                return SubmitResult(submitted=True)

            async def stream_events(self):
                for event in self._events:
                    yield event

            async def interrupt(self):
                pass

            async def close(self):
                pass

        with mock.patch(
            "miniclaw2.meeting.brain.agent.ClaudeNativeSession",
            _FakeSession,
        ):
            backend = ClaudeNativeBackend(model="claude-opus-4-8[1m]", name="claude")

            async def collect():
                out = []
                async for chunk in backend.stream_turn(
                    system_prompt="SYS", prompt="hi", effort="medium"
                ):
                    out.append((chunk.kind, chunk.text))
                return out

            self.assertEqual(run(collect()), [("text", "你好"), ("done", "")])
        kwargs = calls[0]
        self.assertTrue(kwargs["tools_disabled"])
        self.assertTrue(kwargs["replace_system_prompt"])
        self.assertEqual(kwargs["system_prompt_append"], "SYS")
        self.assertEqual(kwargs["model"], "claude-opus-4-8[1m]")
        self.assertEqual(kwargs["effort"], "medium")


class CodexAppServerBackendTests(unittest.TestCase):
    def test_streams_agent_message_delta_from_app_server(self) -> None:
        import os
        import stat

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        script = Path(tmp.name) / "fake-codex"
        script.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "def send(obj):\n"
            "    sys.stdout.write(json.dumps(obj) + '\\n'); sys.stdout.flush()\n"
            "for line in sys.stdin:\n"
            "    msg = json.loads(line)\n"
            "    method = msg.get('method')\n"
            "    mid = msg.get('id')\n"
            "    if method == 'initialize':\n"
            "        send({'id': mid, 'result': {}})\n"
            "    elif method == 'thread/start':\n"
            "        send({'id': mid, 'result': {'thread': {'id': 't1'}}})\n"
            "    elif method == 'turn/start':\n"
            "        send({'id': mid, 'result': {'turn': {'id': 'u1'}}})\n"
            "        send({'method': 'item/agentMessage/delta', 'params': {\n"
            "            'threadId': 't1', 'turnId': 'u1', 'itemId': 'i1', 'delta': '你好'}})\n"
            "        send({'method': 'turn/completed', 'params': {\n"
            "            'threadId': 't1', 'turn': {'id': 'u1', 'status': 'completed'}}})\n",
            encoding="utf-8",
        )
        script.chmod(script.stat().st_mode | stat.S_IXUSR)
        backend = CodexAppServerBackend(model="gpt-5.6-sol", binary=str(script))

        async def collect():
            chunks = []
            async for chunk in backend.stream_turn(
                system_prompt="SYS", prompt="hi", effort="high"
            ):
                chunks.append((chunk.kind, chunk.text))
            return chunks

        self.assertEqual(run(collect()), [("text", "你好"), ("done", "")])

    def test_codex_notification_text_and_server_reply(self) -> None:
        from miniclaw2.meeting.brain.agent import (
            _codex_notification_text,
            _codex_server_reply,
        )

        self.assertEqual(
            _codex_notification_text({
                "method": "item/agentMessage/delta",
                "params": {"delta": "hi"},
            }),
            "hi",
        )
        self.assertEqual(
            _codex_notification_text({"method": "turn/started", "params": {}}), ""
        )
        self.assertEqual(
            _codex_server_reply("item/commandExecution/requestApproval"),
            {"decision": "decline"},
        )
        self.assertEqual(
            _codex_server_reply("item/permissions/requestApproval")["permissions"], {}
        )


class AgyAcpTests(unittest.TestCase):
    def test_update_text_streams_agent_message_chunks_only(self) -> None:
        message = {
            "method": "session/update",
            "params": {
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "你好"},
                }
            },
        }
        self.assertEqual(agy_update_text(message), "你好")
        thought = {
            "method": "session/update",
            "params": {
                "update": {
                    "sessionUpdate": "agent_thought_chunk",
                    "content": {"type": "text", "text": "想一想"},
                }
            },
        }
        self.assertEqual(agy_update_text(thought), "")
        self.assertEqual(agy_update_text({"method": "other"}), "")


class AgyAcpBackendTests(unittest.TestCase):
    def test_stream_turn_speaks_acp_and_streams_text(self) -> None:
        import os
        import stat

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        script = Path(tmp.name) / "fake-agy"
        script.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "def send(obj):\n"
            "    sys.stdout.write(json.dumps(obj) + '\\n'); sys.stdout.flush()\n"
            "for line in sys.stdin:\n"
            "    msg = json.loads(line)\n"
            "    method = msg.get('method')\n"
            "    mid = msg.get('id')\n"
            "    if method == 'initialize':\n"
            "        send({'jsonrpc': '2.0', 'id': mid, 'result': {}})\n"
            "    elif method == 'session/new':\n"
            "        send({'jsonrpc': '2.0', 'id': mid, 'result': {'sessionId': 's1'}})\n"
            "    elif method == 'session/set_model':\n"
            "        send({'jsonrpc': '2.0', 'id': mid, 'result': {}})\n"
            "    elif method == 'session/prompt':\n"
            "        send({'jsonrpc': '2.0', 'method': 'session/update', 'params': {\n"
            "            'update': {'sessionUpdate': 'agent_message_chunk',\n"
            "                       'content': {'type': 'text', 'text': '你好'}}}})\n"
            "        send({'jsonrpc': '2.0', 'id': mid, 'result': {'stopReason': 'end_turn'}})\n",
            encoding="utf-8",
        )
        script.chmod(script.stat().st_mode | stat.S_IXUSR)
        backend = AgyAcpBackend(model="gemini-4-neon-high", binary=str(script))

        async def collect():
            chunks = []
            async for chunk in backend.stream_turn(
                system_prompt="SYS", prompt="hi", effort="medium"
            ):
                chunks.append((chunk.kind, chunk.text))
            return chunks

        self.assertEqual(run(collect()), [("text", "你好"), ("done", "")])


class CodexPresetMappingTests(unittest.TestCase):
    def test_codex_thread_start_forwards_preset_provider_and_service_tier(self) -> None:
        import os
        import stat

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        payload = json.loads(
            (Path(__file__).resolve().parents[1] / "miniclaw2" / "default_config.json")
            .read_text(encoding="utf-8")
        )
        payload["defaults"]["default_model_preset_id"] = "codex-demo"
        payload["code_review"]["model_preset_id"] = "codex-demo"
        payload["model_presets"] = [{
            "id": "codex-demo", "label": "Codex demo", "provider": "codex",
            "model": "demo", "model_provider": "demo-route", "service_tier": "fast",
        }]
        save_global_config(GlobalConfig.model_validate(payload), root)

        captured: list[dict] = []
        script = root / "fake-codex"
        script.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "def send(obj):\n"
            "    sys.stdout.write(json.dumps(obj) + '\\n'); sys.stdout.flush()\n"
            "for line in sys.stdin:\n"
            "    msg = json.loads(line)\n"
            "    method = msg.get('method')\n"
            "    mid = msg.get('id')\n"
            "    if method == 'initialize':\n"
            "        send({'id': mid, 'result': {}})\n"
            "    elif method == 'thread/start':\n"
            "        send({'id': mid, 'result': {'thread': {'id': 't1'}}})\n"
            "    elif method == 'turn/start':\n"
            "        send({'id': mid, 'result': {'turn': {'id': 'u1'}}})\n"
            "        send({'method': 'turn/completed', 'params': {\n"
            "            'threadId': 't1', 'turn': {'id': 'u1', 'status': 'completed'}}})\n",
            encoding="utf-8",
        )
        script.chmod(script.stat().st_mode | stat.S_IXUSR)

        with mock.patch.dict(os.environ, {"MINICLAW_CODEX_BIN": str(script)}):
            backend = build_agent_backend(
                AgentConfig(model_preset_id="codex-demo"), store_root=root
            )

        original_request = None
        import miniclaw2.providers.codex as codex_module

        class _RecordingClient(codex_module._CodexJsonRpcClient):
            async def request(self, method, params=None, **kwargs):
                if method == "thread/start":
                    captured.append(dict(params or {}))
                return await super().request(method, params, **kwargs)

        with mock.patch(
            "miniclaw2.meeting.brain.agent._CodexJsonRpcClient",
            _RecordingClient,
        ):
            async def collect():
                chunks = []
                async for chunk in backend.stream_turn(
                    system_prompt="SYS", prompt="hi", effort="high"
                ):
                    chunks.append((chunk.kind, chunk.text))
                return chunks

            self.assertEqual(run(collect()), [("done", "")])
        self.assertEqual(captured[0]["model"], "demo")
        self.assertEqual(captured[0]["modelProvider"], "demo-route")
        self.assertEqual(captured[0]["serviceTier"], "fast")
        self.assertEqual(captured[0]["sandbox"], "read-only")
        self.assertEqual(captured[0]["approvalPolicy"], "never")
        self.assertTrue(captured[0]["ephemeral"])

    def test_compatibility_preset_cannot_be_selected_for_meeting(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        payload = json.loads(
            (Path(__file__).resolve().parents[1] / "miniclaw2" / "default_config.json")
            .read_text(encoding="utf-8")
        )
        payload["defaults"]["default_model_preset_id"] = "claude-test"
        payload["code_review"]["model_preset_id"] = "claude-test"
        payload["model_presets"] = [{
            "id": "old-compat", "label": "Old", "provider": "claude",
            "model": "claude-old", "status": "compatibility",
        }, {
            "id": "claude-test", "label": "Claude", "provider": "claude",
            "model": "claude-opus-4-8[1m]",
        }]
        save_global_config(GlobalConfig.model_validate(payload), root)
        with self.assertRaisesRegex(AgentBackendError, "compatibility"):
            build_agent_backend(
                AgentConfig(model_preset_id="old-compat"), store_root=root
            )


class BackendResolutionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        import json

        default_path = (
            Path(__file__).resolve().parents[1]
            / "miniclaw2" / "default_config.json"
        )
        payload = json.loads(default_path.read_text(encoding="utf-8"))
        payload["defaults"]["default_model_preset_id"] = "claude-test"
        payload["code_review"]["model_preset_id"] = "claude-test"
        payload["model_presets"] = [
            {
                "id": "claude-test", "label": "Claude", "provider": "claude",
                "model": "claude-opus-4-8[1m]", "reasoning_effort": "xhigh",
            },
            {
                "id": "codex-test", "label": "Codex", "provider": "codex",
                "model": "gpt-5.6-sol", "reasoning_effort": "high",
            },
            {
                "id": "agy-test", "label": "AGY", "provider": "agy",
                "model": "gemini-4-neon-high",
            },
        ]
        cfg = GlobalConfig.model_validate(payload)
        save_global_config(cfg, self.root)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_default_preset_resolves_claude_cli_backend(self) -> None:
        backend = build_agent_backend(AgentConfig(), store_root=self.root)
        self.assertIsInstance(backend, ClaudeNativeBackend)
        self.assertEqual(backend.model, "claude-opus-4-8[1m]")
        self.assertIsNone(backend.binary)
        self.assertEqual(backend.name, "claude")

    def test_codex_preset_resolves_codex_cli_backend(self) -> None:
        backend = build_agent_backend(
            AgentConfig(model_preset_id="codex-test"), store_root=self.root
        )
        self.assertIsInstance(backend, CodexAppServerBackend)
        self.assertEqual(backend.model, "gpt-5.6-sol")
        self.assertEqual(backend.binary, "codex")
        self.assertEqual(backend.name, "codex")

    def test_agy_preset_resolves_agy_acp_backend(self) -> None:
        backend = build_agent_backend(
            AgentConfig(model_preset_id="agy-test"), store_root=self.root
        )
        self.assertIsInstance(backend, AgyAcpBackend)
        self.assertEqual(backend.model, "gemini-4-neon-high")
        self.assertEqual(backend.binary, "agy")
        self.assertEqual(backend.name, "agy")
        self.assertEqual(
            agy_acp_argv(binary="agy"),
            ["agy", "acp", "--dangerously-skip-permissions"],
        )

    def test_unknown_preset_is_rejected(self) -> None:
        with self.assertRaises(AgentBackendError):
            build_agent_backend(
                AgentConfig(model_preset_id="nope"), store_root=self.root
            )

    def test_binary_env_override(self) -> None:
        import os
        from unittest import mock

        with mock.patch.dict(os.environ, {"MINICLAW_CODEX_BIN": "/opt/codex"}):
            backend = build_agent_backend(
                AgentConfig(model_preset_id="codex-test"), store_root=self.root
            )
        self.assertEqual(backend.binary, "/opt/codex")


if __name__ == "__main__":
    unittest.main()
