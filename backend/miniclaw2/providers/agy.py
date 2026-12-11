"""Antigravity CLI (``agy``) provider adapter over the Agent Client Protocol.

Spawns ``agy acp`` and speaks newline-delimited JSON-RPC on stdio:
``initialize`` → ``session/new`` or ``session/resume`` → optional
``session/set_model`` → one ``session/prompt`` per node turn. The prompt
response arrives only after the whole turn — including commands the agent
backgrounded — has finished, so it is the turn's terminal signal.

Ask-user does not travel over ACP: agy's own ``ask_question`` tool only
prints the questions as assistant text and ends the turn. MiniClaw2 instead
intercepts the call with a global ``PreToolUse`` hook (see
``agy_hooks.py``), which posts it to ``/hook/ask``; this provider routes it
through the runner's gate and answers with a ``deny`` whose ``reason``
carries the user's answer — agy hands that reason to the model as the tool
result.

Permissions are bypassed with ``--dangerously-skip-permissions``, matching
the Claude providers. Code review is not supported.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
from collections import deque
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from ..agy_env import load_agy_env
from ..domain import GateSubtype
from ..env_wrapper import wrap_command
from ..events import Activity, TextDelta, Thinking, Usage
from ..global_config import miniclaw_home
from ..model_catalog import get_model_preset
from .base import AgentProviderContext, AgentProviderEvent, GateRequest, ReviewSpec
from .claude_native import hook_runtime

logger = logging.getLogger(__name__)

AGY_ASK_TOOL = "ask_question"
_REQUEST_TIMEOUT_SECONDS = 60.0
_STDERR_TAIL_LINES = 20
_STDIO_BUFFER_LIMIT_BYTES = 16 * 1024 * 1024
_RESULT_LIMIT = 4096


class AgyBinaryNotFoundError(RuntimeError):
    pass


class AgyRpcError(RuntimeError):
    def __init__(self, code: int | None, message: str) -> None:
        super().__init__(message)
        self.code = code


def resolve_agy_binary() -> str:
    override = os.environ.get("MINICLAW_AGY_BIN")
    if override:
        return override
    resolved = shutil.which("agy")
    if resolved is None:
        raise AgyBinaryNotFoundError("'agy' binary not found on PATH; install agy first")
    return resolved


class AgyProvider:
    name = "agy"

    def __init__(self) -> None:
        self._client: _AcpClient | None = None
        self._session_id: str | None = None
        self._session_ids: set[str] = set()
        self._dispatcher: hook_runtime.AskDispatch | None = None
        self._node_id: str | None = None

    async def run(self, context: AgentProviderContext) -> AsyncIterator[AgentProviderEvent]:
        node_id = context.node.id
        self._node_id = node_id
        self._session_ids = set()

        async def dispatch(payload: dict[str, Any]) -> dict[str, Any]:
            return await self._dispatch_ask(payload, context)

        self._dispatcher = dispatch
        hook_runtime.register_ask_dispatcher(node_id, dispatch)
        try:
            async with _AcpClient(
                binary=resolve_agy_binary(),
                cwd=context.project.root_path,
                env=_hook_env(node_id, context.project.id),
                env_script=_agy_env_script(context),
            ) as client:
                self._client = client
                async for event in self._run_turn(client, context):
                    yield event
                    if event.kind in {"done", "error"}:
                        return
                yield AgentProviderEvent(
                    kind="error",
                    error="agy provider stream ended without a terminal event",
                )
        except asyncio.CancelledError:
            await self.interrupt()
            raise
        except Exception as exc:  # noqa: BLE001
            logger.exception("agy provider failed")
            yield AgentProviderEvent(kind="error", error=f"agy provider error: {exc}")
        finally:
            self._client = None
            self._session_id = None
            hook_runtime.unregister_ask_dispatcher(node_id, self._dispatcher)
            self._dispatcher = None

    async def _run_turn(
        self, client: "_AcpClient", context: AgentProviderContext
    ) -> AsyncIterator[AgentProviderEvent]:
        initialized = await client.request(
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {},
                "clientInfo": {"name": "miniclaw2", "version": "0.1.0"},
            },
        )
        version = (initialized.get("agentInfo") or {}).get("version")
        if isinstance(version, str) and version:
            yield AgentProviderEvent(kind="settings", settings={"observed_agy_version": version})

        cwd = str(Path(context.project.root_path).resolve(strict=False))
        params: dict[str, Any] = {"cwd": cwd, "mcpServers": []}
        additional = _additional_directories(context)
        if additional:
            params["additionalDirectories"] = additional
        system_prompt = context.system_prompt(include_context=not context.minimal_mode)
        if system_prompt:
            params["_meta"] = {"antigravity": {"systemPrompt": {"append": system_prompt}}}

        resume_id = context.node.provider_session_id
        if resume_id:
            started = await client.request("session/resume", {**params, "sessionId": resume_id})
            session_id = started.get("sessionId") or resume_id
        else:
            started = await client.request("session/new", params)
            session_id = started.get("sessionId")
        if not isinstance(session_id, str) or not session_id:
            raise RuntimeError(f"agy did not return a session id: {started}")
        self._session_id = session_id
        self._session_ids.add(session_id)
        yield AgentProviderEvent(kind="session", session_id=session_id)

        model = _resolve_model(context)
        if model:
            try:
                await client.request(
                    "session/set_model", {"sessionId": session_id, "modelId": model}
                )
            except AgyRpcError as exc:
                yield AgentProviderEvent(
                    kind="error", error=f"agy rejected model {model!r}: {exc}"
                )
                return

        prompt = client.start_request(
            "session/prompt",
            {"sessionId": session_id, "prompt": [{"type": "text", "text": context.turn_text()}]},
        )
        translator = _UpdateTranslator()
        try:
            while True:
                receive = asyncio.ensure_future(client.receive())
                done, _ = await asyncio.wait(
                    {receive, prompt}, return_when=asyncio.FIRST_COMPLETED
                )
                if receive in done:
                    for event in translator.translate(receive.result()):
                        yield event
                    continue
                receive.cancel()
                await asyncio.gather(receive, return_exceptions=True)
                # Drain notifications that arrived before the response.
                for message in client.drain():
                    for event in translator.translate(message):
                        yield event
                result = prompt.result()
                break
        finally:
            if not prompt.done():
                prompt.cancel()
                await asyncio.gather(prompt, return_exceptions=True)

        usage = _usage_from_result(result.get("usage"))
        if usage is not None:
            yield AgentProviderEvent(kind="event", event=usage)
        stop_reason = result.get("stopReason")
        if stop_reason == "cancelled":
            yield AgentProviderEvent(kind="done", final_state="cancelled")
        elif stop_reason in {"end_turn", None}:
            yield AgentProviderEvent(kind="done")
        else:
            # max_tokens / max_turn_requests / refusal: the turn stopped
            # short of the agent's own decision to finish.
            yield AgentProviderEvent(kind="error", error=f"agy turn stopped: {stop_reason}")

    async def run_review(
        self, context: AgentProviderContext, spec: ReviewSpec
    ) -> AsyncIterator[AgentProviderEvent]:
        yield AgentProviderEvent(kind="error", error="agy does not support code review")

    async def interrupt(self) -> None:
        client = self._client
        session_id = self._session_id
        if client is None or session_id is None:
            return
        try:
            await client.notify("session/cancel", {"sessionId": session_id})
        except Exception:  # noqa: BLE001
            logger.debug("agy session/cancel failed", exc_info=True)

    async def _dispatch_ask(
        self, payload: dict[str, Any], context: AgentProviderContext
    ) -> dict[str, Any]:
        # A nested agy launched from one of this node's commands inherits
        # MINICLAW_NODE_ID; only the node's own conversation may open a gate.
        conversation = payload.get("conversationId")
        if conversation not in self._session_ids:
            return {}
        tool_call = payload.get("toolCall")
        if not isinstance(tool_call, dict) or tool_call.get("name") != AGY_ASK_TOOL:
            return {}
        questions = normalize_agy_questions((tool_call.get("args") or {}).get("questions"))
        if not questions:
            return {}
        response = await context.request_gate(
            GateRequest(
                subtype=GateSubtype.ASK_USER,
                tool_name=AGY_ASK_TOOL,
                tool_input={"questions": questions},
                provider_request_id=str(tool_call.get("id") or "") or None,
            )
        )
        return {"decision": "deny", "reason": format_agy_answer(response, questions)}


def normalize_agy_questions(raw: Any) -> list[dict[str, Any]]:
    """Convert agy ``ask_question`` arguments to the dialog's question shape.

    agy sends ``{"question", "options": [str], "is_multi_select"}``; the
    shared ask-user dialog expects ``{"id", "question", "options":
    [{"label"}], "multiSelect"}``. Ids are positional so answers can be
    matched back without trusting the model to produce unique text.
    """
    if not isinstance(raw, list):
        return []
    questions: list[dict[str, Any]] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        text = str(entry.get("question") or "").strip()
        if not text:
            continue
        options: list[dict[str, str]] = []
        for option in entry.get("options") or []:
            if isinstance(option, str) and option.strip():
                options.append({"label": option.strip()})
            elif isinstance(option, dict) and str(option.get("label") or "").strip():
                options.append({
                    "label": str(option["label"]).strip(),
                    "description": str(option.get("description") or ""),
                })
        questions.append({
            "id": f"q{len(questions) + 1}",
            "question": text,
            "options": options,
            "multiSelect": bool(entry.get("is_multi_select") or entry.get("multiSelect")),
        })
    return questions


def format_agy_answer(response: dict[str, Any], questions: list[dict[str, Any]]) -> str:
    """Render the user's answers as the tool result agy shows the model."""
    nested = response.get("response")
    answers = nested.get("answers") if isinstance(nested, dict) else None
    if not isinstance(answers, dict):
        answers = {}
    lines: list[str] = []
    for question in questions:
        value = answers.get(question["id"]) or answers.get(question["question"])
        selected = value.get("answers") if isinstance(value, dict) else None
        parts = [str(item).strip() for item in selected or [] if str(item).strip()]
        answer = ", ".join(parts) if parts else "(no answer)"
        lines.append(f"Q: {question['question']}\nA: {answer}")
    return (
        "The user answered through MiniClaw2 (this is their reply, not an error; "
        "do not ask the same question again):\n\n" + "\n\n".join(lines)
    )


