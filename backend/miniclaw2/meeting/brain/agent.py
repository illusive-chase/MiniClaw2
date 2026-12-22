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
    kind: Literal["text", "error"]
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

    async def close(self) -> None:
        self.closed = True


# ----------------------------------------------------------- claude CLI ---


def claude_stream_argv(
    *,
    binary: str,
    model: str,
    effort: str,
    system_prompt: str,
) -> list[str]:
    argv = [
        binary,
        "-p",
        "--verbose",
        "--include-partial-messages",
        "--output-format",
        "stream-json",
        "--input-format",
        "stream-json",
        "--tools",
        "",
        "--strict-mcp-config",
        "--disable-slash-commands",
        "--no-session-persistence",
    ]
    if model:
        argv += ["--model", model]
    if effort:
        argv += ["--effort", effort]
    if system_prompt:
        argv += ["--system-prompt", system_prompt]
    return argv


def claude_user_message_line(prompt: str) -> str:
    payload = {
        "type": "user",
        "message": {
            "role": "user",
            "content": [{"type": "text", "text": prompt}],
        },
    }
    return json.dumps(payload, ensure_ascii=False) + "\n"


class ClaudeStreamDecoder:
    """Turn ``claude -p --output-format stream-json`` lines into chunks."""

    def __init__(self) -> None:
        self._streamed_text = False

    def feed_line(self, line: str) -> list[AgentChunk]:
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            return []
        if not isinstance(event, dict):
            return []
        etype = event.get("type")
        if etype == "stream_event":
            inner = event.get("event") or {}
            if inner.get("type") == "content_block_delta":
                delta = inner.get("delta") or {}
                if delta.get("type") == "text_delta":
                    text = str(delta.get("text") or "")
                    if text:
                        self._streamed_text = True
                        return [AgentChunk("text", text)]
            return []
        if etype == "result":
            final = str(event.get("result") or "")
            if event.get("is_error"):
                return [AgentChunk("error", final or "claude CLI reported an error")]
            if not self._streamed_text and final:
                self._streamed_text = True
                return [AgentChunk("text", final)]
        return []


@dataclass
class ClaudeCliBackend:
    model: str = ""
    binary: str = "claude"
    name: str = "claude"
    _proc: Any = field(default=None, repr=False)
    _closed: bool = False

    async def stream_turn(
        self, *, system_prompt: str, prompt: str, effort: str
    ) -> AsyncIterator[AgentChunk]:
        argv = claude_stream_argv(
            binary=self.binary,
            model=self.model,
            effort=effort,
            system_prompt=system_prompt,
        )
        async for chunk in self._stream(
            argv, claude_user_message_line(prompt), ClaudeStreamDecoder()
        ):
            yield chunk

    async def _stream(
        self, argv: list[str], stdin_text: str, decoder: Any
    ) -> AsyncIterator[AgentChunk]:
        cwd = tempfile.mkdtemp(prefix="miniclaw2-meeting-")
        stderr_task: asyncio.Task[bytes] | None = None
        try:
            try:
                proc = await asyncio.create_subprocess_exec(
                    *argv,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    cwd=cwd,
                )
            except FileNotFoundError as exc:
                raise AgentBackendError(
                    f"meeting agent CLI not found: {argv[0]}"
                ) from exc
            self._proc = proc
            assert proc.stdin is not None and proc.stdout is not None
            if proc.stderr is not None:
                stderr_task = asyncio.create_task(proc.stderr.read())
            proc.stdin.write(stdin_text.encode("utf-8"))
            await proc.stdin.drain()
            proc.stdin.close()
            async for raw in proc.stdout:
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                for chunk in decoder.feed_line(line):
                    yield chunk
            returncode = await proc.wait()
            stderr = b""
            if stderr_task is not None:
                stderr = await stderr_task
            if returncode != 0:
                detail = stderr.decode("utf-8", errors="replace").strip()[-500:]
                yield AgentChunk(
                    "error",
                    detail or f"meeting agent CLI exited with code {returncode}",
                )
        except asyncio.CancelledError:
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
            raise
        finally:
            if stderr_task is not None and not stderr_task.done():
                stderr_task.cancel()
                await asyncio.gather(stderr_task, return_exceptions=True)
            self._proc = None
            shutil.rmtree(cwd, ignore_errors=True)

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


# ------------------------------------------------------------ codex CLI ---


def codex_exec_argv(*, binary: str, model: str, effort: str) -> list[str]:
    argv = [
        binary,
        "exec",
        "--json",
        "--ephemeral",
        "--skip-git-repo-check",
        "--sandbox",
        "read-only",
        "--color",
        "never",
    ]
    if model:
        argv += ["--model", model]
    if effort:
        argv += ["-c", f'model_reasoning_effort="{effort}"']
    argv += ["-"]  # read the prompt from stdin
    return argv


