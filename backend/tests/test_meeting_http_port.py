"""HTTP adapter against the real meeting routes, plus token endpoint."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI

from miniclaw2.domain import Category, Node, NodeKind, NodeState, Project
from miniclaw2.meeting.adapters.http import HttpWorkspacePort, PortError
from miniclaw2.meeting.routes import install_meeting_routes

try:
    import httpx2 as httpx
except ImportError:  # pragma: no cover
    import httpx  # type: ignore[no-redef]


class FakePromotion:
    def __init__(self, node, code=None, message=""):
        self.node = node
        self.code = code
        self.message = message


class FakeRegistry:
    def __init__(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = SimpleNamespace(root=Path(self._tmp.name))
        self.project = Project(id="p1", root_path=self._tmp.name, name="Demo")
        self.nodes: dict[str, Node] = {}
        self.gates: list[dict] = []
        self.resolved: list[tuple[str, bool, str]] = []
        self._seq = 0

    def cleanup(self) -> None:
        self._tmp.cleanup()

    def get_project(self, sid: str):
        return self.project if sid == "p1" else None

    def list_projects(self):
        return [self.project]

    def list_nodes(self, sid: str):
        return list(self.nodes.values()) if sid == "p1" else None

    def get_node(self, sid: str, nid: str):
        return self.nodes.get(nid)

    def create_virtual(self, sid, *, prompt_draft, category="regular", motivation=None,
                       scheduled_deps=None, model_preset_id=None, planspace_id=None,
                       _proposed_by="user"):
        self._seq += 1
        node = Node(
            id=f"n{self._seq}",
            project_id=sid,
            category=Category(category),
            state=NodeState.VIRTUAL,
            prompt_draft=prompt_draft,
            summary=motivation or "",
            scheduled_deps=scheduled_deps or [],
            planspace_id=planspace_id,
            proposed_by=None,
            model_preset_id=model_preset_id or "gpt-5.5",
        )
        self.nodes[node.id] = node
        return node

    def update_virtual(self, sid, nid, **kwargs):
        node = self.nodes.get(nid)
        if node is None or node.state is not NodeState.VIRTUAL:
            return None
        for key, value in kwargs.items():
            if key == "motivation":
                node.summary = value or ""
            elif hasattr(node, key):
                setattr(node, key, value)
        return node

    def delete_virtual(self, sid, nid):
        if nid not in self.nodes:
            return False, []
        del self.nodes[nid]
        return True, []

    def promote_virtual_result(self, sid, nid):
        node = self.nodes.get(nid)
        if node is None:
            return FakePromotion(None, "virtual_not_found", "missing")
        node.state = NodeState.QUEUED
        node.proposed_by = "meeting"
        return FakePromotion(node, None, "ok")

    def rerun_node(self, sid, nid):
        node = self.nodes.get(nid)
        if node is None or node.state not in {NodeState.ERROR, NodeState.CANCELLED}:
            raise ValueError("only error/cancelled nodes support rerun")
        return self.create_virtual(
            sid, prompt_draft=node.prompt or "p", motivation="rerun"
        )

    def interrupt(self, sid, nid):
        node = self.nodes.get(nid)
        if node is None:
            return False
        node.state = NodeState.CANCELLED
        return True

    def list_pending_gates(self, sid):
        return list(self.gates)

    def resolve_gate(self, sid, gid, *, allow, message="", source="web"):
        if not any(g["gate_id"] == gid for g in self.gates):
            return False
        self.gates = [g for g in self.gates if g["gate_id"] != gid]
        self.resolved.append((gid, allow, message))
        return True


def run(coro):
    return asyncio.run(coro)


class _StubLauncher:
    def __init__(self) -> None:
        self.base_url = "http://127.0.0.1:9999"
        self.calls: list[str | None] = []

    def ensure_running(self, *, workspace_url: str | None = None) -> str:
        self.calls.append(workspace_url)
        return self.base_url


class HttpPortTests(unittest.TestCase):
    def setUp(self) -> None:
        self.registry = FakeRegistry()
        self.launcher = _StubLauncher()
        self.app = FastAPI()
        install_meeting_routes(
            self.app,
            registry=self.registry,
            require_execution_project=lambda sid: None,
            meeting_launcher=self.launcher,
        )
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app),
            base_url="http://test",
        )
        self.port = HttpWorkspacePort("http://test", client=self.client)

    def tearDown(self) -> None:
        run(self.client.aclose())
        self.registry.cleanup()

    def test_draft_lifecycle(self) -> None:
        created = run(self.port.create_draft(
            "p1", "planspaces.demo.work", prompt_draft="do x", motivation="label"
        ))
        self.assertEqual(created.state, "virtual")
        self.assertEqual(created.label, "label")
        fetched = run(self.port.get_node("p1", created.node_id))
        self.assertEqual(fetched.node_id, created.node_id)
        updated = run(self.port.update_draft(
            "p1", created.node_id, prompt_draft="do y", motivation="new label"
        ))
        self.assertEqual(updated.motivation, "new label")
        outcome = run(self.port.promote_draft("p1", created.node_id))
        self.assertTrue(outcome.ok)
        self.assertEqual(outcome.node.state, "queued")
        listed = run(self.port.list_nodes("p1"))
        self.assertTrue(any(node.node_id == created.node_id for node in listed))

    def test_delete_and_routes_errors(self) -> None:
        created = run(self.port.create_draft(
            "p1", "planspaces.demo.work", prompt_draft="do x", motivation="label"
        ))
        run(self.port.delete_draft("p1", created.node_id))
        self.assertIsNone(self.registry.nodes.get(created.node_id))
        with self.assertRaises(PortError):
            run(self.port.get_node("p1", created.node_id))

    def test_interrupt_and_gates(self) -> None:
        created = run(self.port.create_draft(
            "p1", "planspaces.demo.work", prompt_draft="do x", motivation="label"
        ))
        self.assertTrue(run(self.port.interrupt_node("p1", created.node_id)))
        self.registry.gates = [{
            "gate_id": "g1", "node_id": created.node_id,
            "subtype": "ask_user", "tool_name": "AskUserQuestion",
            "summary": "which db?",
        }]
        gates = run(self.port.list_gates("p1"))
        self.assertEqual(gates[0].gate_id, "g1")
        run(self.port.resolve_gate("p1", "g1", allow=True, message="postgres"))
        self.assertEqual(self.registry.resolved, [("g1", True, "postgres")])
        self.assertEqual(run(self.port.list_gates("p1")), [])

    def test_global_token_and_projects_endpoint(self) -> None:
        from miniclaw2.meeting.local_config import load_meeting_local
        from miniclaw2.meeting.token import verify_token

        res = run(self.client.post("/meeting/token"))
        self.assertEqual(res.status_code, 200, res.text)
        payload = res.json()
        self.assertEqual(payload["project_id"], "")
        secret = load_meeting_local(self.registry.store.root).join_secret
        claims = verify_token(secret, payload["join_token"])
        self.assertEqual(claims.project_id, "")
        # A global token is accepted for any project's meeting routes too.
        verify_token(secret, payload["join_token"], project_id="p1")
        projects = run(self.port.list_projects())
        self.assertEqual([item.project_id for item in projects], ["p1"])
        listed = run(self.client.get("/meeting/projects"))
        self.assertEqual(listed.status_code, 200, listed.text)
        self.assertEqual(listed.json()[0]["project_id"], "p1")

    def test_meeting_models_groups_presets_by_predefined_provider(self) -> None:
        res = run(self.client.get("/meeting/models"))
        self.assertEqual(res.status_code, 200, res.text)
        payload = res.json()
        self.assertEqual(payload["default_model_preset_id"], "gpt-5.6")
        providers = {item["provider"]: item for item in payload["providers"]}
        self.assertEqual(
            list(providers), ["claude", "tclaude", "codex", "agy"]
        )
        self.assertEqual(providers["claude"]["label"], "Claude Code")
        codex_ids = [
            model["preset_id"] for model in providers["codex"]["models"]
        ]
        self.assertIn("gpt-5.6", codex_ids)
        # Compatibility presets are not selectable for new work.
        self.assertNotIn("gpt-5.5", codex_ids)
        agy_models = providers["agy"]["models"]
        self.assertEqual(agy_models[0]["model"], "gemini-4-neon-high")
        # The project-scoped alias serves the same catalog.
        scoped = run(self.client.get("/sessions/p1/meeting/models"))
        self.assertEqual(scoped.json(), payload)
        missing = run(self.client.get("/sessions/nope/meeting/models"))
        self.assertEqual(missing.status_code, 404)

    def test_token_endpoint_issues_verifiable_token(self) -> None:
        from miniclaw2.meeting.local_config import load_meeting_local
        from miniclaw2.meeting.token import verify_token

        res = run(self.client.post("/sessions/p1/meeting/token"))
        self.assertEqual(res.status_code, 200, res.text)
        payload = res.json()
        self.assertTrue(payload["meeting_id"].startswith("m_"))
        self.assertEqual(payload["protocol"], "openskydive-v1")
        self.assertTrue(payload["ws_url"].endswith("/v1/session"))
        self.assertTrue(payload["ws_url"].startswith("ws://127.0.0.1:9999/"))
        self.assertNotIn("ice_servers", payload)
        self.assertEqual(len(self.launcher.calls), 1)
        self.assertTrue(payload["speech"]["stt"])
        self.assertTrue(payload["speech"]["models"])
        self.assertTrue(payload["models"]["providers"])
        secret = load_meeting_local(self.registry.store.root).join_secret
        claims = verify_token(secret, payload["join_token"], project_id="p1")
        self.assertEqual(claims.meeting_id, payload["meeting_id"])
        missing = run(self.client.post("/sessions/nope/meeting/token"))
        self.assertEqual(missing.status_code, 404)


if __name__ == "__main__":
    unittest.main()
