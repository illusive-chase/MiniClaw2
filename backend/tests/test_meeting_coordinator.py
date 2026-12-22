"""Meeting coordinator: single-agent tool surface and policy layer."""

from __future__ import annotations

import asyncio
import unittest

from miniclaw2.meeting.adapters.memory import MemoryPort
from miniclaw2.meeting.brain.coordinator import (
    TOOL_SPECS,
    MeetingContext,
    MeetingCoordinator,
)
from miniclaw2.meeting.models import GateView


def run(coro):
    return asyncio.run(coro)


class CoordinatorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.port = MemoryPort()
        self.port.add_project("p1")
        self.port.add_lane("p1", "planspaces.demo.work")
        self.port.add_lane("p1", "planspaces.demo.auto", mode="auto")
        self.port.add_lane("p1", "planspaces.demo.old", archived=True)
        self.coordinator = MeetingCoordinator(self.port)
        self.coordinator.bind(MeetingContext(
            project_id="p1", lane_id="planspaces.demo.work"
        ))

    def test_tool_specs_expose_draft_authoring_but_no_executor_brain(self) -> None:
        names = {spec["name"] for spec in self.coordinator.tool_specs()}
        self.assertEqual(
            names,
            {
                "list_projects",
                "list_lanes",
                "select_project",
                "select_lane",
                "describe_context",
                "inspect_nodes",
                "create_draft",
                "update_draft",
                "delete_draft",
                "promote_draft",
                "rerun_node",
                "stop_node",
                "list_gates",
                "resolve_gate",
            },
        )
        self.assertNotIn("draft_change", names)
        self.assertEqual(len(TOOL_SPECS), len(names))

    def test_describe_context(self) -> None:
        result = run(self.coordinator.describe_context())
        self.assertEqual(result["lane_id"], "planspaces.demo.work")
        self.assertEqual(result["lane_mode"], "manual")
        self.assertEqual(result["gate_count"], 0)

    def test_inspect_nodes_returns_summary_and_caps_list(self) -> None:
        for index in range(25):
            self.port.seed_node(
                "p1", lane_id="planspaces.demo.work", prompt_draft=f"n{index}"
            )
        result = run(self.coordinator.inspect_nodes(intent="看看"))
        self.assertEqual(result["status"], "completed")
        self.assertIn("25 nodes", result["summary"])
        self.assertEqual(len(result["nodes"]), 20)

    def test_create_draft_creates_regular_draft_in_manual_lane(self) -> None:
        result = run(self.coordinator.create_draft(
            prompt_draft="检查 auth 流程", motivation="auth 检查"
        ))
        self.assertEqual(result["status"], "created")
        nodes = run(self.port.list_nodes("p1"))
        self.assertEqual(len(nodes), 1)
        self.assertEqual(nodes[0].category, "regular")
        self.assertEqual(nodes[0].state, "virtual")
        self.assertEqual(nodes[0].prompt_draft, "检查 auth 流程")
        self.assertEqual(nodes[0].motivation, "auth 检查")

    def test_create_draft_requires_non_empty_prompt(self) -> None:
        result = run(self.coordinator.create_draft(prompt_draft="   "))
        self.assertEqual(result["status"], "error")
        self.assertEqual(run(self.port.list_nodes("p1")), [])

    def test_create_draft_unknown_and_archived_lane_rejected(self) -> None:
        unknown = run(self.coordinator.create_draft(
            prompt_draft="x", lane_hint="planspaces.missing"
        ))
        self.assertEqual(unknown["status"], "error")
        archived = run(self.coordinator.create_draft(
            prompt_draft="x", lane_hint="planspaces.demo.old"
        ))
        self.assertEqual(archived["status"], "error")
        self.assertIn("archived", archived["message"])

    def test_auto_lane_requires_ack(self) -> None:
        result = run(self.coordinator.create_draft(
            prompt_draft="加个测试", lane_hint="planspaces.demo.auto"
        ))
        self.assertEqual(result["status"], "needs_ack")
        self.assertEqual(result["lane_mode"], "auto")
        self.assertEqual(run(self.port.list_nodes("p1")), [])
        created = run(self.coordinator.create_draft(
            prompt_draft="加个测试",
            lane_hint="planspaces.demo.auto",
            confirmed_auto=True,
        ))
        self.assertEqual(created["status"], "created")
        self.assertEqual(created["node"]["state"], "queued")

    def test_category_defaults_regular_and_explicit_planning_is_honoured(self) -> None:
        regular = run(self.coordinator.create_draft(prompt_draft="do a thing"))
        self.assertEqual(regular["node"]["category"], "regular")
        planning = run(self.coordinator.create_draft(
            prompt_draft="reorganize", category="planning"
        ))
        self.assertEqual(planning["node"]["category"], "planning")

    def test_default_category_config_is_used_when_category_omitted(self) -> None:
        other = MeetingCoordinator(self.port, default_category="review")
        other.bind(MeetingContext(project_id="p1", lane_id="planspaces.demo.work"))
        result = run(other.create_draft(prompt_draft="review it"))
        self.assertEqual(result["node"]["category"], "review")

    def test_update_draft_edits_and_validates(self) -> None:
        created = run(self.coordinator.create_draft(prompt_draft="old"))
        node_id = created["node"]["node_id"]
        updated = run(self.coordinator.update_draft(
            node_id, prompt_draft="new", motivation="label"
        ))
        self.assertEqual(updated["status"], "updated")
        self.assertEqual(updated["node"]["prompt_draft"], "new")
        self.assertEqual(updated["node"]["motivation"], "label")
        self.assertEqual(
            run(self.coordinator.update_draft(node_id))["status"], "error"
        )
        self.assertEqual(
            run(self.coordinator.update_draft(node_id, prompt_draft="  "))["status"],
            "error",
        )

    def test_delete_draft_requires_confirmation(self) -> None:
        created = run(self.coordinator.create_draft(prompt_draft="x"))
        node_id = created["node"]["node_id"]
        denied = run(self.coordinator.delete_draft(node_id))
        self.assertEqual(denied["status"], "needs_confirmation")
        self.assertIsNotNone(run(self.port.get_node("p1", node_id)))
        ok = run(self.coordinator.delete_draft(node_id, confirmed=True))
        self.assertEqual(ok["status"], "deleted")
        with self.assertRaises(KeyError):
            run(self.port.get_node("p1", node_id))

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
        listed = run(self.coordinator.list_gates())
        self.assertEqual({g["gate_id"] for g in listed["gates"]}, {"gperm", "gask"})
        denied = run(self.coordinator.resolve_gate("gperm", allow=True))
        self.assertEqual(denied["status"], "rejected")
        ok = run(self.coordinator.resolve_gate("gask", allow=True, message="postgres"))
        self.assertEqual(ok["status"], "completed")
        remaining = [g.gate_id for g in run(self.port.list_gates("p1"))]
        self.assertEqual(remaining, ["gperm"])

    def test_call_tool_validates_arguments_and_dispatches(self) -> None:
        self.assertEqual(
            run(self.coordinator.call_tool("nope"))["status"], "error"
        )
        self.assertEqual(
            run(self.coordinator.call_tool("create_draft", {}))["status"], "error"
        )
        self.assertEqual(
            run(self.coordinator.call_tool(
                "create_draft", {"prompt_draft": "x", "bogus": 1}
            ))["status"],
            "error",
        )
        result = run(self.coordinator.call_tool(
            "create_draft", {"prompt_draft": "made via call_tool"}
        ))
        self.assertEqual(result["status"], "created")
        context = run(self.coordinator.call_tool("describe_context"))
        self.assertEqual(context["lane_id"], "planspaces.demo.work")

    def test_call_tool_turns_port_errors_into_data(self) -> None:
        result = run(self.coordinator.call_tool(
            "update_draft", {"node_id": "missing", "prompt_draft": "x"}
        ))
        self.assertEqual(result["status"], "error")

    def test_global_meeting_selects_project_and_lane_by_name(self) -> None:
        self.port.add_project("p2", name="Voice Demo")
        self.port.add_lane("p2", "planspaces.demo.chat", title="聊天")
        coordinator = MeetingCoordinator(self.port)
        coordinator.bind(MeetingContext())

        described = run(coordinator.describe_context())
        self.assertEqual(described["project_id"], "")
        denied = run(coordinator.create_draft(prompt_draft="x"))
        self.assertEqual(denied["status"], "error")
        self.assertEqual(denied["code"], "project_required")

        projects = run(coordinator.list_projects())
        self.assertEqual(
            {item["project_id"] for item in projects["projects"]},
            {"p1", "p2"},
        )
        unknown = run(coordinator.select_project("不存在"))
        self.assertEqual(unknown["status"], "error")

        selected = run(coordinator.select_project("voice demo"))
        self.assertEqual(selected["status"], "completed")
        self.assertEqual(selected["project"]["project_id"], "p2")
        self.assertEqual(coordinator.context.project_id, "p2")
        self.assertEqual(coordinator.context.lane_id, "")
        self.assertTrue(any(lane["title"] == "聊天" for lane in selected["lanes"]))

        lane_required = run(coordinator.create_draft(prompt_draft="x"))
        self.assertEqual(lane_required["status"], "error")
        self.assertEqual(lane_required["code"], "lane_required")
        chosen = run(coordinator.select_lane("聊天"))
        self.assertEqual(chosen["status"], "completed")
        self.assertEqual(coordinator.context.lane_id, "planspaces.demo.chat")
        created = run(coordinator.create_draft(prompt_draft="做点事"))
        self.assertEqual(created["status"], "created")
        self.assertEqual(created["node"]["lane_id"], "planspaces.demo.chat")

        switched = run(coordinator.select_project("p1"))
        self.assertEqual(switched["status"], "completed")
        self.assertEqual(coordinator.context.lane_id, "")
        lanes = run(coordinator.list_lanes())
        self.assertEqual(lanes["project_id"], "p1")
        self.assertEqual(
            {lane["lane_id"] for lane in lanes["lanes"]},
            {"planspaces.demo.work", "planspaces.demo.auto", "planspaces.demo.old"},
        )

    def test_global_meeting_lists_lanes_of_named_project_without_switching(self) -> None:
        self.port.add_project("p2", name="Voice Demo")
        self.port.add_lane("p2", "planspaces.demo.chat", title="聊天")
        coordinator = MeetingCoordinator(self.port)
        coordinator.bind(MeetingContext())
        listed = run(coordinator.list_lanes(project="Voice Demo"))
        self.assertEqual(listed["status"], "completed")
        self.assertEqual(listed["project_id"], "p2")
        self.assertEqual(listed["lanes"][0]["title"], "聊天")
        self.assertEqual(coordinator.context.project_id, "")

    def test_focus_update(self) -> None:
        self.coordinator.update_focus(
            lane_id="planspaces.demo.work",
            selected_node_ids=["n1"],
            viewport={"x": 1.0},
        )
        self.assertEqual(self.coordinator.context.selected_node_ids, ["n1"])


if __name__ == "__main__":
    unittest.main()
