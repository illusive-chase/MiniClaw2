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
    META_DIRNAME,
    PLANS_DIRNAME,
    TIMELINE_FILENAME,
    OrderEntry,
    Plan,
    TimelineConflictError,
    TimelineMeta,
    TimelineWatch,
    UserPreview,
    default_preview,
    local_day,
    merge_plans,
    merge_timeline,
    merge_timeline_meta,
    node_day,
    plan_has_cycle,
    reconcile_timeline,
    visible_upstream,
)


def _plan(plan_id: str = "p_000001", **overrides) -> Plan:
    payload = {
        "id": plan_id, "title": "消融实验", "project_id": "p",
        "date_start": "2026-12-18", "date_end": "2026-12-18",
        "created_at": 1.0, "updated_at": 1.0,
    }
    payload.update(overrides)
    return Plan.model_validate(payload)


# ---- models ----

@pytest.mark.parametrize("overrides", [
    {"title": "   "},
    {"date_start": "2026-12-19", "date_end": "2026-12-18"},
    {"date_start": "2026-13-01"},
    {"date_end": "bad"},
    {"depends_on": ["p_000002", "p_000002"]},
    {"depends_on": ["p_000001"]},
    {"node_ids": ["n1", "n1"]},
    {"project_id": None, "node_ids": ["n1"]},
    {"id": "nope"},
])
def test_plan_shape_rules(overrides) -> None:
    with pytest.raises(ValueError):
        _plan(**overrides)


def test_plan_accepts_virtual_plan_and_self_span() -> None:
    plan = _plan(project_id=None)
    assert plan.project_id is None and plan.node_ids == []
    assert _plan(date_end="2026-12-20").date_end == "2026-12-20"


def test_plan_cycle_detection() -> None:
    assert not plan_has_cycle({"a": set(), "b": {"a"}})
    assert plan_has_cycle({"a": {"b"}, "b": {"a"}})
    assert plan_has_cycle({"a": {"a"}})
    assert not plan_has_cycle({})


def test_reconcile_seeds_once_then_only_prunes() -> None:
    seeded, changed = reconcile_timeline(None, ["a", "b", "c"], seed=["c", "zz", "a"])
    assert changed and seeded.projects == ["c", "a"]
    kept, changed = reconcile_timeline(seeded, ["a", "b", "c", "d"], seed=["d"])
    assert not changed and kept.projects == ["c", "a"]
    pruned, changed = reconcile_timeline(kept, ["a"], seed=[])
    assert changed and pruned.projects == ["a"]


def test_local_day_uses_viewer_offset() -> None:
    # 2026-12-15T17:30:00Z is 01:30 on the 16th in UTC+8 (offset -480).
    stamp = 1797355800.0
    assert local_day(stamp, 0) == "2026-12-15"
    assert local_day(stamp, -480) == "2026-12-16"


def test_new_paths_are_shared_sync_scope() -> None:
    assert scope_for(Path(TIMELINE_FILENAME)) == "shared"
    assert scope_for(Path(PLANS_DIRNAME) / "p_000001.json") == "shared"
    assert scope_for(Path(META_DIRNAME) / "abc.json") == "shared"
    assert scope_for(Path(PLANS_DIRNAME) / "nested" / "p_000001.json") is None
    assert scope_for(Path(META_DIRNAME) / "nested" / "abc.json") is None


# ---- node graph derivation ----

def _payload(node_id: str, **overrides) -> dict:
    base = {
        "id": node_id, "kind": "agent", "state": "done", "category": "regular",
        "created_at": 100.0, "started_at": 100.0, "finished_at": 200.0,
    }
    base.update(overrides)
    return base


