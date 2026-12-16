from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from miniclaw2.app import create_app
from miniclaw2.domain import Category, Node, NodeKind, NodeState, Project
from miniclaw2.migrations.inventory import scope_for
from miniclaw2.migrations.transaction import atomic_json
from miniclaw2.migrations.validation import read_object
from miniclaw2.registry import ProjectRegistry
from miniclaw2.store import Store
from miniclaw2.timeline import (
    SCHEDULE_DIRNAME,
    TIMELINE_FILENAME,
    ScheduleEntry,
    TimelineWatch,
    dispatch_state,
    local_day,
    merge_schedule,
    merge_timeline,
    reconcile_timeline,
)


def _entry(entry_id: str = "s_000001", **overrides) -> ScheduleEntry:
    payload = {
        "id": entry_id, "type": "todo", "title": "消融实验", "todo_state": "open",
        "project_id": "p", "date": "2026-12-18", "created_at": 1.0, "updated_at": 1.0,
    }
    payload.update(overrides)
    return ScheduleEntry.model_validate(payload)


# ---- models ----

@pytest.mark.parametrize("overrides", [
    {"type": "summary", "todo_state": None, "date_end": None},
    {"type": "summary", "todo_state": None, "date": "2026-12-10", "date_end": "2026-12-01"},
    {"type": "note", "todo_state": None, "date": None},
    {"type": "note"},
    {"todo_state": None},
    {"date": "2026-13-01"},
    {"title": "   "},
    {"date_end": "2026-12-19"},
    {"project_id": None, "planspace_id": "planspaces.x.y"},
    {"type": "note", "todo_state": None, "dispatched_node_ids": ["n"]},
    {"id": "nope"},
])
def test_entry_shape_rules(overrides) -> None:
    with pytest.raises(ValueError):
        _entry(**overrides)


def test_entry_accepts_undated_todo_and_global_milestone() -> None:
    assert _entry(date=None).date is None
    milestone = _entry(type="milestone", todo_state=None, project_id=None)
    assert milestone.project_id is None


def test_reconcile_seeds_once_then_only_prunes() -> None:
    seeded, changed = reconcile_timeline(None, ["a", "b", "c"], seed=["c", "zz", "a"])
    assert changed and seeded.projects == ["c", "a"]
    kept, changed = reconcile_timeline(seeded, ["a", "b", "c", "d"], seed=["d"])
    assert not changed and kept.projects == ["c", "a"]
    pruned, changed = reconcile_timeline(kept, ["a"], seed=[])
    assert changed and pruned.projects == ["a"]


def test_dispatch_state_reports_the_worst_step() -> None:
    assert dispatch_state([]) is None
    assert dispatch_state(["done", "done"]) == "done"
    assert dispatch_state(["done", "running"]) == "running"
    assert dispatch_state(["virtual"]) == "pending"
    assert dispatch_state(["awaiting_human_input", "error"]) == "error"
    assert dispatch_state(["done", "missing"]) == "missing"


def test_local_day_uses_viewer_offset() -> None:
    # 2026-12-15T17:30:00Z is 01:30 on the 16th in UTC+8 (offset -480).
    stamp = 1797355800.0
    assert local_day(stamp, 0) == "2026-12-15"
    assert local_day(stamp, -480) == "2026-12-16"


def test_new_paths_are_shared_sync_scope() -> None:
    assert scope_for(Path(TIMELINE_FILENAME)) == "shared"
    assert scope_for(Path(SCHEDULE_DIRNAME) / "s_000001.json") == "shared"
    assert scope_for(Path(SCHEDULE_DIRNAME) / "nested" / "s_000001.json") is None


# ---- merges ----

def _roots(tmp_path: Path) -> list[Path]:
    roots = [tmp_path / name for name in ("base", "local", "remote")]
    for root in roots:
        root.mkdir(exist_ok=True)
    return roots


