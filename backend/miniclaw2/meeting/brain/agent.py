"""The single meeting agent: conversation and draft authoring in one agent.

There is no separate execution brain. One agent — a Claude Code or Codex CLI
turn, or a scripted fake in tests — receives the spoken utterance, answers in
natural language, and calls the coordinator's tools itself. The manual
``AgentConfig.effort`` tier maps to the provider's thinking-effort flag
(``fast → low``, ``standard → medium``, ``deep → high``).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol
from uuid import uuid4

from ...codex_env import load_codex_env
from ...events import TextDelta
from ...global_config import miniclaw_home
from ...providers.claude_native import ClaudeNativeError, ClaudeNativeSession
from ...providers.claude_native.ask_payload import deny_ask_directive
from ...providers.codex import _CodexJsonRpcClient
from ..config import AgentConfig, EffortLevel
from .coordinator import MeetingCoordinator
from .prompts import meeting_prompt
from .tools import ToolCall, ToolProtocolParser

logger = logging.getLogger(__name__)

TextCallback = Callable[[str], Awaitable[None]]
ToolCallback = Callable[[dict[str, Any]], Awaitable[None]]

EFFORT_BY_LEVEL: dict[str, str] = {
    "fast": "low",
    "standard": "medium",
    "deep": "high",
}


class AgentBackendError(RuntimeError):
    """The meeting agent backend could not run a turn."""


def effort_for_level(level: EffortLevel | str) -> str:
    try:
        return EFFORT_BY_LEVEL[level]
    except KeyError as exc:
        raise AgentBackendError(f"unsupported effort level: {level!r}") from exc


# ---------------------------------------------------------------- chunks ---


@dataclass(frozen=True)
class AgentChunk:
    """One item from a backend turn stream.

    ``kind`` is ``"text"`` for streamed assistant text, ``"error"`` for a
    failure, and exactly one terminal marker per turn: ``"done"`` on success
    or ``"cancelled"`` when the provider reported the turn was interrupted.
    Trailing tool lines are only parsed after ``"done"``.
    """

    kind: Literal["text", "error", "done", "cancelled"]
    text: str = ""


class AgentBackend(Protocol):
    def stream_turn(
        self, *, system_prompt: str, prompt: str, effort: str
    ) -> AsyncIterator[AgentChunk]: ...

    async def close(self) -> None: ...


@dataclass
class FakeAgentBackend:
    """Scripted backend for offline tests (no CLI, no network)."""

    script: list[str] = field(default_factory=list)
    default_reply: str = "好的。"
    chunk_size: int | None = None
    calls: list[dict[str, str]] = field(default_factory=list)
    closed: bool = False
    name: str = "fake"

    async def stream_turn(
        self, *, system_prompt: str, prompt: str, effort: str
    ) -> AsyncIterator[AgentChunk]:
        self.calls.append(
            {"system_prompt": system_prompt, "prompt": prompt, "effort": effort}
        )
        reply = self.script.pop(0) if self.script else self.default_reply
        if self.chunk_size and self.chunk_size > 0:
            for index in range(0, len(reply), self.chunk_size):
                yield AgentChunk("text", reply[index:index + self.chunk_size])
        elif reply:
            yield AgentChunk("text", reply)
        yield AgentChunk("done")

    async def close(self) -> None:
        self.closed = True


# -------------------------------------------------------- claude native ---


async def _deny_ask(_payload: dict[str, Any]) -> dict[str, Any]:
    """The meeting brain has no interactive question UI; refuse cleanly."""
    return deny_ask_directive(
        "会议模式不能弹窗提问；请直接用文字询问用户，或调用会议工具。"
    )


@dataclass
class ClaudeNativeBackend:
    """Meeting brain over the same PTY native Claude Code session the
    node runner uses (interactive TUI, not ``claude -p``).

    Each turn is one native session: the TUI is driven over a PTY with
    tools disabled and the meeting prompt as the system prompt, and the
    assistant text streams from the CLI's JSONL transcript. The node
    runner's hook routes must be served by the process that owns this
    backend (the standalone meeting process installs them).
    """

    model: str = ""
    binary: str | None = None
    name: str = "claude"
    provider: str = "claude"
    _session: Any = field(default=None, repr=False)
    _closed: bool = False
    _node_id: str = field(default_factory=lambda: "meeting-" + uuid4().hex)

    async def stream_turn(
        self, *, system_prompt: str, prompt: str, effort: str
    ) -> AsyncIterator[AgentChunk]:
        if self._closed:
            yield AgentChunk("error", "meeting brain backend is closed")
            return
        cwd = tempfile.mkdtemp(prefix="miniclaw2-meeting-")
        session = ClaudeNativeSession(
            provider=self.provider,
            cwd=cwd,
            node_id=self._node_id,
            project_id="meeting",
            ask_dispatcher=_deny_ask,
            model=self.model or None,
            effort=effort or None,
            system_prompt_append=system_prompt,
            binary=self.binary,
            tools_disabled=True,
            replace_system_prompt=True,
        )
        self._session = session
        try:
            await session.start()
            result = await session.send(prompt)
            if not result.submitted:
                yield AgentChunk(
                    "error",
                    "claude submit failed: "
                    + (result.failure_reason or "unknown reason"),
                )
                return
            async for event in session.stream_events():
                if event.kind == "event" and isinstance(event.event, TextDelta):
                    if event.event.text:
                        yield AgentChunk("text", event.event.text)
                elif event.kind == "error":
                    yield AgentChunk(
                        "error", event.error or f"{self.name} provider error"
                    )
                    return
                elif event.kind == "done":
                    if getattr(event, "final_state", None) == "cancelled":
                        yield AgentChunk("cancelled")
                    else:
                        yield AgentChunk("done")
                    return
        except ClaudeNativeError as exc:
            yield AgentChunk("error", str(exc))
        except asyncio.CancelledError:
            try:
                await session.interrupt()
            except Exception:  # noqa: BLE001
                pass
            raise
        except Exception as exc:  # noqa: BLE001
            logger.exception("meeting native claude turn failed")
            yield AgentChunk("error", str(exc))
        finally:
            self._session = None
            try:
                await session.close()
            except Exception:  # noqa: BLE001
                logger.debug("closing meeting claude session failed", exc_info=True)
            shutil.rmtree(cwd, ignore_errors=True)

    async def close(self) -> None:
        self._closed = True
        session = self._session
        self._session = None
        if session is not None:
            try:
                await session.close()
            except Exception:  # noqa: BLE001
                pass


# ------------------------------------------------------ codex app-server ---


def _codex_notification_text(message: dict[str, Any]) -> str:
    if message.get("method") != "item/agentMessage/delta":
        return ""
    params = message.get("params")
    if not isinstance(params, dict):
        return ""
    delta = params.get("delta")
    return delta if isinstance(delta, str) else ""


def _codex_server_reply(method: str) -> dict[str, Any]:
    """Answer a server request without granting anything (read-only turn)."""
    if method in {"item/commandExecution/requestApproval", "execCommandApproval"}:
        return {"decision": "decline"}
    if method in {"item/fileChange/requestApproval", "applyPatchApproval"}:
        return {"decision": "decline"}
    if method == "item/permissions/requestApproval":
        return {"permissions": {}, "scope": "turn", "strictAutoReview": True}
    if method == "item/tool/requestUserInput":
        return {"answers": {}}
    return {"decision": "decline"}


@dataclass
class CodexAppServerBackend:
    """Meeting brain over ``codex app-server`` (the node runner's protocol).

    Each turn starts one read-only ephemeral thread with the meeting prompt
    as ``developerInstructions`` and streams ``item/agentMessage/delta``
    notifications. ``codex exec`` is deliberately not used: the node runner
    only speaks to the app server.
    """

    model: str = ""
    model_provider: str | None = None
    service_tier: str | None = None
    binary: str = "codex"
    name: str = "codex"
    store_root: Path | None = None
    _closed: bool = False

    async def stream_turn(
        self, *, system_prompt: str, prompt: str, effort: str
    ) -> AsyncIterator[AgentChunk]:
        if self._closed:
            yield AgentChunk("error", "meeting brain backend is closed")
            return
        cwd = tempfile.mkdtemp(prefix="miniclaw2-meeting-")
        env_script = load_codex_env(
            miniclaw_home(self.store_root)
        ).resolved_script()
        try:
            async with _CodexJsonRpcClient(
                cwd=cwd,
                env_script=env_script,
                binary=self.binary,
            ) as client:
                await client.initialize()
                thread_params: dict[str, Any] = {
                    "cwd": cwd,
                    "sandbox": "read-only",
                    "approvalPolicy": "never",
                    "ephemeral": True,
                }
                if self.model:
                    thread_params["model"] = self.model
                if self.model_provider:
                    thread_params["modelProvider"] = self.model_provider
                if self.service_tier:
                    thread_params["serviceTier"] = self.service_tier
                if system_prompt:
                    thread_params["developerInstructions"] = system_prompt
                started = await client.request("thread/start", thread_params)
                thread_id = (started.get("thread") or {}).get("id")
                if not thread_id:
                    yield AgentChunk(
                        "error", f"codex thread/start returned no thread id: {started}"
                    )
                    return
                turn_params: dict[str, Any] = {
                    "threadId": thread_id,
                    "input": [
                        {"type": "text", "text": prompt, "text_elements": []}
                    ],
                }
                if effort:
                    turn_params["effort"] = effort
                turn = await client.request("turn/start", turn_params)
                turn_id = (turn.get("turn") or {}).get("id")
                if not turn_id:
                    yield AgentChunk(
                        "error", f"codex turn/start returned no turn id: {turn}"
                    )
                    return
                while True:
                    message = await client.receive()
                    method = message.get("method")
                    params = message.get("params") or {}
                    if "id" in message and method:
                        await client.respond(
                            message["id"],
                            _codex_server_reply(str(method)),
                        )
                        continue
                    text = _codex_notification_text(message)
                    if text:
                        yield AgentChunk("text", text)
                        continue
                    if method == "turn/completed":
                        status = (params.get("turn") or {}).get("status")
                        if status == "failed":
                            raw = (params.get("turn") or {}).get("error") or {}
                            detail = (
                                raw.get("message")
                                if isinstance(raw, dict)
                                else str(raw)
                            )
                            yield AgentChunk(
                                "error", str(detail or "codex turn failed")
                            )
                        elif status == "interrupted":
                            yield AgentChunk("cancelled")
                        else:
                            yield AgentChunk("done")
                        return
                    if method == "error":
                        raw = params.get("error") or {}
                        detail = (
                            raw.get("message")
                            if isinstance(raw, dict)
                            else str(raw)
                        )
                        if params.get("willRetry") is True:
                            continue
                        yield AgentChunk(
                            "error", str(detail or "codex CLI error")
                        )
                        return
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.exception("meeting codex app-server turn failed")
            yield AgentChunk("error", str(exc))
        finally:
            shutil.rmtree(cwd, ignore_errors=True)

    async def close(self) -> None:
        self._closed = True


# ------------------------------------------------------------- agy CLI ---


AGY_PROTOCOL_VERSION = 1
_AGY_BUFFER_LIMIT = 16 * 1024 * 1024


def agy_acp_argv(*, binary: str) -> list[str]:
    return [binary, "acp", "--dangerously-skip-permissions"]


def agy_update_text(message: dict[str, Any]) -> str:
    """Extract assistant text from an ACP ``session/update`` notification."""
    if message.get("method") != "session/update":
        return ""
    params = message.get("params")
    update = params.get("update") if isinstance(params, dict) else None
    if not isinstance(update, dict):
        return ""
    if update.get("sessionUpdate") != "agent_message_chunk":
        return ""
    content = update.get("content")
    if isinstance(content, dict) and content.get("type") == "text":
        return str(content.get("text") or "")
    return ""


@dataclass
class AgyAcpBackend:
    """Meeting brain over the Antigravity CLI's ACP stdio protocol.

    Each turn is one ``agy acp`` process: ``initialize`` → ``session/new``
    (system prompt appended through ``_meta``) → optional
    ``session/set_model`` → ``session/prompt``. ``session/update``
    notifications stream assistant text; the prompt response ends the turn.
    Effort tiers are carried by the preset's model id (for example
    ``gemini-4-neon-high``), so the ``effort`` argument is not forwarded.
    """

    model: str = ""
    binary: str = "agy"
    name: str = "agy"
    _proc: Any = field(default=None, repr=False)
    _closed: bool = False

    async def stream_turn(
        self, *, system_prompt: str, prompt: str, effort: str
    ) -> AsyncIterator[AgentChunk]:
        del effort
        cwd = tempfile.mkdtemp(prefix="miniclaw2-meeting-")
        stderr_task: asyncio.Task[bytes] | None = None
        try:
            try:
                proc = await asyncio.create_subprocess_exec(
                    *agy_acp_argv(binary=self.binary),
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    cwd=cwd,
                    limit=_AGY_BUFFER_LIMIT,
                )
            except FileNotFoundError as exc:
                raise AgentBackendError(
                    f"meeting agent CLI not found: {self.binary}"
                ) from exc
            self._proc = proc
            if proc.stderr is not None:
                stderr_task = asyncio.create_task(proc.stderr.read())
            try:
                async for chunk in self._run_turn(
                    proc,
                    cwd=cwd,
                    system_prompt=system_prompt,
                    prompt=prompt,
                ):
                    yield chunk
            except asyncio.CancelledError:
                if proc.returncode is None:
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                    try:
                        await proc.wait()
                    except Exception:  # noqa: BLE001
                        pass
                raise
            except (AgentBackendError, OSError, RuntimeError) as exc:
                if proc.returncode is None:
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                    try:
                        await proc.wait()
                    except Exception:  # noqa: BLE001
                        pass
                detail = ""
                if stderr_task is not None:
                    try:
                        raw = await asyncio.wait_for(
                            asyncio.shield(stderr_task), timeout=1.0
                        )
                        detail = raw.decode("utf-8", errors="replace").strip()[-500:]
                    except Exception:  # noqa: BLE001
                        detail = ""
                yield AgentChunk("error", detail or str(exc))
        finally:
            if stderr_task is not None and not stderr_task.done():
                stderr_task.cancel()
                await asyncio.gather(stderr_task, return_exceptions=True)
            self._proc = None
            shutil.rmtree(cwd, ignore_errors=True)

    async def _run_turn(
        self,
        proc: Any,
        *,
        cwd: str,
        system_prompt: str,
        prompt: str,
    ) -> AsyncIterator[AgentChunk]:
        next_id = 1

        async def request(method: str, params: dict[str, Any]) -> dict[str, Any]:
            nonlocal next_id
            req_id = next_id
            next_id += 1
            await self._send(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": method,
                    "params": params,
                },
            )
            while True:
                message = await self._read_message(proc)
                if "method" in message and "id" in message:
                    await self._answer_request(proc, message)
                    continue
                if "method" in message:
                    continue
                if message.get("id") != req_id:
                    continue
                error = message.get("error")
                if error is not None:
                    if isinstance(error, dict):
                        raise AgentBackendError(str(error.get("message") or error))
                    raise AgentBackendError(str(error))
                result = message.get("result")
                return result if isinstance(result, dict) else {}

        await request(
            "initialize",
            {
                "protocolVersion": AGY_PROTOCOL_VERSION,
                "clientCapabilities": {},
                "clientInfo": {"name": "miniclaw2-meeting", "version": "0.1.0"},
            },
        )
        params: dict[str, Any] = {"cwd": cwd, "mcpServers": []}
        if system_prompt:
            params["_meta"] = {
                "antigravity": {"systemPrompt": {"append": system_prompt}}
            }
        started = await request("session/new", params)
        session_id = started.get("sessionId")
        if not isinstance(session_id, str) or not session_id:
            raise AgentBackendError(f"agy did not return a session id: {started}")
        if self.model:
            await request(
                "session/set_model",
                {"sessionId": session_id, "modelId": self.model},
            )

        prompt_id = next_id
        next_id += 1
        await self._send(
            proc,
            {
                "jsonrpc": "2.0",
                "id": prompt_id,
                "method": "session/prompt",
                "params": {
                    "sessionId": session_id,
                    "prompt": [{"type": "text", "text": prompt}],
                },
            },
        )
        while True:
            message = await self._read_message(proc)
            if "method" in message and "id" in message:
                await self._answer_request(proc, message)
                continue
            if "method" in message:
                text = agy_update_text(message)
                if text:
                    yield AgentChunk("text", text)
                continue
            if message.get("id") != prompt_id:
                continue
            error = message.get("error")
            if error is not None:
                detail = error.get("message") if isinstance(error, dict) else error
                yield AgentChunk("error", str(detail or "agy turn failed"))
                return
            result = message.get("result")
            result = result if isinstance(result, dict) else {}
            stop_reason = result.get("stopReason")
            if stop_reason == "cancelled":
                yield AgentChunk("cancelled")
                return
            if stop_reason in {"end_turn", None}:
                yield AgentChunk("done")
                return
            yield AgentChunk("error", f"agy turn stopped: {stop_reason}")
            return

    async def _send(self, proc: Any, payload: dict[str, Any]) -> None:
        assert proc.stdin is not None
        proc.stdin.write(
            (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        )
        await proc.stdin.drain()

    async def _read_message(self, proc: Any) -> dict[str, Any]:
        assert proc.stdout is not None
        while True:
            line = await proc.stdout.readline()
            if not line:
                raise AgentBackendError("agy acp exited before the turn finished")
            text = line.decode("utf-8", errors="replace").strip()
            if not text:
                continue
            try:
                message = json.loads(text)
            except json.JSONDecodeError:
                continue
            if isinstance(message, dict):
                return message

    async def _answer_request(
        self, proc: Any, message: dict[str, Any]
    ) -> None:
        method = message.get("method")
        params = message.get("params")
        params = params if isinstance(params, dict) else {}
        if method == "session/request_permission":
            options = params.get("options") or []
            chosen = next(
                (
                    option.get("optionId")
                    for option in options
                    if isinstance(option, dict)
                    and str(option.get("kind", "")).startswith("allow")
                ),
                None,
            )
            outcome = (
                {"outcome": "selected", "optionId": chosen}
                if chosen
                else {"outcome": "cancelled"}
            )
            reply: dict[str, Any] = {
                "jsonrpc": "2.0",
                "id": message["id"],
                "result": {"outcome": outcome},
            }
        else:
            reply = {
                "jsonrpc": "2.0",
                "id": message["id"],
                "error": {
                    "code": -32601,
                    "message": f"MiniClaw2 does not implement {method}",
                },
            }
        await self._send(proc, reply)

    async def close(self) -> None:
        self._closed = True
        proc = self._proc
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            try:
                await proc.wait()
            except Exception:  # noqa: BLE001
                pass


# ------------------------------------------------------------ resolution ---


def build_agent_backend(
    config: AgentConfig, *, store_root: Path | None = None
) -> AgentBackend:
    """Resolve the project model preset into a Claude Code / Codex CLI backend."""
    from miniclaw2.model_catalog import default_model_preset_id, get_model_preset

    preset_id = (config.model_preset_id or "").strip() or default_model_preset_id(
        store_root=store_root
    )
    try:
        preset = get_model_preset(preset_id, store_root=store_root)
    except (ValueError, StopIteration) as exc:
        raise AgentBackendError(
            f"cannot resolve meeting agent model preset {preset_id!r}: {exc}"
        ) from exc
    if preset.status != "active":
        raise AgentBackendError(
            f"meeting agent cannot use compatibility-only preset {preset_id!r}"
        )
    provider = preset.provider
    if provider in ("claude", "tclaude"):
        binary = os.environ.get(f"MINICLAW_{provider.upper()}_BIN") or None
        return ClaudeNativeBackend(
            model=preset.model,
            binary=binary,
            name=provider,
            provider=provider,
        )
    if provider == "codex":
        binary = os.environ.get("MINICLAW_CODEX_BIN") or "codex"
        return CodexAppServerBackend(
            model=preset.model,
            model_provider=preset.model_provider,
            service_tier=preset.service_tier,
            binary=binary,
            store_root=store_root,
        )
    if provider == "agy":
        binary = os.environ.get("MINICLAW_AGY_BIN") or "agy"
        return AgyAcpBackend(model=preset.model, binary=binary)
    raise AgentBackendError(
        "meeting agent supports claude/tclaude/codex/agy presets; "
        f"preset {preset_id!r} uses provider {provider!r}"
    )


# --------------------------------------------------------------- the agent ---


@dataclass
class AgentTurnResult:
    spoken: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    tool_results: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None
    cancelled: bool = False


class MeetingAgent:
    """One agent session: history, tool dispatch and spoken output."""

    def __init__(
        self,
        coordinator: MeetingCoordinator,
        backend: AgentBackend,
        *,
        language: str = "zh",
        effort: str = "standard",
        max_history_messages: int = 40,
        max_tool_rounds: int = 4,
    ) -> None:
        self.coordinator = coordinator
        self.backend = backend
        self.language = language
        self.effort = effort
        self.max_history_messages = max_history_messages
        self.max_tool_rounds = max_tool_rounds
        self.history: list[dict[str, str]] = []

    def system_prompt(self) -> str:
        return meeting_prompt(self.language, self.coordinator.tool_specs())

    def set_effort(self, effort: str) -> None:
        self.effort = effort

    def set_backend(self, backend: AgentBackend) -> None:
        self.backend = backend

    @property
    def provider_effort(self) -> str:
        return effort_for_level(self.effort)

    def build_turn_prompt(self, user_text: str) -> str:
        lines: list[str] = []
        for message in self.history:
            role = message.get("role", "")
            content = message.get("content", "")
            if role == "user":
                lines.append(f"User: {content}")
            elif role == "assistant":
                lines.append(f"Assistant: {content}")
            elif role == "tool":
                lines.append(f"Tool result: {content}")
        lines.append(f"User: {user_text}")
        return "\n".join(lines)

    def _trim_history(self) -> None:
        if len(self.history) > self.max_history_messages:
            self.history = self.history[-self.max_history_messages:]

    async def respond(
        self,
        user_text: str,
        *,
        on_text: TextCallback | None = None,
        on_tool: ToolCallback | None = None,
    ) -> AgentTurnResult:
        """Run one turn. ``on_tool`` sees each tool call as soon as it returns."""
        text = (user_text or "").strip()
        if not text:
            return AgentTurnResult()
        prompt = self.build_turn_prompt(text)
        spoken_parts: list[str] = []
        tool_calls: list[ToolCall] = []
        tool_results: list[dict[str, Any]] = []
        errors: list[str] = []

        async def emit(chunk_text: str) -> None:
            if not chunk_text:
                return
            spoken_parts.append(chunk_text)
            if on_text is not None:
                await on_text(chunk_text)

        cancelled = False
        # One utterance stays on the backend it started with: a model switch
        # mid-turn must never hand the same prompt and tool results to a
        # second provider.
        backend = self.backend
        try:
            for round_index in range(self.max_tool_rounds + 1):
                parser = ToolProtocolParser()
                round_parts: list[str] = []
                round_calls: list[ToolCall] = []
                result_start = len(tool_results)
                terminal: str | None = None

                async def round_emit(chunk_text: str) -> None:
                    if chunk_text:
                        round_parts.append(chunk_text)
                    await emit(chunk_text)

                async def handle(events: list[tuple[str, Any]]) -> None:
                    for kind, payload in events:
                        if kind == "text":
                            await round_emit(payload)
                        elif kind == "tool":
                            tool_calls.append(payload)
                            round_calls.append(payload)
                            result = await self.coordinator.call_tool(
                                payload.name, payload.arguments
                            )
                            item = {
                                "name": payload.name,
                                "arguments": payload.arguments,
                                "result": result,
                            }
                            tool_results.append(item)
                            if on_tool is not None:
                                try:
                                    await on_tool(item)
                                except asyncio.CancelledError:
                                    raise
                                except Exception:  # noqa: BLE001 - observers never break a turn
                                    logger.exception("meeting tool observer failed")
                        elif kind == "tool_error":
                            tool_results.append({"name": None, "error": payload})

                stream = backend.stream_turn(
                    system_prompt=self.system_prompt(),
                    prompt=prompt,
                    effort=self.provider_effort,
                )
                async for chunk in stream:
                    if chunk.kind == "error":
                        errors.append(chunk.text)
                        terminal = "failed"
                        break
                    if chunk.kind in ("done", "cancelled"):
                        terminal = chunk.kind
                        continue
                    if terminal is not None:
                        continue
                    await handle(parser.feed(chunk.text))

                if terminal == "done":
                    # Trailing tool lines are only committed on a successful
                    # terminal state; a failed or cancelled turn keeps the
                    # text already streamed but performs no new actions.
                    await handle(parser.flush())
                elif terminal == "cancelled":
                    cancelled = True
                    break
                elif terminal == "failed":
                    break
                else:
                    errors.append("agent backend ended without a terminal state")
                    break

                if not round_calls:
                    break
                if round_index >= self.max_tool_rounds:
                    errors.append("tool round limit reached")
                    break

                round_text = "".join(round_parts).strip()
                round_results = tool_results[result_start:]
                lines = [prompt]
                if round_text:
                    lines.append(f"Assistant: {round_text}")
                for item in round_results:
                    lines.append(
                        "Tool result: " + json.dumps(item, ensure_ascii=False)
                    )
                lines.append(
                    "User: 请根据上面的工具结果继续回复用户，不要重复已经说过的话。"
                )
                prompt = "\n".join(lines)
        except asyncio.CancelledError:
            spoken = "".join(spoken_parts).strip()
            self.history.append({"role": "user", "content": text})
            if spoken:
                self.history.append({"role": "assistant", "content": spoken})
            self._trim_history()
            raise
        except Exception as exc:  # noqa: BLE001 - reported as a turn error
            errors.append(str(exc))

        spoken = "".join(spoken_parts).strip()
        self.history.append({"role": "user", "content": text})
        if spoken:
            self.history.append({"role": "assistant", "content": spoken})
        for item in tool_results:
            self.history.append(
                {"role": "tool", "content": json.dumps(item, ensure_ascii=False)}
            )
        self._trim_history()
        return AgentTurnResult(
            spoken=spoken,
            tool_calls=tool_calls,
            tool_results=tool_results,
            error="; ".join(errors) or None,
            cancelled=cancelled,
        )

    async def close(self) -> None:
        await self.backend.close()