def test_node_day_done_uses_finish_and_active_uses_today() -> None:
    stamp = 1797355800.0
    assert node_day(_payload("a", finished_at=stamp), tz_offset_minutes=0, today="2026-12-23") == "2026-12-15"
    assert node_day(_payload("a", finished_at=stamp), tz_offset_minutes=-480, today="2026-12-23") == "2026-12-16"
    # A done node without a finish falls back to its start.
    assert node_day(_payload("a", finished_at=None, started_at=stamp), tz_offset_minutes=0, today="2026-12-23") == "2026-12-15"
    for state in ("running", "queued", "waiting", "awaiting_human_input"):
        assert node_day(_payload("a", state=state, finished_at=None), tz_offset_minutes=0, today="2026-12-23") == "2026-12-23"


def test_default_preview_priority() -> None:
    payload = _payload("a", summary="node summary", prompt="first line\nsecond")
    assert default_preview(payload, {"summary": "preview summary", "motivation": "why"}) == "preview summary"
    assert default_preview(payload, {"summary": "", "motivation": "why"}) == "why"
    assert default_preview(payload, None) == "node summary"
    assert default_preview(_payload("a", summary=None, prompt="first line\nsecond"), {}) == "first line"


def test_visible_upstream_contracts_hidden_nodes() -> None:
    by_id = {
        "root": _payload("root"),
        "failed": _payload("failed", state="error", scheduled_deps=["root"]),
        "leaf": _payload("leaf", scheduled_deps=["failed"]),
        "op": _payload("op", kind="op", scheduled_deps=["root"]),
        "after_op": _payload("after_op", scheduled_deps=["op"]),
        "missing_dep": _payload("missing_dep", scheduled_deps=["gone"]),
    }
    visible = {"root", "leaf", "after_op", "missing_dep"}
    deps, resumes = visible_upstream(by_id["leaf"], by_id, visible)
    assert deps == ["root"] and resumes == []
    deps, _ = visible_upstream(by_id["after_op"], by_id, visible)
    assert deps == ["root"]
    deps, _ = visible_upstream(by_id["missing_dep"], by_id, visible)
    assert deps == []


def test_visible_upstream_resume_and_parent_rules() -> None:
    by_id = {
        "a": _payload("a"),
        "b": _payload("b"),
        "failed": _payload("failed", state="error", resume_from_node_id="a"),
        "resume": _payload("resume", resume_from_node_id="failed"),
        "parent": _payload("parent", parent_node_id="failed"),
        "proposed": _payload("proposed", parent_node_id="a", proposed_by="rerun:x"),
        "with_deps": _payload("with_deps", parent_node_id="a", scheduled_deps=["b"]),
        "review": _payload("review", parent_node_id="a", category="review"),
        "op_parent": _payload("op_parent", parent_node_id="op"),
        "op": _payload("op", kind="op"),
    }
    visible = {"a", "b", "resume", "parent", "proposed", "with_deps", "review", "op_parent"}
    assert visible_upstream(by_id["resume"], by_id, visible) == ([], ["a"])
    assert visible_upstream(by_id["parent"], by_id, visible) == ([], ["a"])
    # A proposed node, one with scheduled_deps, a review, and an op parent
    # never fabricate a parent edge.
    for node_id in ("proposed", "review", "op_parent"):
        assert visible_upstream(by_id[node_id], by_id, visible) == ([], [])
    assert visible_upstream(by_id["with_deps"], by_id, visible) == (["b"], [])


def test_visible_upstream_cuts_cycles() -> None:
    by_id = {
        "a": _payload("a", state="error", scheduled_deps=["b"]),
        "b": _payload("b", state="error", scheduled_deps=["a"]),
        "c": _payload("c", scheduled_deps=["a"]),
    }
    assert visible_upstream(by_id["c"], by_id, {"c"}) == ([], [])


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


def _write_plan(root: Path, plan: Plan) -> None:
    atomic_json(root / PLANS_DIRNAME / f"{plan.id}.json", plan.model_dump())


