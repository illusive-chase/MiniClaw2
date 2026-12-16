from __future__ import annotations

import pytest

from miniclaw2.migrations.sdk import MigrationContext
from miniclaw2.migrations.steps.v0026_timeline_schedule import MIGRATION
from miniclaw2.migrations.transaction import atomic_json


def test_upgrade_writes_nothing(tmp_path) -> None:
    context = MigrationContext(tmp_path, "shared", "host-a")
    MIGRATION.upgrade(context)
    MIGRATION.verify(context)
    assert not (tmp_path / "timeline.json").exists()
    assert not (tmp_path / "schedule").exists()


def test_verify_checks_records(tmp_path) -> None:
    atomic_json(tmp_path / "timeline.json", {"version": 1, "projects": ["a"], "auto_ordered": True})
    atomic_json(tmp_path / "schedule/s_000001.json", {
        "id": "s_000001", "type": "note", "title": "x", "date": "2026-12-01",
        "created_at": 1.0, "updated_at": 1.0,
    })
    MIGRATION.verify(MigrationContext(tmp_path, "shared", "host-a"))
    atomic_json(tmp_path / "schedule/s_000002.json", {"id": "s_000003", "type": "note", "title": "x",
                                                     "date": "2026-12-01", "created_at": 1.0, "updated_at": 1.0})
    with pytest.raises(ValueError):
        MIGRATION.verify(MigrationContext(tmp_path, "shared", "host-a"))
