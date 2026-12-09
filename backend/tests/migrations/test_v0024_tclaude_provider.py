from __future__ import annotations

import json

from miniclaw2.global_config import load_global_config
from miniclaw2.migrations.catalog import marker
from miniclaw2.migrations.coordinator import open_storage
from miniclaw2.migrations.sdk import MigrationContext
from miniclaw2.migrations.steps.v0024_tclaude_provider import MIGRATION, TCLAUDE_PRESET
from miniclaw2.migrations.transaction import atomic_json
from miniclaw2.store import Store


def test_upgrade_adds_only_opus_and_preserves_user_defaults(tmp_path) -> None:
    config = load_global_config(tmp_path).model_dump()
    config["model_presets"] = [
        preset for preset in config["model_presets"] if preset["provider"] != "tclaude"
    ]
    config["defaults"]["preferred_language"] = "zh-CN"
    context = MigrationContext(tmp_path, "shared", "host-a")
    context.replace("config.json", config)

    MIGRATION.upgrade(context)
    MIGRATION.verify(context)
    upgraded = context.read("config.json")
    assert upgraded == {**config, "model_presets": [*config["model_presets"], TCLAUDE_PRESET]}
    before = (tmp_path / "config.json").read_bytes()
    MIGRATION.upgrade(MigrationContext(tmp_path, "shared", "host-b"))
    assert (tmp_path / "config.json").read_bytes() == before


def test_upgrade_preserves_an_existing_same_id_preset(tmp_path) -> None:
    config = load_global_config(tmp_path).model_dump()
    preset = next(item for item in config["model_presets"] if item["id"] == "tclaude-opus")
    preset.update(model="custom-model", reasoning_effort="max", label="我的模型")
    context = MigrationContext(tmp_path, "shared", "host-a")
    context.replace("config.json", config)
    before = (tmp_path / "config.json").read_bytes()
    MIGRATION.upgrade(context)
    MIGRATION.verify(context)
    assert (tmp_path / "config.json").read_bytes() == before


def test_missing_config_uses_starter_catalog_without_migration_writes(tmp_path) -> None:
    context = MigrationContext(tmp_path, "shared", "host-a")
    MIGRATION.upgrade(context)
    MIGRATION.verify(context)
    assert not (tmp_path / "config.json").exists()
    preset = next(item for item in load_global_config(tmp_path).model_presets if item.id == "tclaude-opus")
    assert preset.model_dump() == TCLAUDE_PRESET


def test_v23_store_upgrade_publishes_preset_and_schema_together(tmp_path) -> None:
    store = Store(tmp_path)
    config = load_global_config(tmp_path).model_dump()
    config["model_presets"] = [
        preset for preset in config["model_presets"] if preset["provider"] != "tclaude"
    ]
    atomic_json(tmp_path / "config.json", config)
    atomic_json(tmp_path / "schema.json", marker(23))
    receipt_path = tmp_path / ".migration-local/state.json"
    receipt = json.loads(receipt_path.read_text())
    receipt.update(marker(23))
    atomic_json(receipt_path, receipt)
    store.coordinator.ready = False

    assert open_storage(tmp_path).ready
    assert json.loads((tmp_path / "schema.json").read_text()) == marker()
    upgraded = load_global_config(tmp_path)
    assert upgraded.defaults.model_dump() == config["defaults"]
    assert next(item for item in upgraded.model_presets if item.id == "tclaude-opus").provider == "tclaude"