class CodexStreamDecoder:
    """Turn ``codex exec --json`` JSONL events into chunks."""

    def __init__(self) -> None:
        self._seen_text = ""

    def feed_line(self, line: str) -> list[AgentChunk]:
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            return []
        if not isinstance(event, dict):
            return []
        etype = str(event.get("type") or "")
        if etype == "error":
            return [AgentChunk("error", str(event.get("message") or "codex CLI error"))]
        if etype == "turn.failed":
            err = event.get("error")
            if isinstance(err, dict):
                message = str(err.get("message") or "codex turn failed")
            else:
                message = str(err or "codex turn failed")
            return [AgentChunk("error", message)]
        item = event.get("item")
        if isinstance(item, dict):
            itype = str(item.get("type") or "")
            if etype in {"item.completed", "item.updated"} and itype in {
                "agent_message",
                "assistant_message",
            }:
                text = item.get("text")
                if text is None:
                    content = item.get("content")
                    if isinstance(content, list):
                        text = "".join(
                            str(part.get("text") or "")
                            for part in content
                            if isinstance(part, dict)
                        )
                    else:
                        text = content
                text = str(text or "")
                if text and text != self._seen_text:
                    if text.startswith(self._seen_text):
                        delta = text[len(self._seen_text):]
                        self._seen_text = text
                    else:
                        delta = text
                        self._seen_text = text
                    if delta:
                        return [AgentChunk("text", delta)]
        if etype.endswith(".delta"):
            delta = event.get("delta")
            if isinstance(delta, str) and delta:
                return [AgentChunk("text", delta)]
        return []


@dataclass
class CodexCliBackend:
    model: str = ""
    binary: str = "codex"
    name: str = "codex"
    _proc: Any = field(default=None, repr=False)
    _closed: bool = False

    async def stream_turn(
        self, *, system_prompt: str, prompt: str, effort: str
    ) -> AsyncIterator[AgentChunk]:
        argv = codex_exec_argv(binary=self.binary, model=self.model, effort=effort)
        full_prompt = (
            f"{system_prompt}\n\n---\n\n{prompt}" if system_prompt else prompt
        )
        async for chunk in self._stream(argv, full_prompt, CodexStreamDecoder()):
            yield chunk

    async def _stream(
        self, argv: list[str], stdin_text: str, decoder: Any
    ) -> AsyncIterator[AgentChunk]:
        cwd = tempfile.mkdtemp(prefix="miniclaw2-meeting-")
        stderr_task: asyncio.Task[bytes] | None = None
        try:
            try:
                proc = await asyncio.create_subprocess_exec(
                    *argv,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    cwd=cwd,
                )
            except FileNotFoundError as exc:
                raise AgentBackendError(
                    f"meeting agent CLI not found: {argv[0]}"
                ) from exc
            self._proc = proc
            assert proc.stdin is not None and proc.stdout is not None
            if proc.stderr is not None:
                stderr_task = asyncio.create_task(proc.stderr.read())
            proc.stdin.write(stdin_text.encode("utf-8"))
            await proc.stdin.drain()
            proc.stdin.close()
            async for raw in proc.stdout:
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                for chunk in decoder.feed_line(line):
                    yield chunk
            returncode = await proc.wait()
            stderr = b""
            if stderr_task is not None:
                stderr = await stderr_task
            if returncode != 0:
                detail = stderr.decode("utf-8", errors="replace").strip()[-500:]
                yield AgentChunk(
                    "error",
                    detail or f"meeting agent CLI exited with code {returncode}",
                )
        except asyncio.CancelledError:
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
            raise
        finally:
            if stderr_task is not None and not stderr_task.done():
                stderr_task.cancel()
                await asyncio.gather(stderr_task, return_exceptions=True)
            self._proc = None
            shutil.rmtree(cwd, ignore_errors=True)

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
                return
            if stop_reason in {"end_turn", None}:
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
    provider = preset.provider
    if provider in ("claude", "tclaude"):
        binary = os.environ.get(f"MINICLAW_{provider.upper()}_BIN") or provider
        return ClaudeCliBackend(model=preset.model, binary=binary, name=provider)
    if provider == "codex":
        binary = os.environ.get("MINICLAW_CODEX_BIN") or "codex"
        return CodexCliBackend(model=preset.model, binary=binary)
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

        try:
            for round_index in range(self.max_tool_rounds + 1):
                parser = ToolProtocolParser()
                round_parts: list[str] = []
                round_calls: list[ToolCall] = []
                result_start = len(tool_results)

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

                stream = self.backend.stream_turn(
                    system_prompt=self.system_prompt(),
                    prompt=prompt,
                    effort=self.provider_effort,
                )
                async for chunk in stream:
                    if chunk.kind == "error":
                        errors.append(chunk.text)
                        continue
                    await handle(parser.feed(chunk.text))
                await handle(parser.flush())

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
        )

    async def close(self) -> None:
        await self.backend.close()
