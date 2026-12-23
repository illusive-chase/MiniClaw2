from __future__ import annotations

import pytest

from miniclaw2.migrations.sdk import MigrationContext
from miniclaw2.migrations.steps.v0028_timeline_plans import MIGRATION
from miniclaw2.migrations.transaction import atomic_json


def test_upgrade_writes_nothing_and_keeps_legacy_schedule(tmp_path) -> None:
    # A legacy schedule entry stays valid (still parsed by the old validator)
    # and the migration leaves it where it is.
    atomic_json(tmp_path / "schedule/s_000001.json", {
        "id": "s_000001", "type": "note", "title": "旧条目", "date": "2026-12-01",
        "created_at": 1.0, "updated_at": 1.0,
    })
    context = MigrationContext(tmp_path, "shared", "host-a")
    MIGRATION.upgrade(context)
    MIGRATION.verify(context)
    assert not (tmp_path / "timeline/plans").exists()
    assert not (tmp_path / "timeline/meta").exists()
    assert (tmp_path / "schedule/s_000001.json").exists()


def test_verify_checks_plans_and_meta(tmp_path) -> None:
    atomic_json(tmp_path / "timeline/plans/p_000001.json", {
        "id": "p_000001", "project_id": "proj", "title": "计划",
        "date_start": "2026-12-01", "date_end": "2026-12-03",
        "created_at": 1.0, "updated_at": 1.0,
    })
    atomic_json(tmp_path / "timeline/meta/proj.json", {
        "version": 1, "user_previews": {}, "node_order": {}, "plan_order": {"ids": [], "updated_at": 0.0},
    })
    MIGRATION.verify(MigrationContext(tmp_path, "shared", "host-a"))

    atomic_json(tmp_path / "timeline/plans/p_000002.json", {
        "id": "p_000099", "project_id": "proj", "title": "id 不匹配",
        "date_start": "2026-12-01", "date_end": "2026-12-03",
        "created_at": 1.0, "updated_at": 1.0,
    })
    with pytest.raises(ValueError):
        MIGRATION.verify(MigrationContext(tmp_path, "shared", "host-a"))
