from __future__ import annotations

import json

from miniclaw2.global_config import load_global_config
from miniclaw2.migrations.catalog import marker
from miniclaw2.migrations.coordinator import open_storage
from miniclaw2.migrations.sdk import MigrationContext
from miniclaw2.migrations.steps.v0025_agy_provider import AGY_PRESETS, MIGRATION
from miniclaw2.migrations.transaction import atomic_json
from miniclaw2.store import Store


def test_upgrade_adds_only_agy_presets_and_preserves_user_defaults(tmp_path) -> None:
    config = load_global_config(tmp_path).model_dump()
    config["model_presets"] = [
        preset for preset in config["model_presets"] if preset["provider"] != "agy"
    ]
    config["defaults"]["preferred_language"] = "zh-CN"
    context = MigrationContext(tmp_path, "shared", "host-a")
    context.replace("config.json", config)

    MIGRATION.upgrade(context)
    MIGRATION.verify(context)
    upgraded = context.read("config.json")
    assert upgraded == {**config, "model_presets": [*config["model_presets"], *AGY_PRESETS]}
    before = (tmp_path / "config.json").read_bytes()
    MIGRATION.upgrade(MigrationContext(tmp_path, "shared", "host-b"))
    assert (tmp_path / "config.json").read_bytes() == before


def test_upgrade_preserves_an_existing_same_id_preset(tmp_path) -> None:
    config = load_global_config(tmp_path).model_dump()
    preset = next(item for item in config["model_presets"] if item["id"] == "agy-gemini-4-neon-high")
    preset.update(model="custom-model", label="我的模型")
    config["model_presets"] = [
        item for item in config["model_presets"] if item["id"] != "agy-gemini-4-neon-xhigh"
    ]
    context = MigrationContext(tmp_path, "shared", "host-a")
    context.replace("config.json", config)
    MIGRATION.upgrade(context)
    MIGRATION.verify(context)
    presets = {item["id"]: item for item in context.read("config.json")["model_presets"]}
    assert presets["agy-gemini-4-neon-high"]["model"] == "custom-model"
    assert presets["agy-gemini-4-neon-xhigh"] == AGY_PRESETS[1]


def test_missing_config_uses_starter_catalog_without_migration_writes(tmp_path) -> None:
    context = MigrationContext(tmp_path, "shared", "host-a")
    MIGRATION.upgrade(context)
    MIGRATION.verify(context)
    assert not (tmp_path / "config.json").exists()
    presets = {item.id: item for item in load_global_config(tmp_path).model_presets}
    for expected in AGY_PRESETS:
        assert presets[expected["id"]].model_dump() == expected


def test_v24_store_upgrade_publishes_preset_and_schema_together(tmp_path) -> None:
    store = Store(tmp_path)
    config = load_global_config(tmp_path).model_dump()
    config["model_presets"] = [
        preset for preset in config["model_presets"] if preset["provider"] != "agy"
    ]
    atomic_json(tmp_path / "config.json", config)
    atomic_json(tmp_path / "schema.json", marker(24))
    receipt_path = tmp_path / ".migration-local/state.json"
    receipt = json.loads(receipt_path.read_text())
    receipt.update(marker(24))
    atomic_json(receipt_path, receipt)
    store.coordinator.ready = False

    assert open_storage(tmp_path).ready
    assert json.loads((tmp_path / "schema.json").read_text()) == marker()
    upgraded = load_global_config(tmp_path)
    assert upgraded.defaults.model_dump() == config["defaults"]
    assert {item.id for item in upgraded.model_presets if item.provider == "agy"} == {
        preset["id"] for preset in AGY_PRESETS
    }