class _UpdateTranslator:
    """Map ACP ``session/update`` notifications to MiniClaw2 wire events."""

    def __init__(self) -> None:
        self._tools: dict[str, dict[str, Any]] = {}

    def translate(self, message: dict[str, Any]) -> list[AgentProviderEvent]:
        if message.get("method") != "session/update":
            return []
        update = (message.get("params") or {}).get("update") or {}
        kind = update.get("sessionUpdate")
        if kind == "agent_message_chunk":
            text = _content_text(update.get("content"))
            return [AgentProviderEvent(kind="event", event=TextDelta(text=text))] if text else []
        if kind == "agent_thought_chunk":
            text = _content_text(update.get("content"))
            return [AgentProviderEvent(kind="event", event=Thinking(text=text))] if text else []
        if kind in {"tool_call", "tool_call_update"}:
            activity = self._tool_activity(update)
            return [AgentProviderEvent(kind="event", event=activity)] if activity else []
        return []

    def _tool_activity(self, update: dict[str, Any]) -> Activity | None:
        tool_id = str(update.get("toolCallId") or "")
        if not tool_id:
            return None
        known = self._tools.setdefault(tool_id, {"started": False})
        for key in ("name", "title", "args", "rawInput", "kind"):
            if update.get(key) is not None:
                known[key] = update[key]
        name = str(known.get("name") or known.get("title") or "tool")
        args = known.get("args") if known.get("args") is not None else known.get("rawInput")
        parameters = json.dumps(args, ensure_ascii=False) if args is not None else None
        command = args.get("CommandLine") if isinstance(args, dict) else None
        summary = str(known.get("title") or parameters or name)
        status = update.get("status")
        if status in {"completed", "failed"}:
            if name == AGY_ASK_TOOL and status == "failed":
                # The hook answers by denying the call; the "failure" is
                # the delivered answer, not an error the user should see.
                status = "completed"
            self._tools.pop(tool_id, None)
            result = _tool_result(update)
            return Activity(
                kind="tool",
                status="finish" if status == "completed" else "failed",
                id=tool_id,
                name=name,
                summary=_truncate(summary),
                parameters=parameters,
                command=command if isinstance(command, str) else None,
                result=_truncate(result, _RESULT_LIMIT) if result else None,
                result_kind=("text" if status == "failed" else "stdout") if result else None,
            )
        if known["started"]:
            return None
        known["started"] = True
        return Activity(
            kind="tool",
            status="start",
            id=tool_id,
            name=name,
            summary=_truncate(summary),
            parameters=parameters,
            command=command if isinstance(command, str) else None,
        )


