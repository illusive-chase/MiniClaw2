from __future__ import annotations

import asyncio
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from miniclaw2.domain import GateSubtype, Node, Project, ReviewTarget
from miniclaw2.events import Activity, TextDelta, Thinking, Usage
from miniclaw2.global_config import GlobalConfig, load_global_config
from miniclaw2.providers.agy import (
    AgyProvider,
    _UpdateTranslator,
    format_agy_answer,
    normalize_agy_questions,
    resolve_agy_binary,
)
from miniclaw2.providers.agy_hooks import HOOK_NAME, install_agy_hooks
from miniclaw2.providers.base import AgentProviderContext, ReviewSpec
from miniclaw2.providers.claude_native import hook_runtime
from miniclaw2.runner import _make_provider


# A scripted stand-in for ``agy acp``. It logs every request it receives to
# $FAKE_AGY_LOG and plays back the behavior selected by $FAKE_AGY_MODE.
_FAKE_AGY = r'''
import json, os, sys, time
log = open(os.environ["FAKE_AGY_LOG"], "a")
mode = os.environ.get("FAKE_AGY_MODE", "plain")
def send(msg):
    sys.stdout.write(json.dumps(msg) + "\n"); sys.stdout.flush()
def update(sid, u):
    send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": u}})
sid = None
for line in sys.stdin:
    msg = json.loads(line)
    log.write(json.dumps({"argv": sys.argv[1:], "msg": msg, "node": os.environ.get("MINICLAW_NODE_ID"), "wrapped": os.environ.get("MC_AGY_WRAPPED")}) + "\n"); log.flush()
    method, rid, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": 1, "agentInfo": {"name": "fake", "version": "9.9.9"}}})
    elif method == "session/new":
        sid = "sess-new"
        send({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": sid}})
    elif method == "session/resume":
        sid = params["sessionId"]
        send({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": sid}})
    elif method == "session/set_model":
        if params["modelId"] == "bad-model":
            send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32602, "message": "Unknown model ID: bad-model"}})
        else:
            send({"jsonrpc": "2.0", "id": rid, "result": {}})
    elif method == "session/cancel":
        send({"jsonrpc": "2.0", "id": pending, "result": {"stopReason": "cancelled"}})
    elif method == "session/prompt":
        pending = rid
        update(sid, {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "hmm"}})
        update(sid, {"sessionUpdate": "tool_call", "toolCallId": "t1", "name": "run_command", "title": "echo hi",
                     "args": {"CommandLine": "echo hi"}, "status": "in_progress"})
        update(sid, {"sessionUpdate": "tool_call_update", "toolCallId": "t1", "name": "run_command", "status": "completed",
                     "content": [{"type": "content", "content": {"type": "text", "text": "hi"}}]})
        if mode == "hang":
            continue
        if mode == "permission":
            send({"jsonrpc": "2.0", "id": "p1", "method": "session/request_permission",
                  "params": {"sessionId": sid, "options": [{"optionId": "deny", "kind": "reject_once"}, {"optionId": "ok", "kind": "allow_once"}]}})
            reply = json.loads(sys.stdin.readline())
            log.write(json.dumps({"reply": reply}) + "\n"); log.flush()
        update(sid, {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Hello "}})
        update(sid, {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "world"}})
        stop = "max_tokens" if mode == "max_tokens" else "end_turn"
        send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": stop, "usage": {
            "inputTokens": 10, "outputTokens": 5, "cachedReadTokens": 3, "cachedWriteTokens": 1}}})
        if mode == "exit_after":
            break
'''


@pytest.fixture
def fake_agy(tmp_path, monkeypatch):
    script = tmp_path / "fake_agy.py"
    script.write_text(_FAKE_AGY)
    binary = tmp_path / "agy"
    binary.write_text(f"#!/bin/sh\nexec {sys.executable} {script} \"$@\"\n")
    binary.chmod(binary.stat().st_mode | stat.S_IEXEC)
    log = tmp_path / "agy.log"
    monkeypatch.setenv("MINICLAW_AGY_BIN", str(binary))
    monkeypatch.setenv("FAKE_AGY_LOG", str(log))
    monkeypatch.setenv("FAKE_AGY_MODE", "plain")

    def requests() -> list[dict]:
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text().splitlines()]

    return requests


def _context(tmp_path, *, preset="agy-gemini-4-neon-high", session=None, gate=None, qa=False):
    async def no_gate(_request):
        raise AssertionError("unexpected gate")

    node = Node(project_id="p", prompt="do the thing", model_preset_id=preset, provider_session_id=session)
    return AgentProviderContext(
        node=node,
        project=Project(root_path=str(tmp_path), model_preset_id=preset),
        request_gate_handler=gate or no_gate,
        launch_instructions="LAUNCH",
        system_context="CTX",
    )


