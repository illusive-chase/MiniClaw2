"""Tool line protocol: parsing, serialization and streaming split."""

from __future__ import annotations

import json
import unittest

from miniclaw2.meeting.brain.tools import (
    TOOL_PREFIX,
    ToolCall,
    ToolProtocolError,
    ToolProtocolParser,
    format_tools_prompt,
    parse_tool_line,
    parse_tool_lines,
)


class ParseToolLineTests(unittest.TestCase):
    def test_parses_name_and_arguments(self) -> None:
        call = parse_tool_line(
            '@@tool {"name": "create_draft", "arguments": {"prompt_draft": "do x"}}'
        )
        self.assertEqual(call.name, "create_draft")
        self.assertEqual(call.arguments, {"prompt_draft": "do x"})

    def test_missing_arguments_defaults_to_empty_dict(self) -> None:
        call = parse_tool_line('@@tool {"name": "describe_context"}')
        self.assertEqual(call.arguments, {})

    def test_null_arguments_become_empty_dict(self) -> None:
        call = parse_tool_line(
            '@@tool {"name": "describe_context", "arguments": null}'
        )
        self.assertEqual(call.arguments, {})

    def test_rejects_non_tool_line(self) -> None:
        with self.assertRaises(ToolProtocolError):
            parse_tool_line("hello")

    def test_rejects_invalid_json_and_empty_payload(self) -> None:
        with self.assertRaises(ToolProtocolError):
            parse_tool_line("@@tool {not json")
        with self.assertRaises(ToolProtocolError):
            parse_tool_line("@@tool ")

    def test_rejects_non_object_and_bad_name_or_arguments(self) -> None:
        for payload in ("[]", '"text"', "3"):
            with self.assertRaises(ToolProtocolError):
                parse_tool_line(f"@@tool {payload}")
        with self.assertRaises(ToolProtocolError):
            parse_tool_line('@@tool {"name": ""}')
        with self.assertRaises(ToolProtocolError):
            parse_tool_line('@@tool {"name": 5}')
        with self.assertRaises(ToolProtocolError):
            parse_tool_line('@@tool {"name": "x", "arguments": []}')

    def test_format_tools_prompt_lists_every_tool_and_protocol(self) -> None:
        text = format_tools_prompt([
            {
                "name": "create_draft",
                "description": "Create a draft.",
                "parameters": {"type": "object", "properties": {"prompt_draft": {"type": "string"}}},
            }
        ])
        self.assertIn(TOOL_PREFIX.strip(), text)
        self.assertIn("create_draft", text)
        self.assertIn("Create a draft.", text)
        self.assertIn("prompt_draft", text)


class ParserTests(unittest.TestCase):
    def _feed_all(self, chunks: list[str]) -> list[tuple[str, object]]:
        parser = ToolProtocolParser()
        events: list[tuple[str, object]] = []
        for chunk in chunks:
            events.extend(parser.feed(chunk))
        events.extend(parser.flush())
        return events

    def _text(self, events: list[tuple[str, object]]) -> str:
        return "".join(str(payload) for kind, payload in events if kind == "text")

    def test_plain_text_passes_through(self) -> None:
        events = self._feed_all(["好的，我来看看。"])
        self.assertEqual(self._text(events), "好的，我来看看。")
        self.assertEqual([kind for kind, _ in events], ["text"])

    def test_tool_line_emits_tool_and_no_text(self) -> None:
        events = self._feed_all([
            '@@tool {"name": "describe_context", "arguments": {}}\n'
        ])
        self.assertEqual(events, [("tool", ToolCall("describe_context", {}))])

    def test_mixed_text_and_tool_split_across_chunks(self) -> None:
        line = (
            '好的，我建一份草稿。\n'
            '@@tool {"name": "create_draft", "arguments": {"prompt_draft": "x"}}\n'
            "已经创建了。\n"
        )
        # one character at a time exercises the incremental hold-back logic
        events = self._feed_all(list(line))
        tools = [payload for kind, payload in events if kind == "tool"]
        self.assertEqual(len(tools), 1)
        self.assertEqual(tools[0].name, "create_draft")
        self.assertEqual(tools[0].arguments, {"prompt_draft": "x"})
        text = self._text(events)
        self.assertIn("好的，我建一份草稿。", text)
        self.assertIn("已经创建了。", text)
        self.assertNotIn("@@tool", text)

    def test_near_prefix_text_is_spoken_not_swallowed(self) -> None:
        # '@@hel' starts like the prefix but cannot be a tool line.
        events = self._feed_all(["@@hel", "lo\n"])
        self.assertEqual(self._text(events), "@@hello\n")
        self.assertFalse([kind for kind, _ in events if kind == "tool"])

    def test_leading_whitespace_before_tool_line_is_allowed(self) -> None:
        events = self._feed_all(['   @@tool {"name": "list_gates"}\n'])
        self.assertEqual(events, [("tool", ToolCall("list_gates", {}))])

    def test_malformed_tool_line_becomes_tool_error(self) -> None:
        events = self._feed_all(["@@tool {bad}\n"])
        self.assertEqual([kind for kind, _ in events], ["tool_error"])

    def test_flush_emits_buffered_partial_tool_like_text(self) -> None:
        # '@@to' is a prefix of the marker; at flush it is ordinary speech.
        events = self._feed_all(["@@to"])
        self.assertEqual(self._text(events), "@@to")

    def test_empty_input_is_noop(self) -> None:
        self.assertEqual(self._feed_all([]), [])
        self.assertEqual(self._feed_all([""]), [])

    def test_concatenated_tool_calls_without_newline(self) -> None:
        line = (
            '@@tool {"name": "describe_context", "arguments": {}}'
            '@@tool {"name": "create_draft", "arguments": {"prompt_draft": "x@@tool y"}}'
        )
        calls = parse_tool_lines(line)
        self.assertEqual([call.name for call in calls], ["describe_context", "create_draft"])
        self.assertEqual(calls[1].arguments, {"prompt_draft": "x@@tool y"})
        events = self._feed_all([line])
        self.assertEqual([kind for kind, _ in events], ["tool", "tool"])
        self.assertEqual(len(self._text(events)), 0)

    def test_multiple_tool_lines_in_one_chunk(self) -> None:
        chunk = (
            '@@tool {"name": "describe_context"}\n'
            '@@tool ' + json.dumps({"name": "inspect_nodes", "arguments": {"intent": "x"}}) + "\n"
        )
        events = self._feed_all([chunk])
        names = [payload.name for kind, payload in events if kind == "tool"]
        self.assertEqual(names, ["describe_context", "inspect_nodes"])


if __name__ == "__main__":
    unittest.main()