def test_timeline_merge_keeps_local_order_and_both_sides_changes(tmp_path: Path) -> None:
    base, local, remote = _roots(tmp_path)
    atomic_json(base / TIMELINE_FILENAME, TimelineWatch(projects=["a", "b", "c"]).model_dump())
    atomic_json(local / TIMELINE_FILENAME, TimelineWatch(projects=["c", "a", "b", "l"], auto_ordered=False).model_dump())
    atomic_json(remote / TIMELINE_FILENAME, TimelineWatch(projects=["a", "c", "r"]).model_dump())
    merge_timeline(base, local, remote)
    merged = read_object(local / TIMELINE_FILENAME)
    assert merged == read_object(remote / TIMELINE_FILENAME)
    assert merged["projects"] == ["c", "a", "l", "r"]
    assert merged["auto_ordered"] is False


def test_timeline_merge_without_files_writes_nothing(tmp_path: Path) -> None:
    roots = _roots(tmp_path)
    merge_timeline(*roots)
    assert not any((root / TIMELINE_FILENAME).exists() for root in roots)


def _write_entry(root: Path, entry: ScheduleEntry) -> None:
    atomic_json(root / SCHEDULE_DIRNAME / f"{entry.id}.json", entry.model_dump())


def test_schedule_merge_newer_edit_wins_and_edit_beats_delete(tmp_path: Path) -> None:
    base, local, remote = _roots(tmp_path)
    original = _entry("s_000001")
    _write_entry(base, original)
    _write_entry(local, original.model_copy(update={"title": "本地", "updated_at": 5.0}))
    _write_entry(remote, original.model_copy(update={"title": "远端", "updated_at": 9.0}))
    gone = _entry("s_000002")
    _write_entry(base, gone)
    _write_entry(remote, gone.model_copy(update={"title": "远端改过", "updated_at": 3.0}))
    untouched_delete = _entry("s_000003")
    _write_entry(base, untouched_delete)
    _write_entry(local, untouched_delete)
    merge_schedule(base, local, remote)
    for root in (local, remote):
        assert read_object(root / SCHEDULE_DIRNAME / "s_000001.json")["title"] == "远端"
        assert read_object(root / SCHEDULE_DIRNAME / "s_000002.json")["title"] == "远端改过"
    # Deleted remotely, untouched locally: left for Git to delete.
    assert (local / SCHEDULE_DIRNAME / "s_000003.json").exists()
    assert not (remote / SCHEDULE_DIRNAME / "s_000003.json").exists()


# ---- registry ----

@pytest.fixture
def registry(tmp_path: Path) -> ProjectRegistry:
    os.environ["MINICLAW_CONTEXT_HOME"] = str(tmp_path / "context")
    store = Store(tmp_path / "store")
    registry = ProjectRegistry(store)
    registry.initialize()
    return registry


def _project(registry: ProjectRegistry, tmp_path: Path, name: str) -> Project:
    root = tmp_path / name
    root.mkdir()
    return registry.create_project(str(root), name=name)


def _finished(registry: ProjectRegistry, project: Project, lane: str | None, state: NodeState, when: float) -> Node:
    return registry.store.create_node(Node(
        project_id=project.id,
        category=Category.REGULAR,
        model_preset_id=project.model_preset_id,
        state=state,
        prompt="do it",
        summary="did it",
        planspace_id=lane,
        started_at=when - 10,
        finished_at=when,
    ))


def test_snapshot_derives_days_lanes_and_waiting(registry: ProjectRegistry, tmp_path: Path) -> None:
    project = _project(registry, tmp_path, "alpha")
    lane = registry.create_blank_planspace(project.id, title="存储", seed="seed", mode="manual").node.planspace_id
    stamp = time.mktime(time.strptime("2026-12-10 12:00", "%Y-%m-%d %H:%M"))
    done = _finished(registry, project, lane, NodeState.DONE, stamp)
    # A failed step is not drawn: the timeline reports what got done, not
    # every stumble along the way.
    _finished(registry, project, lane, NodeState.ERROR, stamp + 60)
    _finished(registry, project, None, NodeState.DONE, stamp - 86400 * 40)
    registry.store.create_node(Node(
        project_id=project.id, category=Category.REGULAR, model_preset_id=project.model_preset_id,
        state=NodeState.AWAITING_HUMAN_INPUT, prompt="approve", planspace_id=lane,
    ))
    offset = time.localtime(stamp).tm_gmtoff // -60
    snapshot = registry.timeline_snapshot(start="2026-12-01", end="2026-12-16", tz_offset_minutes=offset)
    assert snapshot["watch"]["projects"] == [project.id]
    row = snapshot["rows"][0]
    assert row["days"]["2026-12-10"]["done"] == 1
    assert [sample["node_id"] for sample in row["days"]["2026-12-10"]["samples"]] == [done.id]
    assert "errors" not in row["days"]["2026-12-10"]
    assert "artifacts" not in row["days"]["2026-12-10"]
    assert len(row["days"]) == 1
    assert row["waiting"][0]["label"] == "approve"
    lane_row = next(item for item in row["lanes"] if item["planspace_id"] == lane)
    assert lane_row["title"] == "存储"
    assert lane_row["days"]["2026-12-10"]["done"] == 1


