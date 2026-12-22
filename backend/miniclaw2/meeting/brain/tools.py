"""Tool protocol shared by the single meeting agent and its CLI backends.

CLI agents do not get native function schemas without MCP plumbing, so a tool
call is one dedicated output line::

    @@tool {"name": "create_draft", "arguments": {...}}

Everything else the agent streams is spoken text. The parser below splits
streamed chunks into speakable text and tool calls without leaking tool lines
into TTS.
"""

from __future__ import annotations

import json
from typing import Any

TOOL_PREFIX = "@@tool "


class ToolProtocolError(ValueError):
    """A tool line could not be parsed."""


class ToolCall:
    """One parsed tool invocation."""

    __slots__ = ("name", "arguments")

    def __init__(self, name: str, arguments: dict[str, Any] | None = None) -> None:
        self.name = name
        self.arguments = dict(arguments or {})

    def __eq__(self, other: object) -> bool:
        return (
            isinstance(other, ToolCall)
            and self.name == other.name
            and self.arguments == other.arguments
        )

    def __repr__(self) -> str:  # pragma: no cover - debug helper
        return f"ToolCall(name={self.name!r}, arguments={self.arguments!r})"


def _tool_call_from_payload(payload: Any) -> ToolCall:
    if not isinstance(payload, dict):
        raise ToolProtocolError("tool payload must be a JSON object")
    name = payload.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ToolProtocolError("tool payload requires a non-empty name")
    arguments = payload.get("arguments", {})
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        raise ToolProtocolError("tool arguments must be a JSON object")
    return ToolCall(name.strip(), arguments)


def parse_tool_lines(line: str) -> list[ToolCall]:
    """Parse one or more ``@@tool {...}`` calls from a single line.

    Models sometimes emit several calls back to back without a newline
    between them (``@@tool {...}@@tool {...}``); chaining ``raw_decode``
    recovers every call instead of losing the whole line to ``Extra data``.
    """
    text = line.strip()
    if not text.startswith(TOOL_PREFIX):
        raise ToolProtocolError("not a tool line")
    decoder = json.JSONDecoder()
    calls: list[ToolCall] = []
    while text:
        if not text.startswith(TOOL_PREFIX):
            raise ToolProtocolError("not a tool line")
        raw = text[len(TOOL_PREFIX):].strip()
        if not raw:
            raise ToolProtocolError("tool line has no JSON payload")
        try:
            payload, end = decoder.raw_decode(raw)
        except json.JSONDecodeError as exc:
            raise ToolProtocolError(f"invalid tool JSON: {exc}") from exc
        calls.append(_tool_call_from_payload(payload))
        text = raw[end:].lstrip()
    return calls


def parse_tool_line(line: str) -> ToolCall:
    """Parse one ``@@tool {...}`` line, raising on malformed input."""
    calls = parse_tool_lines(line)
    if len(calls) != 1:
        raise ToolProtocolError("expected exactly one tool call")
    return calls[0]


def format_tools_prompt(tools: list[dict[str, Any]]) -> str:
    """Describe the tool line protocol and every available tool for the prompt."""
    lines = [
        "工具调用协议：需要调用工具时，单独输出一整行",
        '@@tool {"name": "<工具名>", "arguments": {...}}',
        "这一行不会被朗读；其余文本就是你会对用户说的话。可用工具：",
    ]
    for spec in tools:
        parameters = json.dumps(spec.get("parameters", {}), ensure_ascii=False)
        lines.append(f"- {spec['name']}: {spec.get('description', '')} 参数：{parameters}")
    return "\n".join(lines)


class ToolProtocolParser:
    """Incrementally split streamed agent text into text and tool events.

    Events are ``("text", chunk)``, ``("tool", ToolCall)`` or
    ``("tool_error", message)``. A line is held back only while it could still
    be a tool line; once it is clearly speech, chunks pass through immediately.
    """

    def __init__(self) -> None:
        self._buffer = ""
        self._speaking = False
        self._speech_pending: list[str] = []

    def _flush_speech(self, out: list[tuple[str, Any]]) -> None:
        if self._speech_pending:
            out.append(("text", "".join(self._speech_pending)))
            self._speech_pending = []

    def feed(self, chunk: str) -> list[tuple[str, Any]]:
        out: list[tuple[str, Any]] = []
        for ch in chunk:
            if self._speaking:
                self._speech_pending.append(ch)
                if ch == "\n":
                    self._speaking = False
                continue
            self._buffer += ch
            if ch == "\n":
                self._finish_line(out)
                continue
            stripped = self._buffer.lstrip()
            if (
                stripped == ""
                or stripped.startswith(TOOL_PREFIX)
                or TOOL_PREFIX.startswith(stripped)
            ):
                continue
            # This line can no longer be a tool call: stream it as speech.
            self._speaking = True
            self._speech_pending.append(self._buffer)
            self._buffer = ""
        self._flush_speech(out)
        return out

    def flush(self) -> list[tuple[str, Any]]:
        out: list[tuple[str, Any]] = []
        self._speaking = False
        if self._buffer:
            self._finish_line(out)
        self._flush_speech(out)
        return out

    def _finish_line(self, out: list[tuple[str, Any]]) -> None:
        line = self._buffer
        self._buffer = ""
        stripped = line.strip()
        if not stripped:
            return
        if stripped.startswith(TOOL_PREFIX):
            self._flush_speech(out)
            try:
                for call in parse_tool_lines(stripped):
                    out.append(("tool", call))
            except ToolProtocolError as exc:
                out.append(("tool_error", str(exc)))
            return
        self._speech_pending.append(line)