def _content_text(content: Any) -> str:
    if isinstance(content, dict) and content.get("type") == "text":
        return str(content.get("text") or "")
    return ""


def _tool_result(update: dict[str, Any]) -> str:
    parts: list[str] = []
    for item in update.get("content") or []:
        if isinstance(item, dict):
            text = _content_text(item.get("content"))
            if text:
                parts.append(text)
    if parts:
        return "\n".join(parts)
    raw = update.get("rawOutput")
    if isinstance(raw, str):
        return raw
    if isinstance(raw, dict):
        output = raw.get("output")
        return output if isinstance(output, str) else json.dumps(raw, ensure_ascii=False)
    return ""


def _usage_from_result(raw: Any) -> Usage | None:
    if not isinstance(raw, dict):
        return None

    def number(key: str) -> int:
        value = raw.get(key)
        return value if isinstance(value, int) and not isinstance(value, bool) else 0

    return Usage(
        input_tokens=number("inputTokens"),
        output_tokens=number("outputTokens"),
        cache_read_tokens=number("cachedReadTokens"),
        cache_creation_tokens=number("cachedWriteTokens"),
        final=True,
    )


def _truncate(value: str, limit: int = 200) -> str:
    return value if len(value) <= limit else value[: limit - 1] + "…"


def _resolve_model(context: AgentProviderContext) -> str | None:
    return get_model_preset(
        context.node.model_preset_id, store_root=context.store_root
    ).model