def test_snapshot_ignores_git_ops(registry: ProjectRegistry, tmp_path: Path) -> None:
    """`kind="op"` records are Git bookkeeping, not work on the timeline."""
    project = _project(registry, tmp_path, "ops")
    stamp = time.mktime(time.strptime("2026-12-10 12:00", "%Y-%m-%d %H:%M"))
    registry.store.create_node(Node(
        project_id=project.id, kind=NodeKind.OP, op_kind="pull", state=NodeState.DONE,
        prompt="", summary="rebased to deadbeef", finished_at=stamp, started_at=stamp - 5,
    ))
    offset = time.localtime(stamp).tm_gmtoff // -60
    snapshot = registry.timeline_snapshot(start="2026-12-01", end="2026-12-16", tz_offset_minutes=offset)
    row = snapshot["rows"][0]
    assert row["days"] == {}
    assert row["last_activity_at"] is None


def test_hidden_lanes_leave_the_rows_but_stay_restorable(registry: ProjectRegistry, tmp_path: Path) -> None:
    project = _project(registry, tmp_path, "lanes")
    kept = registry.create_blank_planspace(project.id, title="保留", seed="s1", mode="manual").node.planspace_id
    hidden = registry.create_blank_planspace(project.id, title="隐藏", seed="s2", mode="manual").node.planspace_id
    watch = registry.timeline_watch()
    registry.replace_timeline_watch(
        TimelineWatch(projects=watch.projects, auto_ordered=False, hidden_lanes=[hidden]),
        base_revision=watch.revision(),
    )
    snapshot = registry.timeline_snapshot(start="2026-12-01", end="2026-12-16", tz_offset_minutes=0)
    row = snapshot["rows"][0]
    assert [lane["planspace_id"] for lane in row["lanes"]] == [kept]
    assert [lane["planspace_id"] for lane in row["hidden_lanes"]] == [hidden]
    assert row["hidden_lanes"][0]["title"] == "隐藏"
    assert snapshot["watch"]["hidden_lanes"] == [hidden]

    # Restoring it puts the lane back.
    fresh = registry.timeline_watch()
    registry.replace_timeline_watch(
        TimelineWatch(projects=fresh.projects, auto_ordered=False, hidden_lanes=[]),
        base_revision=fresh.revision(),
    )
    restored = registry.timeline_snapshot(start="2026-12-01", end="2026-12-16", tz_offset_minutes=0)
    assert {lane["planspace_id"] for lane in restored["rows"][0]["lanes"]} == {kept, hidden}
    assert restored["rows"][0]["hidden_lanes"] == []