def test_plan_merge_newer_edit_wins_and_edit_beats_delete(tmp_path: Path) -> None:
    base, local, remote = _roots(tmp_path)
    original = _plan("p_000001")
    _write_plan(base, original)
    _write_plan(local, original.model_copy(update={"title": "本地", "updated_at": 5.0}))
    _write_plan(remote, original.model_copy(update={"title": "远端", "updated_at": 9.0}))
    gone = _plan("p_000002")
    _write_plan(base, gone)
    _write_plan(remote, gone.model_copy(update={"title": "远端改过", "updated_at": 3.0}))
    untouched_delete = _plan("p_000003")
    _write_plan(base, untouched_delete)
    _write_plan(local, untouched_delete)
    merge_plans(base, local, remote)
    for root in (local, remote):
        assert read_object(root / PLANS_DIRNAME / "p_000001.json")["title"] == "远端"
        assert read_object(root / PLANS_DIRNAME / "p_000002.json")["title"] == "远端改过"
    # Deleted remotely, untouched locally: left for Git to delete.
    assert (local / PLANS_DIRNAME / "p_000003.json").exists()
    assert not (remote / PLANS_DIRNAME / "p_000003.json").exists()


def test_meta_merge_settles_each_entry_independently(tmp_path: Path) -> None:
    base, local, remote = _roots(tmp_path)

    def write(root: Path, meta: TimelineMeta) -> None:
        atomic_json(root / META_DIRNAME / "proj.json", meta.model_dump())

    write(base, TimelineMeta(
        user_previews={"n1": UserPreview(text="old", updated_at=1.0), "n2": UserPreview(text="keep", updated_at=1.0)},
        node_order={"2026-12-01": OrderEntry(ids=["a", "b"], updated_at=1.0)},
        plan_order=OrderEntry(ids=["p1"], updated_at=1.0),
    ))
    write(local, TimelineMeta(
        user_previews={"n1": UserPreview(text="local", updated_at=2.0), "n2": UserPreview(text="keep", updated_at=1.0)},
        node_order={"2026-12-01": OrderEntry(ids=["b", "a"], updated_at=5.0)},
        plan_order=OrderEntry(ids=["p1", "p2"], updated_at=3.0),
    ))
    write(remote, TimelineMeta(
        user_previews={"n1": UserPreview(text="remote", updated_at=4.0), "n2": UserPreview(text="keep", updated_at=1.0)},
        node_order={"2026-12-01": OrderEntry(ids=["a", "b"], updated_at=1.0)},
        plan_order=OrderEntry(ids=["p2", "p1"], updated_at=2.0),
    ))
    merge_timeline_meta(base, local, remote)
    merged = read_object(local / META_DIRNAME / "proj.json")
    assert merged == read_object(remote / META_DIRNAME / "proj.json")
    assert merged["user_previews"]["n1"]["text"] == "remote"
    assert merged["user_previews"]["n2"]["text"] == "keep"
    assert merged["node_order"]["2026-12-01"]["ids"] == ["b", "a"]
    assert merged["plan_order"]["ids"] == ["p1", "p2"]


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


def _node(registry: ProjectRegistry, project: Project, lane: str | None, state: NodeState, when: float | None = None) -> Node:
    return registry.store.create_node(Node(
        project_id=project.id,
        category=Category.REGULAR,
        model_preset_id=project.model_preset_id,
        state=state,
        prompt="do it",
        summary="did it",
        planspace_id=lane,
        created_at=when or 1.0,
        started_at=when,
        finished_at=when,
    ))