async def _collect(stream):
    return [event async for event in stream]


def test_make_provider_and_binary_override(monkeypatch) -> None:
    assert isinstance(_make_provider("agy"), AgyProvider)
    monkeypatch.setenv("MINICLAW_AGY_BIN", "/opt/agy")
    assert resolve_agy_binary() == "/opt/agy"


def test_run_streams_a_full_turn(tmp_path, fake_agy) -> None:
    events = asyncio.run(_collect(AgyProvider().run(_context(tmp_path))))

    kinds = [e.kind for e in events]
    assert kinds[0] == "settings" and events[0].settings == {"observed_agy_version": "9.9.9"}
    assert events[1].kind == "session" and events[1].session_id == "sess-new"
    wire = [e.event for e in events if e.kind == "event"]
    assert [type(w) for w in wire] == [Thinking, Activity, Activity, TextDelta, TextDelta, Usage]
    start, finish = wire[1], wire[2]
    assert (start.status, start.name, start.command) == ("start", "run_command", "echo hi")
    assert (finish.status, finish.result) == ("finish", "hi")
    assert "".join(w.text for w in wire if isinstance(w, TextDelta)) == "Hello world"
    usage = wire[-1]
    assert (usage.input_tokens, usage.output_tokens, usage.cache_read_tokens, usage.cache_creation_tokens) == (10, 5, 3, 1)
    assert usage.final is True
    assert kinds[-1] == "done" and events[-1].final_state is None

    log = fake_agy()
    assert log[0]["argv"] == ["acp", "--dangerously-skip-permissions"]
    methods = [entry["msg"]["method"] for entry in log]
    assert methods == ["initialize", "session/new", "session/set_model", "session/prompt"]
    new = log[1]["msg"]["params"]
    assert new["cwd"] == str(tmp_path.resolve())
    assert new["_meta"]["antigravity"]["systemPrompt"]["append"] == "LAUNCH\n\n---\n\nCTX"
    assert "additionalDirectories" not in new
    assert log[2]["msg"]["params"]["modelId"] == "gemini-4-neon-high"
    assert log[3]["msg"]["params"]["prompt"] == [{"type": "text", "text": "do the thing"}]
    assert all(entry["node"] for entry in log)


def test_resume_uses_session_resume(tmp_path, fake_agy) -> None:
    events = asyncio.run(_collect(AgyProvider().run(_context(tmp_path, session="old-sess"))))
    assert [e.session_id for e in events if e.kind == "session"] == ["old-sess"]
    resume = fake_agy()[1]["msg"]
    assert resume["method"] == "session/resume"
    assert resume["params"]["sessionId"] == "old-sess"
    assert events[-1].kind == "done"


def test_skill_root_is_passed_as_additional_directory(tmp_path, fake_agy) -> None:
    context = _context(tmp_path)
    context.skill_materialization = type("M", (), {"root": tmp_path / "agy-skills"})()
    asyncio.run(_collect(AgyProvider().run(context)))
    assert fake_agy()[1]["msg"]["params"]["additionalDirectories"] == [str(tmp_path / "agy-skills")]


def test_unknown_model_is_a_clear_error(tmp_path, fake_agy, monkeypatch) -> None:
    monkeypatch.setattr(
        "miniclaw2.providers.agy._resolve_model", lambda _context: "bad-model"
    )
    events = asyncio.run(_collect(AgyProvider().run(_context(tmp_path))))
    assert events[-1].kind == "error"
    assert "bad-model" in events[-1].error
    assert "session/prompt" not in [entry["msg"]["method"] for entry in fake_agy()]


def test_non_end_turn_stop_reason_is_an_error(tmp_path, fake_agy, monkeypatch) -> None:
    monkeypatch.setenv("FAKE_AGY_MODE", "max_tokens")
    events = asyncio.run(_collect(AgyProvider().run(_context(tmp_path))))
    assert events[-1].kind == "error"
    assert "max_tokens" in events[-1].error


def test_process_exit_after_response_still_completes(tmp_path, fake_agy, monkeypatch) -> None:
    monkeypatch.setenv("FAKE_AGY_MODE", "exit_after")
    events = asyncio.run(_collect(AgyProvider().run(_context(tmp_path))))
    assert events[-1].kind == "done"


