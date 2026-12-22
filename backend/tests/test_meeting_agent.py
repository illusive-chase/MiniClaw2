"""Single meeting agent: tools, effort tiers, CLI argv/decoders, backend resolution."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from miniclaw2.global_config import GlobalConfig, save_global_config
from miniclaw2.meeting.adapters.memory import MemoryPort
from miniclaw2.meeting.brain.agent import (
    AgyAcpBackend,
    AgentBackendError,
    ClaudeCliBackend,
    ClaudeStreamDecoder,
    CodexCliBackend,
    CodexStreamDecoder,
    FakeAgentBackend,
    MeetingAgent,
    agy_acp_argv,
    agy_update_text,
    build_agent_backend,
    claude_stream_argv,
    claude_user_message_line,
    codex_exec_argv,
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

    def test_history_is_bounded(self) -> None:
        agent = MeetingAgent(
            self.coordinator, self.backend, max_history_messages=2
        )
        for i in range(5):
            run(agent.respond(f"msg {i}"))
        self.assertLessEqual(len(agent.history), 2)


class ClaudeCliTests(unittest.TestCase):
    def test_argv_pins_tool_less_streaming_and_effort(self) -> None:
        argv = claude_stream_argv(
            binary="claude",
            model="claude-opus-4-8[1m]",
            effort="low",
            system_prompt="SYS",
        )
        self.assertEqual(argv[0], "claude")
        self.assertIn("-p", argv)
        self.assertIn("--output-format", argv)
        self.assertEqual(argv[argv.index("--output-format") + 1], "stream-json")
        self.assertIn("--input-format", argv)
        self.assertEqual(argv[argv.index("--input-format") + 1], "stream-json")
        tools_index = argv.index("--tools")
        self.assertEqual(argv[tools_index + 1], "")
        self.assertIn("--strict-mcp-config", argv)
        self.assertIn("--no-session-persistence", argv)
        self.assertIn("--disable-slash-commands", argv)
        self.assertEqual(argv[argv.index("--model") + 1], "claude-opus-4-8[1m]")
        self.assertEqual(argv[argv.index("--effort") + 1], "low")
        self.assertEqual(argv[argv.index("--system-prompt") + 1], "SYS")

    def test_argv_omits_empty_model_and_effort(self) -> None:
        argv = claude_stream_argv(
            binary="claude", model="", effort="", system_prompt=""
        )
        self.assertNotIn("--model", argv)
        self.assertNotIn("--effort", argv)
        self.assertNotIn("--system-prompt", argv)

    def test_user_message_line_is_stream_json(self) -> None:
        payload = json.loads(claude_user_message_line("你好"))
        self.assertEqual(payload["type"], "user")
        self.assertEqual(payload["message"]["role"], "user")
        self.assertEqual(payload["message"]["content"][0]["text"], "你好")

    def test_decoder_streams_text_deltas_and_skips_duplicate_result(self) -> None:
        decoder = ClaudeStreamDecoder()
        delta = {
            "type": "stream_event",
            "event": {
                "type": "content_block_delta",
                "delta": {"type": "text_delta", "text": "你好"},
            },
        }
        chunks = decoder.feed_line(json.dumps(delta))
        self.assertEqual([(c.kind, c.text) for c in chunks], [("text", "你好")])
        result = decoder.feed_line(json.dumps({
            "type": "result", "is_error": False, "result": "你好",
        }))
        self.assertEqual(result, [])

    def test_decoder_emits_final_result_when_not_streamed(self) -> None:
        decoder = ClaudeStreamDecoder()
        chunks = decoder.feed_line(json.dumps({
            "type": "result", "is_error": False, "result": "完整回答",
        }))
        self.assertEqual([(c.kind, c.text) for c in chunks], [("text", "完整回答")])

    def test_decoder_reports_errors_and_ignores_garbage(self) -> None:
        decoder = ClaudeStreamDecoder()
        self.assertEqual(decoder.feed_line("not json"), [])
        self.assertEqual(decoder.feed_line("[]"), [])
        chunks = decoder.feed_line(json.dumps({
            "type": "result", "is_error": True, "result": "auth failed",
        }))
        self.assertEqual([(c.kind, c.text) for c in chunks], [("error", "auth failed")])


class CodexCliTests(unittest.TestCase):
    def test_argv_locks_down_sandbox_and_sets_effort(self) -> None:
        argv = codex_exec_argv(binary="codex", model="gpt-5.6-sol", effort="high")
        self.assertEqual(argv[:2], ["codex", "exec"])
        self.assertIn("--json", argv)
        self.assertIn("--ephemeral", argv)
        self.assertIn("--skip-git-repo-check", argv)
        self.assertEqual(argv[argv.index("--sandbox") + 1], "read-only")
        self.assertEqual(argv[argv.index("--model") + 1], "gpt-5.6-sol")
        index = argv.index("-c")
        self.assertEqual(argv[index + 1], 'model_reasoning_effort="high"')
        self.assertEqual(argv[-1], "-")

    def test_agent_message_items_without_duplicates(self) -> None:
        decoder = CodexStreamDecoder()
        first = decoder.feed_line(json.dumps({
            "type": "item.completed",
            "item": {"type": "agent_message", "text": "好的"},
        }))
        self.assertEqual([(c.kind, c.text) for c in first], [("text", "好的")])
        # Same text again is a duplicate event, not new speech.
        self.assertEqual(decoder.feed_line(json.dumps({
            "type": "item.completed",
            "item": {"type": "agent_message", "text": "好的"},
        })), [])
        grown = decoder.feed_line(json.dumps({
            "type": "item.updated",
            "item": {"type": "agent_message", "text": "好的，继续"},
        }))
        self.assertEqual([(c.kind, c.text) for c in grown], [("text", "，继续")])

    def test_error_and_turn_failed_events(self) -> None:
        decoder = CodexStreamDecoder()
        self.assertEqual(
            [(c.kind, c.text) for c in decoder.feed_line(json.dumps({
                "type": "error", "message": "boom",
            }))],
            [("error", "boom")],
        )
        self.assertEqual(
            [(c.kind, c.text) for c in decoder.feed_line(json.dumps({
                "type": "turn.failed", "error": {"message": "no auth"},
            }))],
            [("error", "no auth")],
        )
        self.assertEqual(decoder.feed_line("garbage"), [])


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

        self.assertEqual(run(collect()), [("text", "你好")])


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
        self.assertIsInstance(backend, ClaudeCliBackend)
        self.assertEqual(backend.model, "claude-opus-4-8[1m]")
        self.assertEqual(backend.binary, "claude")
        self.assertEqual(backend.name, "claude")

    def test_codex_preset_resolves_codex_cli_backend(self) -> None:
        backend = build_agent_backend(
            AgentConfig(model_preset_id="codex-test"), store_root=self.root
        )
        self.assertIsInstance(backend, CodexCliBackend)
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