def test_snapshot_returns_visible_nodes_and_contracted_edges(registry: ProjectRegistry, tmp_path: Path) -> None:
    project = _project(registry, tmp_path, "alpha")
    lane = registry.create_blank_planspace(project.id, title="存储", seed="seed", mode="manual").node.planspace_id
    stamp = time.mktime(time.strptime("2026-12-10 12:00", "%Y-%m-%d %H:%M"))
    done = _node(registry, project, lane, NodeState.DONE, stamp)
    failed = registry.store.create_node(Node(
        project_id=project.id, category=Category.REGULAR, model_preset_id=project.model_preset_id,
        state=NodeState.ERROR, prompt="boom", planspace_id=lane, scheduled_deps=[done.id],
        created_at=stamp + 30, finished_at=stamp + 60,
    ))
    after = registry.store.create_node(Node(
        project_id=project.id, category=Category.REGULAR, model_preset_id=project.model_preset_id,
        state=NodeState.DONE, prompt="after", planspace_id=lane, scheduled_deps=[failed.id],
        created_at=stamp + 120, finished_at=stamp + 180,
    ))
    _node(registry, project, lane, NodeState.CANCELLED, stamp + 240)
    registry.store.create_node(Node(
        project_id=project.id, kind=NodeKind.OP, op_kind="pull", state=NodeState.DONE,
        prompt="", summary="rebased", created_at=stamp, finished_at=stamp,
    ))
    waiting = _node(registry, project, lane, NodeState.AWAITING_HUMAN_INPUT)
    offset = time.localtime(stamp).tm_gmtoff // -60
    snapshot = registry.timeline_snapshot(tz_offset_minutes=offset)
    assert snapshot["watch"]["projects"] == [project.id]
    row = snapshot["rows"][0]
    ids = {node["id"] for node in row["nodes"]}
    assert ids == {done.id, after.id, waiting.id}
    by_id = {node["id"]: node for node in row["nodes"]}
    assert by_id[done.id]["day"] == "2026-12-10"
    assert by_id[after.id]["deps"] == [done.id]
    assert by_id[waiting.id]["day"] == snapshot["today"]
    assert row["lanes"][0]["title"] == "存储"


def test_hidden_lanes_leave_the_rows_but_stay_restorable(registry: ProjectRegistry, tmp_path: Path) -> None:
    project = _project(registry, tmp_path, "lanes")
    kept = registry.create_blank_planspace(project.id, title="保留", seed="s1", mode="manual").node.planspace_id
    hidden = registry.create_blank_planspace(project.id, title="隐藏", seed="s2", mode="manual").node.planspace_id
    kept_node = _node(registry, project, kept, NodeState.DONE, 1000.0)
    hidden_node = _node(registry, project, hidden, NodeState.DONE, 1000.0)
    watch = registry.timeline_watch()
    registry.replace_timeline_watch(
        TimelineWatch(projects=watch.projects, auto_ordered=False, hidden_lanes=[hidden]),
        base_revision=watch.revision(),
    )
    snapshot = registry.timeline_snapshot(tz_offset_minutes=0)
    row = snapshot["rows"][0]
    assert [lane["planspace_id"] for lane in row["lanes"]] == [kept]
    assert [lane["planspace_id"] for lane in row["hidden_lanes"]] == [hidden]
    assert [node["id"] for node in row["nodes"]] == [kept_node.id]
    assert hidden_node.id not in {node["id"] for node in row["nodes"]}

    fresh = registry.timeline_watch()
    registry.replace_timeline_watch(
        TimelineWatch(projects=fresh.projects, auto_ordered=False, hidden_lanes=[]),
        base_revision=fresh.revision(),
    )
    restored = registry.timeline_snapshot(tz_offset_minutes=0)
    assert {lane["planspace_id"] for lane in restored["rows"][0]["lanes"]} == {kept, hidden}
    assert {node["id"] for node in restored["rows"][0]["nodes"]} == {kept_node.id, hidden_node.id}


