"""Execution brain: spoken intent -> structured DraftPlan."""

from __future__ import annotations

import asyncio
import json
import unittest

from miniclaw2.meeting.brain.executor import ExecutorBrain


class FakeClient:
    def __init__(self, reply: str) -> None:
        self.reply = reply
        self.calls: list[list[dict[str, str]]] = []

    async def complete(self, messages, *, model=None):
        self.calls.append(messages)
        return self.reply


def run(coro):
    return asyncio.run(coro)


VALID = json.dumps({
    "prompt_draft": "Inspect the auth flow and report where it blocks.",
    "motivation": "auth flow check",
    "category": "regular",
    "target_node_id": None,
    "scheduled_deps": [],
})


class ExecutorTests(unittest.TestCase):
    def test_spoken_intent_becomes_prompt_draft(self) -> None:
        client = FakeClient(VALID)
        brain = ExecutorBrain(client)
        plan = run(brain.plan(
            intent="check the auth flow downstream",
            project_id="p1",
            lane_id="planspaces.demo.work",
        ))
        self.assertEqual(plan.prompt_draft, "Inspect the auth flow and report where it blocks.")
        self.assertEqual(plan.motivation, "auth flow check")
        self.assertEqual(plan.category, "regular")
        self.assertIsNone(plan.target_node_id)
        # The system prompt asks for a prompt draft, not a graph patch.
        self.assertIn("prompt_draft", client.calls[0][0]["content"])
        payload = json.loads(client.calls[0][1]["content"])
        self.assertEqual(payload["intent"], "check the auth flow downstream")
        self.assertEqual(payload["lane_id"], "planspaces.demo.work")

    def test_code_fenced_json_accepted(self) -> None:
        client = FakeClient("```json\n" + VALID + "\n```")
        plan = run(ExecutorBrain(client).plan(
            intent="x", project_id="p", lane_id="l",
        ))
        self.assertEqual(plan.motivation, "auth flow check")

    def test_invalid_json_and_empty_prompt_rejected(self) -> None:
        with self.assertRaises(ValueError):
            run(ExecutorBrain(FakeClient("not json")).plan(
                intent="x", project_id="p", lane_id="l",
            ))
        bad = json.dumps({"prompt_draft": "   ", "motivation": "m"})
        with self.assertRaises(ValueError):
            run(ExecutorBrain(FakeClient(bad)).plan(
                intent="x", project_id="p", lane_id="l",
            ))

    def test_planning_escalation_blocked_when_request_was_regular(self) -> None:
        reply = json.dumps({
            "prompt_draft": "replan everything",
            "motivation": "replan",
            "category": "planning",
        })
        plan = run(ExecutorBrain(FakeClient(reply)).plan(
            intent="x", project_id="p", lane_id="l",
        ))
        self.assertEqual(plan.category, "regular")

    def test_invalid_category_and_deps_rejected(self) -> None:
        reply = json.dumps({"prompt_draft": "x", "category": "bogus"})
        with self.assertRaises(ValueError):
            run(ExecutorBrain(FakeClient(reply)).plan(
                intent="x", project_id="p", lane_id="l",
            ))
        reply = json.dumps({"prompt_draft": "x", "scheduled_deps": [1]})
        with self.assertRaises(ValueError):
            run(ExecutorBrain(FakeClient(reply)).plan(
                intent="x", project_id="p", lane_id="l",
            ))

    def test_investigation_intent_targets_agent_node_prompt(self) -> None:
        reply = json.dumps({
            "prompt_draft": "Investigate why node X is stuck and summarize the blocker.",
            "motivation": "investigate blocker",
        })
        plan = run(ExecutorBrain(FakeClient(reply)).plan(
            intent="看看这块为什么卡住了", project_id="p", lane_id="l",
        ))
        self.assertIn("Investigate", plan.prompt_draft)
        self.assertIsNone(plan.target_node_id)


if __name__ == "__main__":
    unittest.main()
