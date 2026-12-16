"""Meeting port + in-memory adapter: promote codes, cycles, AUTO lanes."""

from __future__ import annotations

import asyncio
import unittest

from miniclaw2.meeting.adapters.memory import MemoryPort
from miniclaw2.meeting.models import GateView


def run(coro):
    return asyncio.run(coro)


class MemoryPortTests(unittest.TestCase):
    def setUp(self) -> None:
        self.port = MemoryPort()
        self.port.add_project("p1")
        self.port.add_lane("p1", "planspaces.demo.work", title="Work")
        self.port.add_lane("p1", "planspaces.demo.auto", title="Auto", mode="auto")

    def test_create_draft_requires_lane(self) -> None:
        with self.assertRaises(ValueError):
            run(self.port.create_draft(
                "p1", "planspaces.missing", prompt_draft="x", motivation="m"
            ))

    def test_manual_draft_stays_virtual(self) -> None:
        node = run(self.port.create_draft(
            "p1", "planspaces.demo.work", prompt_draft="do x", motivation="label"
        ))
        self.assertEqual(node.state, "virtual")
        self.assertEqual(node.label, "label")
        self.assertEqual(node.prompt_draft, "do x")

    def test_auto_lane_promotes_before_return(self) -> None:
        node = run(self.port.create_draft(
            "p1", "planspaces.demo.auto", prompt_draft="do x", motivation="label"
        ))
        self.assertEqual(node.state, "queued")
        self.assertEqual(node.proposed_by, "meeting")
        outcome = run(self.port.promote_draft("p1", node.node_id))
        self.assertEqual(outcome.code, "already_promoted")
        self.assertTrue(outcome.ok)

    def test_cycle_rejected_on_update(self) -> None:
        a = run(self.port.create_draft(
            "p1", "planspaces.demo.work", prompt_draft="a", motivation="a"
        ))
        b = run(self.port.create_draft(
            "p1", "planspaces.demo.work", prompt_draft="b", motivation="b",
            scheduled_deps=[a.node_id],
        ))
        with self.assertRaises(ValueError):
            run(self.port.update_draft(
                "p1", a.node_id, scheduled_deps=[b.node_id]
            ))

    def test_cross_lane_deps_rejected(self) -> None:
        other = self.port.add_lane("p1", "planspaces.demo.other")
        other_node = run(self.port.create_draft(
            "p1", other.lane_id, prompt_draft="o", motivation="o"
        ))
        with self.assertRaises(ValueError):
            run(self.port.create_draft(
                "p1", "planspaces.demo.work", prompt_draft="w", motivation="w",
                scheduled_deps=[other_node.node_id],
            ))

    def test_promote_codes(self) -> None:
        outcome = run(self.port.promote_draft("nope", "x"))
        self.assertEqual(outcome.code, "project_unavailable")

        outcome = run(self.port.promote_draft("p1", "missing"))
        self.assertEqual(outcome.code, "virtual_not_found")

        op = self.port.seed_node(
            "p1", lane_id="planspaces.demo.work", kind="op", category=None,
            state="done",
        )
        outcome = run(self.port.promote_draft("p1", op.node_id))
        self.assertEqual(outcome.code, "node_not_virtual")

        obsolete = self.port.seed_node(
            "p1", lane_id="planspaces.demo.work", prompt_draft="x",
            obsolete_reason="replaced",
        )
        self.assertEqual(
            run(self.port.promote_draft("p1", obsolete.node_id)).code,
            "virtual_obsolete",
        )

        blank = self.port.seed_node(
            "p1", lane_id="planspaces.demo.work", prompt_draft="   "
        )
        self.assertEqual(
            run(self.port.promote_draft("p1", blank.node_id)).code,
            "prompt_required",
        )

        running_dep = self.port.seed_node(
            "p1", lane_id="planspaces.demo.work", prompt_draft="dep",
            state="running", proposed_by="user",
        )
        waiting = self.port.seed_node(
            "p1", lane_id="planspaces.demo.work", prompt_draft="w",
            scheduled_deps=[running_dep.node_id],
        )
        self.assertEqual(
            run(self.port.promote_draft("p1", waiting.node_id)).code,
            "dependencies_not_terminal",
        )

        missing_resume = self.port.seed_node(
            "p1", lane_id="planspaces.demo.work", prompt_draft="r",
            resume_from_node_id="gone",
        )
        self.assertEqual(
            run(self.port.promote_draft("p1", missing_resume.node_id)).code,
            "resume_source_missing",
        )

        active_resume = self.port.seed_node(
            "p1", lane_id="planspaces.demo.work", state="running",
            proposed_by="user",
        )
        resume_active = self.port.seed_node(
            "p1", lane_id="planspaces.demo.work", prompt_draft="r",
            resume_from_node_id=active_resume.node_id,
        )
        self.assertEqual(
            run(self.port.promote_draft("p1", resume_active.node_id)).code,
            "resume_source_not_terminal",
        )

        op_resume = self.port.seed_node(
            "p1", lane_id="planspaces.demo.work", kind="op", category=None,
            state="done", proposed_by="user",
        )
        resume_op = self.port.seed_node(
            "p1", lane_id="planspaces.demo.work", prompt_draft="r",
            resume_from_node_id=op_resume.node_id,
        )
        self.assertEqual(
            run(self.port.promote_draft("p1", resume_op.node_id)).code,
            "resume_session_unavailable",
        )

        preview_fail = self.port.seed_node(
            "p1", lane_id="planspaces.demo.work", prompt_draft="ok",
            preview_write_fails=True,
        )
        self.assertEqual(
            run(self.port.promote_draft("p1", preview_fail.node_id)).code,
            "preview_write_failed",
        )

        self.port.mark_git_unavailable("p1")
        ok_node = self.port.seed_node(
            "p1", lane_id="planspaces.demo.work", prompt_draft="ok"
        )
        self.assertEqual(
            run(self.port.promote_draft("p1", ok_node.node_id)).code,
            "git_unavailable",
        )

    def test_rerun_only_error_or_cancelled_and_creates_draft(self) -> None:
        done = self.port.seed_node(
            "p1", lane_id="planspaces.demo.work", state="done",
            prompt_draft="p", proposed_by="user",
        )
        with self.assertRaises(ValueError):
            run(self.port.rerun_node("p1", done.node_id))
        failed = self.port.seed_node(
            "p1", lane_id="planspaces.demo.work", state="error",
            prompt_draft="fix it", proposed_by="user",
        )
        draft = run(self.port.rerun_node("p1", failed.node_id))
        self.assertNotEqual(draft.node_id, failed.node_id)
        self.assertEqual(draft.state, "virtual")
        self.assertEqual(draft.prompt_draft, "fix it")

    def test_permission_gate_rejects_bare_voice_allow(self) -> None:
        node = self.port.seed_node(
            "p1", lane_id="planspaces.demo.work", state="awaiting_human_input",
            proposed_by="user",
        )
        gate = GateView(
            gate_id="g1", node_id=node.node_id, subtype="permission",
            tool_name="Bash", summary="run tests",
        )
        self.port.seed_gate("p1", gate)
        with self.assertRaises(ValueError):
            run(self.port.resolve_gate("p1", "g1", allow=True))
        run(self.port.resolve_gate("p1", "g1", allow=False))
        self.assertEqual(run(self.port.list_gates("p1")), [])

    def test_delete_draft_blocks_when_referenced(self) -> None:
        a = run(self.port.create_draft(
            "p1", "planspaces.demo.work", prompt_draft="a", motivation="a"
        ))
        run(self.port.create_draft(
            "p1", "planspaces.demo.work", prompt_draft="b", motivation="b",
            scheduled_deps=[a.node_id],
        ))
        with self.assertRaises(ValueError):
            run(self.port.delete_draft("p1", a.node_id))


if __name__ == "__main__":
    unittest.main()