def test_plan_crud_binding_and_dependencies(registry: ProjectRegistry, tmp_path: Path) -> None:
    project = _project(registry, tmp_path, "beta")
    other = _project(registry, tmp_path, "other")
    node = _node(registry, project, None, NodeState.DONE, 1000.0)
    second = _node(registry, project, None, NodeState.DONE, 1001.0)
    foreign = _node(registry, other, None, NodeState.DONE, 1002.0)

    first = registry.create_plan({
        "project_id": project.id, "title": "阶段一",
        "date_start": "2026-12-10", "date_end": "2026-12-12",
    })
    with pytest.raises(TimelineConflictError):
        registry.update_plan(first.id, {"title": "x"}, base_updated_at=0.0)
    renamed = registry.update_plan(first.id, {"title": "阶段一 v2"}, base_updated_at=first.updated_at)
    assert renamed is not None and renamed.title == "阶段一 v2"

    bound = registry.bind_plan_nodes(first.id, [node.id], base_updated_at=renamed.updated_at)
    assert bound is not None and bound.node_ids == [node.id]
    with pytest.raises(ValueError):
        registry.bind_plan_nodes(first.id, [foreign.id], base_updated_at=bound.updated_at)

    second_plan = registry.create_plan({
        "project_id": project.id, "title": "阶段二",
        "date_start": "2026-12-13", "date_end": "2026-12-14",
        "depends_on": [first.id],
    })
    # Binding a node to a second plan moves it off the first.
    rebound = registry.bind_plan_nodes(second_plan.id, [node.id], base_updated_at=second_plan.updated_at)
    assert rebound is not None and rebound.node_ids == [node.id]
    assert registry.store.load_plan(first.id).node_ids == []
    snapshot = registry.timeline_snapshot(tz_offset_minutes=0)
    by_id = {plan["id"]: plan for plan in snapshot["plans"]}
    assert by_id[first.id]["node_ids"] == []
    assert by_id[second_plan.id]["node_ids"] == [node.id]

    with pytest.raises(ValueError):
        registry.update_plan(first.id, {"depends_on": [second_plan.id]}, base_updated_at=registry.store.load_plan(first.id).updated_at)

    unbound = registry.unbind_plan_nodes(second_plan.id, [node.id], base_updated_at=rebound.updated_at)
    assert unbound is not None and unbound.node_ids == []
    registry.bind_plan_nodes(second_plan.id, [node.id, second.id], base_updated_at=unbound.updated_at)

    # Moving a plan to the virtual row drops its bindings.
    moved = registry.update_plan(
        second_plan.id, {"project_id": None},
        base_updated_at=registry.store.load_plan(second_plan.id).updated_at,
    )
    assert moved is not None and moved.project_id is None and moved.node_ids == []

    assert registry.delete_plan(first.id)
    assert registry.store.load_plan(first.id) is None


def test_concurrent_plan_binding_settles_to_newer_plan(registry: ProjectRegistry, tmp_path: Path) -> None:
    project = _project(registry, tmp_path, "race")
    node = _node(registry, project, None, NodeState.DONE, 1000.0)
    older = registry.create_plan({
        "project_id": project.id, "title": "旧", "date_start": "2026-12-10", "date_end": "2026-12-10",
    })
    newer = registry.create_plan({
        "project_id": project.id, "title": "新", "date_start": "2026-12-11", "date_end": "2026-12-11",
    })
    # Simulate two devices writing the same node into different plans.
    for plan, stamp in ((older, 10.0), (newer, 20.0)):
        stored = registry.store.load_plan(plan.id).model_copy(update={"node_ids": [node.id], "updated_at": stamp})
        registry.store.write_plan(stored, message="simulate")
    snapshot = registry.timeline_snapshot(tz_offset_minutes=0)
    by_id = {plan["id"]: plan for plan in snapshot["plans"]}
    assert by_id[older.id]["node_ids"] == []
    assert by_id[newer.id]["node_ids"] == [node.id]


def test_user_preview_and_orders_round_trip(registry: ProjectRegistry, tmp_path: Path) -> None:
    project = _project(registry, tmp_path, "meta")
    node = _node(registry, project, None, NodeState.DONE, 1000.0)
    registry.update_timeline_meta(
        project.id,
        user_previews={node.id: "用户改写"},
        node_order={"2026-12-01": ["b", "a", "b"]},
        plan_order=["p2", "p1"],
    )
    snapshot = registry.timeline_snapshot(tz_offset_minutes=0)
    row = snapshot["rows"][0]
    assert row["nodes"][0]["preview"] == "用户改写"
    assert row["nodes"][0]["user_preview"] == "用户改写"
    assert row["nodes"][0]["default_preview"] != "用户改写"
    meta = snapshot["meta"][project.id]
    assert meta["node_order"]["2026-12-01"]["ids"] == ["b", "a"]
    assert meta["plan_order"]["ids"] == ["p2", "p1"]
    # Clearing the override restores the default preview.
    registry.update_timeline_meta(project.id, user_previews={node.id: "  "})
    cleared = registry.timeline_snapshot(tz_offset_minutes=0)["rows"][0]["nodes"][0]
    assert cleared["user_preview"] == ""
    assert cleared["preview"] == cleared["default_preview"]


