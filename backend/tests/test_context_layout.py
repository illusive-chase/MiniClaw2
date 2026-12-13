from __future__ import annotations

import json
from pathlib import Path

import pytest

from miniclaw2.domain import ContextLayout, Node, NodePosition, Project
from miniclaw2.git_layout import merge_context_layouts
from miniclaw2.migrations.errors import MigrationError
from miniclaw2.migrations.transaction import atomic_json
from miniclaw2.migrations.validation import validate
from miniclaw2.store import Store


CONTEXT = "ctx:project-root::context::CONTEXT.md"
LANE_CONTEXT = "ctx:contextspace::planspace::planspaces/lane/CONTEXT.md"
POSITION = {"x": 400.0, "y": 800.0, "space": "canvas"}


def test_context_positions_are_shared_and_retained_without_owners(tmp_path: Path) -> None:
    store = Store(tmp_path)
    project = store.create_project(Project(root_path=str(tmp_path)))
    owner = store.create_node(Node(model_preset_id="opus-4-8", project_id=project.id))
    expected = {CONTEXT: NodePosition(**POSITION)}
    assert store.read_context_positions(project.id) == {}
    assert store.update_context_positions(project.id, expected, []) == expected
    store.delete_node(project.id, owner.id)
    assert store.update_context_positions(project.id, {}, []) == expected
    lane_position = NodePosition(x=700, y=900, space="planspace:lane")
    expected[LANE_CONTEXT] = lane_position
    assert store.update_context_positions(project.id, {LANE_CONTEXT: lane_position}, []) == expected
    assert Store(tmp_path).read_context_positions(project.id) == expected
    assert store.read_node_positions(project.id) == {}
    assert store.update_context_positions(project.id, {}, [CONTEXT]) == {LANE_CONTEXT: lane_position}
    binding = tmp_path / "projects" / project.id / "hosts" / store.machine.id / "local.json"
    binding.unlink()
    assert store.read_context_positions(project.id) == {LANE_CONTEXT: lane_position}
    with pytest.raises(ValueError, match="未绑定"):
        store.update_context_positions(project.id, {}, [LANE_CONTEXT])


@pytest.mark.parametrize("payload", [
    {"schema_version": 2, "nodes": {}},
    {"schema_version": True, "nodes": {}},
    {"schema_version": 1, "nodes": {"ctx:bad": POSITION}},
    {"schema_version": 1, "nodes": {"err:owner": POSITION}},
    *({"schema_version": 1, "nodes": {CONTEXT: position}} for position in [
        {**POSITION, "x": float("nan")}, {**POSITION, "y": float("inf")},
        {**POSITION, "x": True}, {**POSITION, "space": "planspace:"},
        {**POSITION, "space": "other"}, {**POSITION, "unknown": 1},
    ]),
])
def test_context_schema_rejects_invalid_positions(payload: dict) -> None:
    with pytest.raises(ValueError):
        ContextLayout.model_validate(payload)


def test_context_layout_is_validated_in_shared_tree(tmp_path: Path) -> None:
    store = Store(tmp_path)
    project = store.create_project(Project(root_path=str(tmp_path)))
    store.update_context_positions(project.id, {CONTEXT: NodePosition(**POSITION)}, [])
    validate(tmp_path)
    path = tmp_path / "projects" / project.id / "context-layout.json"
    before = path.read_bytes()
    with pytest.raises(ValueError):
        store.update_context_positions(project.id, {CONTEXT: NodePosition(x=1, y=2, space="canvas")}, ["err:owner"])
    assert path.read_bytes() == before
    atomic_json(path, {"schema_version": 2, "nodes": {}})
    with pytest.raises(MigrationError):
        validate(tmp_path)


def read_context_layout(root: Path) -> dict[str, object]:
    return json.loads((root / "projects/project/context-layout.json").read_text())


def test_concurrent_context_coordinate_prefers_merging_side_atomically(tmp_path: Path) -> None:
    base, local, remote = (tmp_path / name for name in ("base", "local", "remote"))
    relative = "projects/project/context-layout.json"
    for root, position in ((base, POSITION), (local, {**POSITION, "x": 90}), (remote, {**POSITION, "y": 100})):
        atomic_json(root / "projects/project/project.json", {"id": "project"})
        atomic_json(root / relative, {"schema_version": 1, "nodes": {CONTEXT: position}})
    merge_context_layouts(base, local, remote)
    expected = {CONTEXT: {**POSITION, "x": 90}}
    assert read_context_layout(local)["nodes"] == expected
    assert read_context_layout(remote)["nodes"] == expected


def test_disjoint_context_changes_and_pins_are_combined(tmp_path: Path) -> None:
    base, local, remote = (tmp_path / name for name in ("base", "local", "remote"))
    relative = "projects/project/context-layout.json"
    for root in (base, local, remote):
        atomic_json(root / "projects/project/project.json", {"id": "project"})
    atomic_json(base / relative, {
        "schema_version": 1,
        "nodes": {CONTEXT: POSITION},
        "pinned": ["principles.keep", "principles.drop-local", "skills.drop-remote"],
    })
    atomic_json(local / relative, {
        "schema_version": 1,
        "nodes": {CONTEXT: {**POSITION, "x": 90}},
        "pinned": ["principles.keep", "skills.drop-remote", "principles.local-add"],
    })
    atomic_json(remote / relative, {
        "schema_version": 1,
        "nodes": {CONTEXT: POSITION, LANE_CONTEXT: POSITION},
        "pinned": ["principles.keep", "principles.drop-local", "skills.remote-add"],
    })
    merge_context_layouts(base, local, remote)
    expected_nodes = {CONTEXT: {**POSITION, "x": 90}, LANE_CONTEXT: POSITION}
    expected_pinned = ["principles.keep", "principles.local-add", "skills.remote-add"]
    for root in (local, remote):
        payload = read_context_layout(root)
        assert payload["nodes"] == expected_nodes
        assert payload["pinned"] == expected_pinned