def test_permission_requests_are_allowed(tmp_path, fake_agy, monkeypatch) -> None:
    monkeypatch.setenv("FAKE_AGY_MODE", "permission")
    events = asyncio.run(_collect(AgyProvider().run(_context(tmp_path))))
    assert events[-1].kind == "done"
    reply = next(entry["reply"] for entry in fake_agy() if "reply" in entry)
    assert reply["id"] == "p1"
    assert reply["result"] == {"outcome": {"outcome": "selected", "optionId": "ok"}}


def test_interrupt_cancels_the_turn(tmp_path, fake_agy, monkeypatch) -> None:
    monkeypatch.setenv("FAKE_AGY_MODE", "hang")
    provider = AgyProvider()

    async def scenario():
        events = []
        async for event in provider.run(_context(tmp_path)):
            events.append(event)
            if isinstance(event.event, Activity) and event.event.status == "finish":
                await provider.interrupt()
        return events

    events = asyncio.run(asyncio.wait_for(scenario(), timeout=20))
    assert events[-1].kind == "done" and events[-1].final_state == "cancelled"
    cancel = [entry["msg"] for entry in fake_agy() if entry["msg"].get("method") == "session/cancel"]
    assert cancel == [{"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": "sess-new"}}]


def test_env_wrapper_script_is_sourced_before_agy(tmp_path, fake_agy) -> None:
    from miniclaw2.agy_env import AgyEnvConfig, save_agy_env

    script = tmp_path / "agy-env.sh"
    script.write_text("export MC_AGY_WRAPPED=yes\n", encoding="utf-8")
    store = tmp_path / "store"
    store.mkdir()
    save_agy_env(store, AgyEnvConfig(enabled=True, script_path=str(script)))
    context = _context(tmp_path)
    context.store_root = store
    events = asyncio.run(_collect(AgyProvider().run(context)))
    assert events[-1].kind == "done"
    assert {entry["wrapped"] for entry in fake_agy()} == {"yes"}


def test_missing_env_wrapper_script_fails_the_node(tmp_path, fake_agy) -> None:
    from miniclaw2.agy_env import AgyEnvConfig, save_agy_env

    store = tmp_path / "store"
    store.mkdir()
    save_agy_env(store, AgyEnvConfig(enabled=True, script_path=str(tmp_path / "gone.sh")))
    context = _context(tmp_path)
    context.store_root = store
    events = asyncio.run(_collect(AgyProvider().run(context)))
    assert [e.kind for e in events] == ["error"]
    assert "不存在" in events[0].error
    assert fake_agy() == []


def test_review_is_unsupported(tmp_path) -> None:
    spec = ReviewSpec(target=ReviewTarget(type="uncommitted"))
    events = asyncio.run(_collect(AgyProvider().run_review(_context(tmp_path), spec)))
    assert [e.kind for e in events] == ["error"]


def test_code_review_preset_cannot_be_agy(tmp_path) -> None:
    config = load_global_config(tmp_path).model_dump()
    config["code_review"]["model_preset_id"] = "agy-gemini-4-neon-high"
    with pytest.raises(ValueError, match="code review does not support the agy provider"):
        GlobalConfig.model_validate(config)


def test_question_normalization_and_answer_text() -> None:
    questions = normalize_agy_questions([
        {"question": "Color?", "options": ["red", "blue"], "is_multi_select": False},
        {"question": "Checks?", "options": ["lint", "tests"], "is_multi_select": True},
        {"question": "  "},
        "junk",
    ])
    assert questions == [
        {"id": "q1", "question": "Color?", "options": [{"label": "red"}, {"label": "blue"}], "multiSelect": False},
        {"id": "q2", "question": "Checks?", "options": [{"label": "lint"}, {"label": "tests"}], "multiSelect": True},
    ]
    text = format_agy_answer(
        {"response": {"answers": {"q1": {"answers": ["blue"]}, "q2": {"answers": ["lint", "tests"]}}}},
        questions,
    )
    assert "Q: Color?\nA: blue" in text
    assert "Q: Checks?\nA: lint, tests" in text
    assert "(no answer)" in format_agy_answer({}, questions)