def test_schedule_crud_dispatch_and_derived_state(registry: ProjectRegistry, tmp_path: Path) -> None:
    project = _project(registry, tmp_path, "beta")
    lane = registry.create_blank_planspace(project.id, title="实验", seed="seed", mode="manual").node.planspace_id
    todo = registry.create_schedule_entry({
        "type": "todo", "title": "消融实验", "body": "跑三组", "project_id": project.id,
        "date": "2026-12-18", "todo_state": "open",
    })
    with pytest.raises(Exception):
        registry.update_schedule_entry(todo.id, {"title": "x"}, base_updated_at=0.0)
    renamed = registry.update_schedule_entry(todo.id, {"title": "消融实验 v2"}, base_updated_at=todo.updated_at)
    assert renamed is not None and renamed.title == "消融实验 v2"

    entry, node = registry.dispatch_schedule_entry(
        todo.id, planspace_id=lane, base_updated_at=renamed.updated_at
    )
    assert node.state is NodeState.VIRTUAL
    assert node.proposed_by == f"schedule:{todo.id}"
    assert node.planspace_id == lane
    assert node.prompt_draft.startswith("消融实验 v2")
    assert entry.dispatched_node_ids == [node.id]

    snapshot = registry.timeline_snapshot(start="2026-12-01", end="2026-12-31", tz_offset_minutes=0)
    payload = next(item for item in snapshot["entries"] if item["id"] == todo.id)
    assert payload["dispatch_state"] == "pending"

    with pytest.raises(ValueError):
        registry.update_schedule_entry(todo.id, {"type": "note", "todo_state": None}, base_updated_at=entry.updated_at)

    # Dispatching into a brand-new direction creates it.
    second, new_node = registry.dispatch_schedule_entry(
        todo.id, planspace_id=None, new_direction_title="新方向", base_updated_at=entry.updated_at
    )
    assert new_node.planspace_id != lane and len(second.dispatched_node_ids) == 2

    assert registry.delete_schedule_entry(todo.id)
    assert registry.store.load_schedule_entry(todo.id) is None


def test_entry_scope_rejects_foreign_direction(registry: ProjectRegistry, tmp_path: Path) -> None:
    one, two = _project(registry, tmp_path, "one"), _project(registry, tmp_path, "two")
    lane = registry.create_blank_planspace(two.id, title="L", seed="s", mode="manual").node.planspace_id
    with pytest.raises(ValueError):
        registry.create_schedule_entry({
            "type": "note", "title": "x", "project_id": one.id, "planspace_id": lane, "date": "2026-12-01",
        })


def test_deleting_a_project_deletes_its_entries(registry: ProjectRegistry, tmp_path: Path) -> None:
    project = _project(registry, tmp_path, "gamma")
    entry = registry.create_schedule_entry({"type": "note", "title": "x", "project_id": project.id, "date": "2026-12-01"})
    global_entry = registry.create_schedule_entry({"type": "milestone", "title": "放假", "date": "2026-12-24"})
    registry.delete_project(project.id)
    assert registry.store.load_schedule_entry(entry.id) is None
    assert registry.store.load_schedule_entry(global_entry.id) is not None


def test_watch_list_api_round_trip(registry: ProjectRegistry, tmp_path: Path) -> None:
    a, b = _project(registry, tmp_path, "a"), _project(registry, tmp_path, "b")
    with TestClient(create_app(registry=registry)) as client:
        first = client.get("/timeline", params={"start": "2026-12-01", "end": "2026-12-14"}).json()
        assert set(first["watch"]["projects"]) == {a.id, b.id}
        stale = client.put("/timeline/watch", json={"projects": [b.id], "auto_ordered": False, "base_revision": "x"})
        assert stale.status_code == 409
        saved = client.put("/timeline/watch", json={
            "projects": [b.id], "auto_ordered": False, "base_revision": first["watch"]["revision"],
        })
        assert saved.status_code == 200 and saved.json()["projects"] == [b.id]
        assert client.get("/timeline", params={"start": "2026-12-01", "end": "2026-12-14"}).json()["watch"]["projects"] == [b.id]
        assert client.get("/timeline", params={"start": "2026-12-14", "end": "2026-12-01"}).status_code == 400

        created = client.post("/schedule", json={"type": "note", "title": "改用 JWT", "project_id": a.id, "date": "2026-12-03"})
        assert created.status_code == 200
        entry = created.json()
        bad = client.post("/schedule", json={"type": "note", "title": "x"})
        assert bad.status_code == 400
        patched = client.patch(f"/schedule/{entry['id']}", json={"base_updated_at": entry["updated_at"], "body": "因为…"})
        assert patched.status_code == 200 and patched.json()["body"] == "因为…"
        conflict = client.patch(f"/schedule/{entry['id']}", json={"base_updated_at": entry["updated_at"], "body": "y"})
        assert conflict.status_code == 409
        assert client.delete(f"/schedule/{entry['id']}").status_code == 204
        assert client.delete(f"/schedule/{entry['id']}").status_code == 404
    assert json.loads((registry.store.root / TIMELINE_FILENAME).read_text())["projects"] == [b.id]
