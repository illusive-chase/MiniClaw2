"""Voice-side coordinator: lane guard, confirmations, category, gates."""

from __future__ import annotations

import asyncio
import unittest

from miniclaw2.meeting.adapters.memory import MemoryPort
from miniclaw2.meeting.brain.coordinator import MeetingContext, MeetingCoordinator
from miniclaw2.meeting.brain.executor import DraftPlan
from miniclaw2.meeting.models import GateView


class FakeExecutor:
    def __init__(self, plan: DraftPlan) -> None:
        self._plan = plan
        self.calls: list[dict] = []

    async def plan(self, **kwargs):
        self.calls.append(kwargs)
        return self._plan


def run(coro):
    return asyncio.run(coro)


class CoordinatorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.port = MemoryPort()
        self.port.add_project("p1")
        self.port.add_lane("p1", "planspaces.demo.work")
        self.port.add_lane("p1", "planspaces.demo.auto", mode="auto")
        self.coordinator = MeetingCoordinator(self.port)
        self.coordinator.bind(MeetingContext(
            project_id="p1", lane_id="planspaces.demo.work"
        ))
        self.coordinator.draft_executor = FakeExecutor(
            DraftPlan(prompt_draft="inspect auth flow", motivation="auth check")
        )

    def test_tool_specs_are_seven(self) -> None:
        self.assertEqual(len(self.coordinator.tool_specs()), 7)

    def test_describe_context(self) -> None:
        run(self.coordinator.describe_context())
        result = run(self.coordinator.describe_context())
        self.assertEqual(result["lane_id"], "planspaces.demo.work")
        self.assertEqual(result["lane_mode"], "manual")
        self.assertEqual(result["gate_count"], 0)

    async def _run_draft_change(self, **kwargs):
        accepted = await self.coordinator.draft_change(**kwargs)
        if accepted.get("task_id"):
            task = self.coordinator._tasks[accepted["task_id"]]  # noqa: SLF001
            await task.task
        return accepted

    def test_draft_change_creates_regular_draft_in_manual_lane(self) -> None:
        accepted = run(self._run_draft_change(intent="check the auth flow"))
        self.assertEqual(accepted["status"], "accepted")
        nodes = run(self.port.list_nodes("p1"))
        self.assertEqual(len(nodes), 1)
        self.assertEqual(nodes[0].category, "regular")
        self.assertEqual(nodes[0].state, "virtual")

    async def _draft_sync(self, intent: str):
        return await self.coordinator._run_draft(  # noqa: SLF001
            project_id="p1",
            lane_id="planspaces.demo.work",
            lane_mode="manual",
            intent=intent,
            category="regular",
            include_visual=False,
            selected_node_ids=[],
        )

    def test_auto_lane_requires_ack(self) -> None:
        result = run(self.coordinator.draft_change(
            "add a test", lane_hint="planspaces.demo.auto"
        ))
        self.assertEqual(result["status"], "needs_ack")
        self.assertEqual(result["lane_mode"], "auto")
        self.assertEqual(run(self.port.list_nodes("p1")), [])
        accepted = run(self.coordinator.draft_change(
            "add a test", lane_hint="planspaces.demo.auto", confirmed_auto=True
        ))
        self.assertEqual(accepted["status"], "accepted")

    def test_promote_requires_confirmation(self) -> None:
        node = run(self.port.create_draft(
            "p1", "planspaces.demo.work", prompt_draft="x", motivation="x"
        ))
        denied = run(self.coordinator.promote_draft(node.node_id))
        self.assertEqual(denied["status"], "needs_confirmation")
        self.assertEqual(run(self.port.get_node("p1", node.node_id)).state, "virtual")
        ok = run(self.coordinator.promote_draft(node.node_id, confirmed=True))
        self.assertTrue(ok["ok"])
        self.assertEqual(run(self.port.get_node("p1", node.node_id)).state, "queued")

    def test_rerun_requires_confirmation_and_reports_new_draft(self) -> None:
        failed = self.port.seed_node(
            "p1", lane_id="planspaces.demo.work", state="error",
            prompt_draft="p", proposed_by="user",
        )
        denied = run(self.coordinator.rerun_node(failed.node_id))
        self.assertEqual(denied["status"], "needs_confirmation")
        ok = run(self.coordinator.rerun_node(failed.node_id, confirmed=True))
        self.assertEqual(ok["status"], "accepted")
        self.assertNotEqual(ok["created_draft_id"], failed.node_id)
        self.assertIn("重跑草稿", ok["message"])

    def test_stop_node_interrupts(self) -> None:
        running = self.port.seed_node(
            "p1", lane_id="planspaces.demo.work", state="running",
            proposed_by="user",
        )
        result = run(self.coordinator.stop_node(running.node_id))
        self.assertTrue(result["ok"])
        self.assertEqual(run(self.port.get_node("p1", running.node_id)).state, "cancelled")

    def test_permission_gate_rejected_by_voice_ask_user_allowed(self) -> None:
        node = self.port.seed_node(
            "p1", lane_id="planspaces.demo.work", state="awaiting_human_input",
            proposed_by="user",
        )
        self.port.seed_gate("p1", GateView(
            gate_id="gperm", node_id=node.node_id, subtype="permission",
            tool_name="Bash", summary="run tests",
        ))
        self.port.seed_gate("p1", GateView(
            gate_id="gask", node_id=node.node_id, subtype="ask_user",
            tool_name="AskUserQuestion", summary="which db?",
        ))
        denied = run(self.coordinator.resolve_gate("gperm", allow=True))
        self.assertEqual(denied["status"], "rejected")
        ok = run(self.coordinator.resolve_gate("gask", allow=True, message="postgres"))
        self.assertEqual(ok["status"], "completed")
        remaining = [g.gate_id for g in run(self.port.list_gates("p1"))]
        self.assertEqual(remaining, ["gperm"])

    def test_category_defaults_regular_and_executor_cannot_escalate(self) -> None:
        accepted = run(self._run_draft_change(
            intent="reorganize", category="planning"
        ))
        self.assertEqual(accepted["status"], "accepted")
        call = self.coordinator.draft_executor.calls[-1]
        self.assertEqual(call["category"], "planning")

        # Without an explicit category the executor is called with regular.
        accepted = run(self._run_draft_change(intent="do a thing"))
        self.assertEqual(accepted["status"], "accepted")
        call = self.coordinator.draft_executor.calls[-1]
        self.assertEqual(call["category"], "regular")

    def test_focus_update(self) -> None:
        self.coordinator.update_focus(
            lane_id="planspaces.demo.work",
            selected_node_ids=["n1"],
            viewport={"x": 1.0},
        )
        self.assertEqual(self.coordinator.context.selected_node_ids, ["n1"])


if __name__ == "__main__":
    unittest.main()
