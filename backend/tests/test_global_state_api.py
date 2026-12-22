from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from miniclaw2.app import create_app
from miniclaw2.global_config import GlobalConfig, load_global_config
from miniclaw2.registry import ProjectRegistry
from miniclaw2.store import Store
from miniclaw2.templates import user_templates_root


class GlobalStateApiTest(unittest.TestCase):

    def setUp(self) -> None:
        self.home = tempfile.TemporaryDirectory()
        self.workspace = tempfile.TemporaryDirectory()
        self.root = Path(self.home.name)
        self.registry = ProjectRegistry(Store(self.root))
        self.client = TestClient(create_app(self.registry))

    def tearDown(self) -> None:
        self.workspace.cleanup()
        self.home.cleanup()

    def test_store_bootstraps_editable_global_config(self) -> None:
        response = self.client.get("/global-state")

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["config_path"], str(self.root / "config.json"))
        self.assertEqual(body["defaults"]["default_model_preset_id"], "gpt-5.6")
        self.assertTrue(body["defaults"]["codex_rate_limit_auto_retry"])
        self.assertEqual(body["code_review"]["model_preset_id"], "gpt-5.6")
        self.assertEqual(
            body["tool_requests"],
            {"timeout_seconds": 120, "timeout_action": "accept"},
        )
        self.assertNotIn("updates", body)
        self.assertTrue((self.root / "config.json").is_file())
        persisted = json.loads((self.root / "config.json").read_text())
        self.assertEqual(
            [item["id"] for item in persisted["model_presets"]],
            [item["id"] for item in body["model_presets"]],
        )
        self.assertEqual(
            body["sync"]["remote"],
            {"ahead": 0, "behind": 0, "ref_at": None, "error": None},
        )

    def test_remote_check_requires_configured_sync(self) -> None:
        response = self.client.post("/global-state/sync/check")

        self.assertEqual(response.status_code, 409)
        self.assertIn("not configured", response.json()["detail"])


    def test_retired_startup_preference_endpoint_is_gone(self) -> None:
        response = self.client.patch(
            "/global-state/updates", json={"check_on_startup": False}
        )

        self.assertEqual(response.status_code, 404)

    def test_presets_are_created_replaced_and_deleted_from_config(self) -> None:
        preset = {
            "id": "local-fast",
            "label": "Local fast",
            "provider": "codex",
            "model": "local-model",
            "reasoning_effort": "low",
            "status": "active",
        }
        created = self.client.post("/global-state/model-presets", json=preset)
        self.assertEqual(created.status_code, 201)
        self.assertIn(
            "local-fast",
            {item["id"] for item in created.json()["model_presets"]},
        )

        preset["label"] = "Local fast v2"
        replaced = self.client.put(
            "/global-state/model-presets/local-fast",
            json=preset,
        )
        self.assertEqual(replaced.status_code, 200)
        current = next(
            item
            for item in replaced.json()["model_presets"]
            if item["id"] == "local-fast"
        )
        self.assertEqual(current["label"], "Local fast v2")

        deleted = self.client.delete("/global-state/model-presets/local-fast")
        self.assertEqual(deleted.status_code, 204)
        ids = {
            item["id"]
            for item in self.client.get("/model-presets").json()
        }
        self.assertNotIn("local-fast", ids)

    def test_default_preset_cannot_be_deleted(self) -> None:
        response = self.client.delete("/global-state/model-presets/gpt-5.6")

        self.assertEqual(response.status_code, 409)
        self.assertIn("default", response.json()["detail"])

    def test_tclaude_preset_can_be_created_selected_and_persisted(self) -> None:
        preset = {
            "id": "custom-tclaude",
            "label": "TClaude 自定义",
            "provider": "tclaude",
            "model": "opus",
            "reasoning_effort": "high",
        }
        self.assertEqual(
            self.client.post("/global-state/model-presets", json=preset).status_code,
            201,
        )
        response = self.client.post("/sessions", json={
            "cwd": self.workspace.name,
            "name": "TClaude 测试",
            "icon": {"glyph": "code", "hue": "coral"},
            "model_preset_id": preset["id"],
        })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["provider"], "tclaude")
        saved = load_global_config(self.root)
        self.assertEqual(
            next(item for item in saved.model_presets if item.id == preset["id"]).provider,
            "tclaude",
        )

    def test_legacy_user_template_matrix_does_not_block_preset_deletion(self) -> None:
        preset = {
            "id": "legacy-matrix-only",
            "label": "Legacy matrix only",
            "provider": "codex",
            "model": "legacy-model",
            "status": "active",
        }
        self.assertEqual(
            self.client.post("/global-state/model-presets", json=preset).status_code,
            201,
        )
        template_root = user_templates_root(self.root) / "legacy-matrix"
        (template_root / "prompts").mkdir(parents=True)
        (template_root / "template.yaml").write_text(
            "\n".join(
                [
                    "schema_version: 2",
                    "name: Legacy matrix",
                    "brief: Compatibility fixture.",
                    "allowed_model_preset_ids:",
                    "  - legacy-matrix-only",
                    "lane_mode: manual",
                    "",
                ]
            ),
            encoding="utf-8",
        )
        (template_root / "lane.yaml").write_text(
            "\n".join(
                [
                    "nodes:",
                    "  - id: n0",
                    "    kind: agent",
                    "    category: regular",
                    "    prompt_file: prompts/n0.md",
                    "",
                ]
            ),
            encoding="utf-8",
        )
        (template_root / "prompts" / "n0.md").write_text(
            "Run without an authored model.\n",
            encoding="utf-8",
        )

        deleted = self.client.delete(
            "/global-state/model-presets/legacy-matrix-only"
        )

        self.assertEqual(deleted.status_code, 204)

    def test_store_specific_preset_can_create_session(self) -> None:
        preset = {
            "id": "store-custom",
            "label": "Store custom",
            "provider": "codex",
            "model": "store-model",
            "status": "active",
        }
        created_preset = self.client.post(
            "/global-state/model-presets",
            json=preset,
        )
        self.assertEqual(created_preset.status_code, 201)

        created_session = self.client.post(
            "/sessions",
            json={
                "cwd": self.workspace.name,
                "model_preset_id": "store-custom",
                "name": "Project",
                "icon": {"glyph": "code", "hue": "coral"},
            },
        )
        self.assertEqual(created_session.status_code, 200)
        self.assertEqual(created_session.json()["model_preset_id"], "store-custom")
        self.assertEqual(created_session.json()["provider"], "codex")

        node = self.registry.start_node(
            created_session.json()["id"],
            "Use the custom preset",
            model_preset_id="store-custom",
        )
        self.assertIsNotNone(node)
        assert node is not None
        self.assertEqual(node.model_preset_id, "store-custom")
        self.assertEqual(node.provider, "codex")

    def test_global_defaults_apply_when_create_fields_are_omitted(self) -> None:
        updated = self.client.patch(
            "/global-state/defaults",
            json={
                "default_model_preset_id": "opus-4-8",
                "auto_commit": True,
                "preferred_language": "zh-CN",
                "concurrency": 3,
                "codex_rate_limit_auto_retry": False,
            },
        )
        self.assertEqual(updated.status_code, 200)

        created = self.client.post(
            "/sessions",
            json={"cwd": self.workspace.name, "name": "Project", "icon": {"glyph": "code", "hue": "coral"}},
        )
        self.assertEqual(created.status_code, 200)
        body = created.json()
        self.assertEqual(body["model_preset_id"], "opus-4-8")
        self.assertEqual(body["preferred_language"], "Simplified Chinese")
        self.assertEqual(body["concurrency"], 3)
        self.assertFalse(updated.json()["defaults"]["codex_rate_limit_auto_retry"])
        project = self.registry.get_project(body["id"])
        self.assertIsNotNone(project)
        assert project is not None
        self.assertTrue(project.settings_override["auto_commit"])

    def test_tool_request_settings_are_global_and_patchable(self) -> None:
        updated = self.client.patch(
            "/global-state/tool-requests",
            json={"timeout_seconds": 45, "timeout_action": "reject"},
        )

        self.assertEqual(updated.status_code, 200)
        self.assertEqual(
            updated.json()["tool_requests"],
            {"timeout_seconds": 45, "timeout_action": "reject"},
        )
        persisted = json.loads((self.root / "config.json").read_text())
        self.assertEqual(persisted["tool_requests"], updated.json()["tool_requests"])

    def test_code_review_settings_are_global_and_patchable(self) -> None:
        updated = self.client.patch(
            "/global-state/code-review",
            json={"model_preset_id": "opus-4-8"},
        )

        self.assertEqual(updated.status_code, 200)
        self.assertEqual(
            updated.json()["code_review"],
            {"model_preset_id": "opus-4-8"},
        )
        persisted = json.loads((self.root / "config.json").read_text())
        self.assertEqual(persisted["code_review"], updated.json()["code_review"])

        deleted = self.client.delete("/global-state/model-presets/opus-4-8")
        self.assertEqual(deleted.status_code, 409)
        self.assertIn("code review", deleted.json()["detail"])

    def test_legacy_config_without_tool_request_settings_gets_defaults(self) -> None:
        payload = json.loads((self.root / "config.json").read_text())
        payload.pop("tool_requests", None)
        (self.root / "config.json").write_text(json.dumps(payload), encoding="utf-8")

        response = self.client.get("/global-state")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json()["tool_requests"],
            {"timeout_seconds": 120, "timeout_action": "accept"},
        )


    def test_model_constructed_legacy_config_requires_migration(self) -> None:
        current = load_global_config(self.root)

        with self.assertRaises(ValueError):
            GlobalConfig(defaults=current.defaults, model_presets=current.model_presets)


    def test_duplicate_preset_id_is_rejected(self) -> None:
        existing = self.client.get("/global-state").json()["model_presets"][0]
        response = self.client.post("/global-state/model-presets", json=existing)
        self.assertEqual(response.status_code, 409)

    def test_model_presets_can_be_reordered(self) -> None:
        before = self.client.get("/global-state").json()["model_presets"]
        ids = [item["id"] for item in before]
        reversed_ids = list(reversed(ids))

        response = self.client.put(
            "/global-state/model-presets/order", json={"ids": reversed_ids}
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [item["id"] for item in response.json()["model_presets"]],
            reversed_ids,
        )
        persisted = load_global_config(self.root)
        self.assertEqual(
            [item.id for item in persisted.model_presets], reversed_ids
        )
        listed = self.client.get("/model-presets").json()
        self.assertEqual([item["id"] for item in listed], reversed_ids)

    def test_reorder_rejects_non_permutation(self) -> None:
        ids = [
            item["id"]
            for item in self.client.get("/global-state").json()["model_presets"]
        ]
        response = self.client.put(
            "/global-state/model-presets/order", json={"ids": ids[:-1]}
        )
        self.assertEqual(response.status_code, 400)

        duplicate = self.client.put(
            "/global-state/model-presets/order",
            json={"ids": [ids[0], *ids[:-1]]},
        )
        self.assertEqual(duplicate.status_code, 400)

    def test_duplicate_preset_inserts_unique_copy_after_source(self) -> None:
        created = self.client.post(
            "/global-state/model-presets/opus-4-8/duplicate"
        )
        self.assertEqual(created.status_code, 201)
        body = created.json()
        new_preset = body["preset"]
        self.assertEqual(new_preset["id"], "opus-4-8-copy")
        self.assertEqual(new_preset["label"], "Claude Opus 4.8 (1M) (copy)")
        self.assertEqual(new_preset["provider"], "claude")
        self.assertEqual(new_preset["model"], "claude-opus-4-8[1m]")
        self.assertEqual(new_preset["reasoning_effort"], "xhigh")
        self.assertFalse(new_preset["is_default"])
        ids = [item["id"] for item in body["state"]["model_presets"]]
        self.assertEqual(ids.index("opus-4-8-copy"), ids.index("opus-4-8") + 1)

        again = self.client.post(
            "/global-state/model-presets/opus-4-8/duplicate"
        ).json()
        self.assertEqual(again["preset"]["id"], "opus-4-8-copy-2")
        self.assertEqual(
            again["preset"]["label"], "Claude Opus 4.8 (1M) (copy) 2"
        )
        self.assertEqual(
            self.client.post(
                "/global-state/model-presets/missing/duplicate"
            ).status_code,
            404,
        )

    def test_batch_delete_skips_protected_presets(self) -> None:
        response = self.client.post(
            "/global-state/model-presets/batch",
            json={
                "action": "delete",
                "ids": ["gpt-5.6", "opus-4-8", "missing"],
            },
        )
        self.assertEqual(response.status_code, 404)

        response = self.client.post(
            "/global-state/model-presets/batch",
            json={
                "action": "delete",
                "ids": ["gpt-5.6", "opus-4-8"],
            },
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["deleted"], ["opus-4-8"])
        self.assertEqual(
            body["skipped"],
            [{"id": "gpt-5.6", "reason": "cannot delete the default model preset"}],
        )
        remaining = {
            item["id"] for item in body["state"]["model_presets"]
        }
        self.assertNotIn("opus-4-8", remaining)
        self.assertIn("gpt-5.6", remaining)

    def test_batch_set_status_updates_and_skips_defaults(self) -> None:
        response = self.client.post(
            "/global-state/model-presets/batch",
            json={
                "action": "set_status",
                "ids": ["gpt-5.6", "opus-4-8"],
                "status": "compatibility",
            },
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["updated"], ["opus-4-8"])
        self.assertEqual(
            body["skipped"],
            [
                {
                    "id": "gpt-5.6",
                    "reason": "cannot deactivate the default model preset",
                }
            ],
        )
        statuses = {
            item["id"]: item["status"]
            for item in body["state"]["model_presets"]
        }
        self.assertEqual(statuses["opus-4-8"], "compatibility")
        self.assertEqual(statuses["gpt-5.6"], "active")

        restored = self.client.post(
            "/global-state/model-presets/batch",
            json={
                "action": "set_status",
                "ids": ["opus-4-8"],
                "status": "active",
            },
        ).json()
        self.assertEqual(restored["updated"], ["opus-4-8"])
        self.assertEqual(restored["skipped"], [])

        missing_status = self.client.post(
            "/global-state/model-presets/batch",
            json={"action": "set_status", "ids": ["opus-4-8"]},
        )
        self.assertEqual(missing_status.status_code, 400)

    def test_batch_duplicate_creates_copy_after_each_source(self) -> None:
        response = self.client.post(
            "/global-state/model-presets/batch",
            json={"action": "duplicate", "ids": ["opus-4-8", "gpt-5.6"]},
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(
            body["created"],
            [
                {"source_id": "opus-4-8", "id": "opus-4-8-copy"},
                {"source_id": "gpt-5.6", "id": "gpt-5.6-copy"},
            ],
        )
        ids = [item["id"] for item in body["state"]["model_presets"]]
        self.assertEqual(ids.index("opus-4-8-copy"), ids.index("opus-4-8") + 1)
        self.assertEqual(ids.index("gpt-5.6-copy"), ids.index("gpt-5.6") + 1)


if __name__ == "__main__":
    unittest.main()