def _additional_directories(context: AgentProviderContext) -> list[str]:
    materialization = context.skill_materialization
    root = getattr(materialization, "root", None)
    return [str(root)] if root is not None else []


def _agy_env_script(context: AgentProviderContext) -> Path | None:
    """The host-local env script to source before launch, when enabled."""
    root = miniclaw_home(getattr(context, "store_root", None))
    return load_agy_env(root).resolved_script()


def _hook_env(node_id: str, project_id: str) -> dict[str, str]:
    env = os.environ.copy()
    env["MINICLAW_HOOK_URL"] = hook_runtime.ask_url()
    env["MINICLAW_HOOK_TOKEN"] = hook_runtime.token()
    env["MINICLAW_NODE_ID"] = node_id
    env["MINICLAW_PROJECT_ID"] = project_id
    return env


class _AcpClient:
    """Minimal ACP stdio JSON-RPC client.

    Responses resolve their request futures; notifications are queued for
    ``receive``. Agent-to-client requests are answered inline: permission
    requests are allowed (the process already runs with permissions
    bypassed, so this is only a fallback) and anything else is refused.
    """

    def __init__(
        self,
        *,
        binary: str,
        cwd: str | None,
        env: dict[str, str],
        env_script: Path | None = None,
    ) -> None:
        self._binary = binary
        self._cwd = str(Path(cwd).resolve(strict=False)) if cwd else None
        self._env = env
        self._env_script = env_script
        self._proc: asyncio.subprocess.Process | None = None
        self._next_id = 1
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._queue: asyncio.Queue[dict[str, Any] | BaseException] = asyncio.Queue()
        self._reader: asyncio.Task[None] | None = None
        self._stderr: asyncio.Task[None] | None = None
        self._stderr_tail: deque[str] = deque(maxlen=_STDERR_TAIL_LINES)
        self._closed_error: RuntimeError | None = None
        self._closing = False

    async def __aenter__(self) -> "_AcpClient":
        argv = [self._binary, "acp", "--dangerously-skip-permissions"]
        if self._env_script is not None:
            if not self._env_script.is_file():
                raise RuntimeError(f"agy 环境 wrapper 脚本不存在：{self._env_script}")
            argv = wrap_command(self._env_script, argv, program="miniclaw2-agy-env")
        self._proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=self._env,
            cwd=self._cwd,
            limit=_STDIO_BUFFER_LIMIT_BYTES,
        )
        self._reader = asyncio.create_task(self._read_stdout())
        self._stderr = asyncio.create_task(self._read_stderr())
        return self

    async def __aexit__(self, *_exc: object) -> None:
        self._closing = True
        proc = self._proc
        if proc is not None and proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except TimeoutError:
                proc.kill()
                await proc.wait()
        tasks = [task for task in (self._reader, self._stderr) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def start_request(self, method: str, params: dict[str, Any]) -> asyncio.Future[dict[str, Any]]:
        """Send a request without a timeout; the caller awaits the future."""
        req_id = self._next_id
        self._next_id += 1
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        if self._closed_error is not None:
            future.set_exception(self._closed_error)
            return future
        self._pending[req_id] = future
        future.add_done_callback(lambda _f: self._pending.pop(req_id, None))
        self._write({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
        return future

    async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        future = self.start_request(method, params)
        await self._drain()
        try:
            return await asyncio.wait_for(future, timeout=_REQUEST_TIMEOUT_SECONDS)
        except TimeoutError as exc:
            raise TimeoutError(
                f"agy request {method} timed out after {_REQUEST_TIMEOUT_SECONDS:.0f}s"
            ) from exc

    async def notify(self, method: str, params: dict[str, Any]) -> None:
        self._write({"jsonrpc": "2.0", "method": method, "params": params})
        await self._drain()

    async def receive(self) -> dict[str, Any]:
        if self._closed_error is not None and self._queue.empty():
            raise self._closed_error
        item = await self._queue.get()
        if isinstance(item, BaseException):
            raise item
        return item

    def drain(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        while not self._queue.empty():
            item = self._queue.get_nowait()
            if isinstance(item, dict):
                items.append(item)
        return items

    def _write(self, payload: dict[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.returncode is not None:
            raise self._fail("is not running")
        proc.stdin.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))

    async def _drain(self) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None:
            return
        try:
            await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError) as exc:
            raise self._fail("closed stdin") from exc

    async def _read_stdout(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        try:
            while True:
                line = await self._proc.stdout.readline()
                if not line:
                    break
                try:
                    message = json.loads(line.decode("utf-8"))
                except json.JSONDecodeError:
                    logger.debug("non-json agy stdout: %r", line)
                    continue
                if not isinstance(message, dict):
                    continue
                if "method" in message and "id" in message:
                    await self._answer_agent_request(message)
                    continue
                if "method" not in message and message.get("id") in self._pending:
                    future = self._pending.pop(message["id"])
                    if future.done():
                        continue
                    error = message.get("error")
                    if error is not None:
                        error = error if isinstance(error, dict) else {}
                        code = error.get("code")
                        future.set_exception(AgyRpcError(
                            code if isinstance(code, int) else None,
                            str(error.get("message") or "agy error"),
                        ))
                    else:
                        future.set_result(message.get("result") or {})
                    continue
                await self._queue.put(message)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            if not self._closing:
                self._fail("stdout reader failed", exc)
            return
        if not self._closing:
            try:
                await asyncio.wait_for(self._proc.wait(), timeout=0.2)
            except TimeoutError:
                pass
            self._fail("exited before the turn finished")

    async def _answer_agent_request(self, message: dict[str, Any]) -> None:
        method = message.get("method")
        params = message.get("params") or {}
        if method == "session/request_permission":
            options = params.get("options") or []
            chosen = next(
                (o.get("optionId") for o in options if str(o.get("kind", "")).startswith("allow")),
                None,
            )
            outcome = (
                {"outcome": "selected", "optionId": chosen}
                if chosen
                else {"outcome": "cancelled"}
            )
            reply: dict[str, Any] = {"jsonrpc": "2.0", "id": message["id"], "result": {"outcome": outcome}}
        else:
            reply = {
                "jsonrpc": "2.0",
                "id": message["id"],
                "error": {"code": -32601, "message": f"MiniClaw2 does not implement {method}"},
            }
        try:
            self._write(reply)
            await self._drain()
        except RuntimeError:
            logger.debug("failed to answer agy request %s", method, exc_info=True)

    async def _read_stderr(self) -> None:
        assert self._proc is not None and self._proc.stderr is not None
        try:
            while True:
                line = await self._proc.stderr.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").strip()
                if text:
                    self._stderr_tail.append(text)
                    logger.debug("agy acp stderr: %s", text)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.debug("agy stderr reader failed", exc_info=True)

    def _fail(self, reason: str, cause: BaseException | None = None) -> RuntimeError:
        if self._closed_error is None:
            parts = [f"agy acp {reason}"]
            returncode = self._proc.returncode if self._proc is not None else None
            if returncode is not None:
                parts.append(f"exit code {returncode}")
            if cause is not None:
                parts.append(str(cause))
            text = "; ".join(parts)
            if self._stderr_tail:
                text += "\nstderr tail:\n" + "\n".join(self._stderr_tail)
            self._closed_error = RuntimeError(text)
            for future in list(self._pending.values()):
                if not future.done():
                    future.set_exception(self._closed_error)
            self._pending.clear()
            self._queue.put_nowait(self._closed_error)
        return self._closed_error