def test_context_pins_follow_remote_reorder_when_local_untouched(tmp_path: Path) -> None:
    base, local, remote = (tmp_path / name for name in ("base", "local", "remote"))
    relative = "projects/project/context-layout.json"
    for root in (base, local, remote):
        atomic_json(root / "projects/project/project.json", {"id": "project"})
    atomic_json(base / relative, {"schema_version": 1, "nodes": {}, "pinned": ["principles.a", "skills.b"]})
    atomic_json(local / relative, {"schema_version": 1, "nodes": {}, "pinned": ["principles.a", "skills.b"]})
    atomic_json(remote / relative, {"schema_version": 1, "nodes": {}, "pinned": ["skills.b", "principles.a"]})
    merge_context_layouts(base, local, remote)
    assert read_context_layout(local)["pinned"] == ["skills.b", "principles.a"]
    assert read_context_layout(remote)["pinned"] == ["skills.b", "principles.a"]


@pytest.mark.parametrize("local_deleted", [False, True])
def test_concurrent_context_delete_and_move_prefers_merging_side(
    tmp_path: Path, local_deleted: bool,
) -> None:
    roots = {name: tmp_path / name for name in ("base", "local", "remote")}
    moved = {**POSITION, "x": 90}
    for name, root in roots.items():
        atomic_json(root / "projects/project/project.json", {"id": "project"})
        nodes = {CONTEXT: POSITION}
        if name == "local":
            nodes = {} if local_deleted else {CONTEXT: moved}
        elif name == "remote":
            nodes = {CONTEXT: moved} if local_deleted else {}
        atomic_json(root / "projects/project/context-layout.json", {
            "schema_version": 1,
            "nodes": nodes,
        })
    merge_context_layouts(roots["base"], roots["local"], roots["remote"])
    expected = {} if local_deleted else {CONTEXT: moved}
    assert read_context_layout(roots["local"])["nodes"] == expected
    assert read_context_layout(roots["remote"])["nodes"] == expected


@pytest.mark.parametrize("deleted_side", ["local", "remote", "both"])
@pytest.mark.parametrize("whole_file", [False, True])
def test_context_deletion_from_either_side_is_merged(
    tmp_path: Path, deleted_side: str, whole_file: bool,
) -> None:
    roots = {name: tmp_path / name for name in ("base", "local", "remote")}
    for name, root in roots.items():
        atomic_json(root / "projects/project/project.json", {"id": "project"})
        deleted = name != "base" and deleted_side in (name, "both")
        if not (deleted and whole_file):
            atomic_json(root / "projects/project/context-layout.json", {
                "schema_version": 1, "nodes": {} if deleted else {CONTEXT: POSITION},
            })
    merge_context_layouts(roots["base"], roots["local"], roots["remote"])
    assert read_context_layout(roots["local"])["nodes"] == {}
    assert read_context_layout(roots["remote"])["nodes"] == {}


@pytest.mark.parametrize("deleted_side", ["local", "remote"])
def test_deleted_project_does_not_block_context_merge(tmp_path: Path, deleted_side: str) -> None:
    for name in ("base", "local", "remote"):
        if name != deleted_side:
            atomic_json(tmp_path / name / "projects/project/project.json", {"id": "project"})
            atomic_json(tmp_path / name / "projects/project/context-layout.json", {"schema_version": 1, "nodes": {CONTEXT: POSITION}})
    merge_context_layouts(tmp_path / "base", tmp_path / "local", tmp_path / "remote")


def test_context_pins_round_trip_without_clobbering_positions(tmp_path: Path) -> None:
    """A pin is view state for a card parked on the canvas.

    It shares ``context-layout.json`` with positions, so either write must keep
    the other; the id shape check keeps a pin from steering a layout lookup.
    """
    store = Store(tmp_path)
    project = store.create_project(Project(root_path=str(tmp_path)))
    assert store.read_context_pins(project.id) == []
    pinned = store.update_context_pins(
        project.id, ["principles.careful", "skills.search"], []
    )
    assert pinned == ["principles.careful", "skills.search"]
    # Dropping the same entry again moves its card; it does not stack.
    assert store.update_context_pins(project.id, ["principles.careful"], []) == pinned

    store.update_context_positions(project.id, {CONTEXT: NodePosition(**POSITION)}, [])
    assert store.read_context_pins(project.id) == pinned
    assert store.update_context_pins(project.id, [], ["principles.careful"]) == ["skills.search"]
    assert store.read_context_positions(project.id) == {CONTEXT: NodePosition(**POSITION)}
    assert Store(tmp_path).read_context_pins(project.id) == ["skills.search"]

    for bad in ("../principles/escape", "principles.", "principles.Bad_Slug", "skills"):
        with pytest.raises(ValueError, match="unknown library entry"):
            store.update_context_pins(project.id, [bad], [])