def test_ask_question_dispatch_opens_a_gate_for_the_own_session(tmp_path) -> None:
    gates = []

    async def gate(request):
        gates.append(request)
        return {"response": {"answers": {"q1": {"answers": ["blue"]}}}}

    provider = AgyProvider()
    provider._session_ids = {"sess-new"}
    context = _context(tmp_path, gate=gate)
    payload = {
        "hookEventName": "PreToolUse",
        "conversationId": "sess-new",
        "toolCall": {"id": "call-1", "name": "ask_question",
                     "args": {"questions": [{"question": "Color?", "options": ["red", "blue"]}]}},
    }
    directive = asyncio.run(provider._dispatch_ask(payload, context))
    assert directive["decision"] == "deny"
    assert "A: blue" in directive["reason"]
    assert gates[0].subtype is GateSubtype.ASK_USER
    assert gates[0].tool_name == "ask_question"
    assert gates[0].provider_request_id == "call-1"
    assert gates[0].tool_input["questions"][0]["options"] == [{"label": "red"}, {"label": "blue"}]

    # A nested agy inheriting MINICLAW_NODE_ID must not reach the gate.
    stranger = {**payload, "conversationId": "someone-else"}
    assert asyncio.run(provider._dispatch_ask(stranger, context)) == {}
    other_tool = {**payload, "toolCall": {"name": "run_command", "args": {}}}
    assert asyncio.run(provider._dispatch_ask(other_tool, context)) == {}
    assert len(gates) == 1


def test_denied_ask_question_is_shown_as_finished() -> None:
    translator = _UpdateTranslator()
    translator.translate({"method": "session/update", "params": {"update": {
        "sessionUpdate": "tool_call", "toolCallId": "a", "name": "ask_question", "args": {}, "status": "in_progress"}}})
    [event] = translator.translate({"method": "session/update", "params": {"update": {
        "sessionUpdate": "tool_call_update", "toolCallId": "a", "name": "ask_question", "status": "failed",
        "rawOutput": "tool call denied by pre-tool hook: answered"}}})
    assert event.event.status == "finish"


def test_dispatcher_is_registered_only_while_running(tmp_path, fake_agy) -> None:
    provider = AgyProvider()
    context = _context(tmp_path)
    seen = []

    async def scenario():
        async for event in provider.run(context):
            seen.append(hook_runtime.get_ask_dispatcher(context.node.id) is not None)

    asyncio.run(scenario())
    assert all(seen)
    assert hook_runtime.get_ask_dispatcher(context.node.id) is None


def test_install_hooks_preserves_other_entries_and_is_idempotent(tmp_path) -> None:
    target = tmp_path / "hooks.json"
    target.write_text(json.dumps({"mine": {"Stop": [{"command": "true"}]}}))
    install_agy_hooks(tmp_path)
    first = target.read_text()
    install_agy_hooks(tmp_path)
    assert target.read_text() == first
    hooks = json.loads(first)
    assert hooks["mine"] == {"Stop": [{"command": "true"}]}
    [group] = hooks[HOOK_NAME]["PreToolUse"]
    assert group["matcher"] == "ask_question"
    [entry] = group["hooks"]
    assert entry["timeout"] > 3600
    assert (tmp_path / "miniclaw2" / "agy_hook_bridge.py").is_file()


def test_install_hooks_refuses_to_clobber_an_unparseable_file(tmp_path) -> None:
    (tmp_path / "hooks.json").write_text("{not json")
    with pytest.raises(ValueError):
        install_agy_hooks(tmp_path)
    assert (tmp_path / "hooks.json").read_text() == "{not json"


def _run_bridge(payload, env) -> subprocess.CompletedProcess:
    bridge = Path(__file__).resolve().parents[1] / "miniclaw2" / "agy_hook_bridge.py"
    return subprocess.run(
        [sys.executable, str(bridge)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env={k: v for k, v in env.items()},
        timeout=10,
    )


def test_bridge_passes_through_outside_miniclaw() -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("MINICLAW_")}
    result = _run_bridge({"hookEventName": "PreToolUse", "toolCall": {"name": "ask_question"}}, env)
    assert result.returncode == 0 and result.stdout == ""


def test_bridge_round_trips_through_the_hook_endpoint(tmp_path) -> None:
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    received = {}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            received["auth"] = self.headers["Authorization"]
            received["body"] = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            body = json.dumps({"decision": "deny", "reason": "A: blue"}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.handle_request, daemon=True).start()
    env = {
        **os.environ,
        "MINICLAW_HOOK_URL": f"http://127.0.0.1:{server.server_port}/hook/ask",
        "MINICLAW_HOOK_TOKEN": "tok",
        "MINICLAW_NODE_ID": "node-1",
    }
    payload = {"hookEventName": "PreToolUse", "conversationId": "c", "toolCall": {"name": "ask_question"}}
    result = _run_bridge(payload, env)
    server.server_close()
    assert json.loads(result.stdout) == {"decision": "deny", "reason": "A: blue"}
    assert received["auth"] == "Bearer tok"
    assert received["body"] == {"node_id": "node-1", "payload": payload}