def test_deleting_a_project_deletes_its_plans_and_meta(registry: ProjectRegistry, tmp_path: Path) -> None:
    project = _project(registry, tmp_path, "gamma")
    plan = registry.create_plan({
        "project_id": project.id, "title": "x", "date_start": "2026-12-01", "date_end": "2026-12-01",
    })
    global_plan = registry.create_plan({
        "project_id": None, "title": "放假", "date_start": "2026-12-24", "date_end": "2026-12-24",
    })
    registry.update_timeline_meta(project.id, plan_order=[plan.id])
    registry.delete_project(project.id)
    assert registry.store.load_plan(plan.id) is None
    assert registry.store.load_plan(global_plan.id) is not None
    assert not (registry.store.root / META_DIRNAME / f"{project.id}.json").exists()


def test_timeline_api_round_trip(registry: ProjectRegistry, tmp_path: Path) -> None:
    a, b = _project(registry, tmp_path, "a"), _project(registry, tmp_path, "b")
    node = _node(registry, a, None, NodeState.DONE, 1000.0)
    with TestClient(create_app(registry=registry)) as client:
        first = client.get("/timeline").json()
        assert set(first["watch"]["projects"]) == {a.id, b.id}
        assert "plans" in first and "meta" in first
        stale = client.put("/timeline/watch", json={"projects": [b.id], "auto_ordered": False, "base_revision": "x"})
        assert stale.status_code == 409
        saved = client.put("/timeline/watch", json={
            "projects": [b.id], "auto_ordered": False, "base_revision": first["watch"]["revision"],
        })
        assert saved.status_code == 200 and saved.json()["projects"] == [b.id]
        assert client.get("/timeline").json()["watch"]["projects"] == [b.id]

        created = client.post("/plans", json={
            "project_id": a.id, "title": "改用 JWT", "date_start": "2026-12-03",
        })
        assert created.status_code == 200
        plan = created.json()
        assert plan["date_end"] == "2026-12-03"
        bad = client.post("/plans", json={"title": "x", "date_start": "2026-12-03", "date_end": "2026-12-01"})
        assert bad.status_code == 400
        patched = client.patch(f"/plans/{plan['id']}", json={"base_updated_at": plan["updated_at"], "body": "因为…"})
        assert patched.status_code == 200 and patched.json()["body"] == "因为…"
        conflict = client.patch(f"/plans/{plan['id']}", json={"base_updated_at": plan["updated_at"], "body": "y"})
        assert conflict.status_code == 409
        bound = client.post(f"/plans/{plan['id']}/nodes", json={
            "base_updated_at": patched.json()["updated_at"], "node_ids": [node.id],
        })
        assert bound.status_code == 200 and bound.json()["node_ids"] == [node.id]
        unbound = client.request("DELETE", f"/plans/{plan['id']}/nodes", json={
            "base_updated_at": bound.json()["updated_at"], "node_ids": [node.id],
        })
        assert unbound.status_code == 200 and unbound.json()["node_ids"] == []
        meta = client.put(f"/timeline/meta/{a.id}", json={"user_previews": {node.id: "hi"}})
        assert meta.status_code == 200 and meta.json()["user_previews"][node.id]["text"] == "hi"
        assert client.delete(f"/plans/{plan['id']}").status_code == 204
        assert client.delete(f"/plans/{plan['id']}").status_code == 404
    assert json.loads((registry.store.root / TIMELINE_FILENAME).read_text())["projects"] == [b.id]
