from __future__ import annotations

import json
from pathlib import Path

import pytest

from miniclaw2.domain import GitLayout
from miniclaw2.git_layout import discard_transient_git_positions, merge_git_layouts
from miniclaw2.migrations.transaction import atomic_json, file_digest
from miniclaw2.restore_git_layout import apply_recovery, recovery_plan


COMMIT = "commit:" + "a" * 40
OTHER = "commit:" + "b" * 40
THIRD = "commit:" + "c" * 40
POSITION = {"x": 10.0, "y": 20.0, "space": "canvas"}


def test_concurrent_git_coordinate_prefers_merging_side_atomically(tmp_path: Path) -> None:
    base, local, remote = (tmp_path / name for name in ("base", "local", "remote"))
    relative = "projects/project/git-layout.json"
    for root, position in ((base, POSITION), (local, {**POSITION, "x": 80}), (remote, {**POSITION, "y": 90})):
        atomic_json(root / "projects/project/project.json", {"id": "project"})
        atomic_json(root / relative, {"schema_version": 1, "nodes": {COMMIT: position}})
    merge_git_layouts(base, local, remote)
    expected = {COMMIT: {**POSITION, "x": 80}}
    assert read_nodes(local) == expected
    assert read_nodes(remote) == expected


def test_concurrent_git_layout_creation_combines_disjoint_and_prefers_local(tmp_path: Path) -> None:
    base, local, remote = (tmp_path / name for name in ("base", "local", "remote"))
    relative = "projects/project/git-layout.json"
    for root in (base, local, remote):
        atomic_json(root / "projects/project/project.json", {"id": "project"})
    local_pos = {"x": 16.0, "y": 1696.0, "space": "canvas"}
    remote_pos = {"x": 56.0, "y": 1672.0, "space": "canvas"}
    other_pos = {"x": 40.0, "y": 192.0, "space": "canvas"}
    third_pos = {"x": 56.0, "y": 1392.0, "space": "canvas"}
    atomic_json(local / relative, {"schema_version": 1, "nodes": {COMMIT: local_pos}})
    atomic_json(remote / relative, {"schema_version": 1, "nodes": {
        COMMIT: remote_pos,
        OTHER: other_pos,
        THIRD: third_pos,
    }})
    merge_git_layouts(base, local, remote)
    expected = {COMMIT: local_pos, OTHER: other_pos, THIRD: third_pos}
    assert read_nodes(local) == expected
    assert read_nodes(remote) == expected


def test_transient_ghost_is_removed_and_never_conflicts(tmp_path: Path) -> None:
    roots = {name: tmp_path / name for name in ("base", "local", "remote")}
    positions = {
        "base": {"commit:ghost": POSITION},
        "local": {"commit:ghost": {**POSITION, "x": 80}, COMMIT: POSITION},
        "remote": {OTHER: POSITION},
    }
    for name, root in roots.items():
        atomic_json(root / "projects/project/project.json", {"id": "project"})
        atomic_json(root / "projects/project/git-layout.json", {
            "schema_version": 1,
            "nodes": positions[name],
        })

    for root in roots.values():
        discard_transient_git_positions(root)
    merge_git_layouts(roots["base"], roots["local"], roots["remote"])

    assert read_nodes(roots["base"]) == {}
    assert read_nodes(roots["local"]) == {COMMIT: POSITION, OTHER: POSITION}
    assert read_nodes(roots["remote"]) == {COMMIT: POSITION, OTHER: POSITION}


def read_nodes(root: Path) -> dict[str, object]:
    return json.loads((root / "projects/project/git-layout.json").read_text())["nodes"]


@pytest.mark.parametrize("local_deleted", [False, True])
def test_concurrent_git_delete_and_move_prefers_merging_side(
    tmp_path: Path, local_deleted: bool,
) -> None:
    roots = {name: tmp_path / name for name in ("base", "local", "remote")}
    moved = {**POSITION, "x": 80}
    for name, root in roots.items():
        atomic_json(root / "projects/project/project.json", {"id": "project"})
        nodes = {COMMIT: POSITION}
        if name == "local":
            nodes = {} if local_deleted else {COMMIT: moved}
        elif name == "remote":
            nodes = {COMMIT: moved} if local_deleted else {}
        atomic_json(root / "projects/project/git-layout.json", {
            "schema_version": 1,
            "nodes": nodes,
        })

    merge_git_layouts(roots["base"], roots["local"], roots["remote"])

    expected = {} if local_deleted else {COMMIT: moved}
    assert read_nodes(roots["local"]) == expected
    assert read_nodes(roots["remote"]) == expected


@pytest.mark.parametrize("deleted_side", ["local", "remote", "both"])
@pytest.mark.parametrize("whole_file", [False, True])
def test_git_layout_deletion_from_either_side_is_merged(
    tmp_path: Path, deleted_side: str, whole_file: bool,
) -> None:
    roots = {name: tmp_path / name for name in ("base", "local", "remote")}
    for name, root in roots.items():
        atomic_json(root / "projects/project/project.json", {"id": "project"})
        deleted = name != "base" and deleted_side in (name, "both")
        if not (deleted and whole_file):
            atomic_json(root / "projects/project/git-layout.json", {
                "schema_version": 1, "nodes": {} if deleted else {COMMIT: POSITION},
            })
    merge_git_layouts(roots["base"], roots["local"], roots["remote"])
    assert read_nodes(roots["local"]) == {}
    assert read_nodes(roots["remote"]) == {}


@pytest.mark.parametrize("deleted_side", ["local", "remote"])
def test_project_deletion_is_not_a_layout_conflict(tmp_path: Path, deleted_side: str) -> None:
    for name in ("base", "local", "remote"):
        if name != deleted_side:
            atomic_json(tmp_path / name / "projects/project/project.json", {"id": "project"})
            atomic_json(tmp_path / name / "projects/project/git-layout.json", {"schema_version": 1, "nodes": {COMMIT: POSITION}})
    merge_git_layouts(tmp_path / "base", tmp_path / "local", tmp_path / "remote")


def backup_fixture(root: Path) -> None:
    inventory = {}
    for project_id in ("one", "two", "deleted"):
        if project_id != "deleted":
            atomic_json(root / "projects" / project_id / "project.json", {"id": project_id})
        for host, hints in (("peer", {COMMIT: {"x": 999, "y": 999}, OTHER: {"x": 50, "y": 60}}),
                            ("native", {COMMIT: {"x": 10, "y": 20}, "commit:ghost": {"x": 70, "y": 80}, "agent": {"x": 0, "y": 0}})):
            relative = f"projects/{project_id}/hosts/{host}/layout.json"
            path = root / "migration-backups/backup/0" / relative
            atomic_json(path, {"layout_hints": hints})
            inventory[relative] = file_digest(path)
    atomic_json(root / ".migration-local/transactions/backup/journal.json", {"inputs": [inventory]})


def test_restore_all_projects_is_verified_additive_and_idempotent(tmp_path: Path) -> None:
    backup_fixture(tmp_path)
    originals = {path: path.read_bytes() for path in tmp_path.rglob("*.json")}
    plan = recovery_plan(tmp_path, "backup", "native")
    assert {project["project_id"] for project in plan["projects"]} == {"one", "two"}
    assert plan["projects"][0]["additions"][COMMIT] == POSITION
    assert "commit:ghost" not in plan["projects"][0]["additions"]
    assert not list((tmp_path / "projects").glob("*/git-layout.json"))
    assert apply_recovery(tmp_path, plan) == {"one": 2, "two": 2}
    assert apply_recovery(tmp_path, recovery_plan(tmp_path, "backup", "native")) == {}
    for path, original in originals.items():
        assert path.read_bytes() == original
    path = tmp_path / "projects/one/git-layout.json"
    payload = json.loads(path.read_text())
    payload["nodes"][COMMIT]["x"] = 123
    atomic_json(path, payload)
    assert recovery_plan(tmp_path, "backup", "native")["projects"][0]["additions"] == {}
    assert json.loads(path.read_text())["nodes"][COMMIT]["x"] == 123


def test_restore_rejects_corruption_before_any_write(tmp_path: Path) -> None:
    backup_fixture(tmp_path)
    source = tmp_path / "migration-backups/backup/0/projects/two/hosts/peer/layout.json"
    source.write_text("{}")
    with pytest.raises(ValueError, match="摘要"):
        recovery_plan(tmp_path, "backup", "native")
    assert not list((tmp_path / "projects").glob("*/git-layout.json"))


def test_restore_never_overwrites_existing_or_concurrent_writes(tmp_path: Path) -> None:
    backup_fixture(tmp_path)
    plan = recovery_plan(tmp_path, "backup", "native")
    path = tmp_path / "projects/one/git-layout.json"
    atomic_json(path, {"schema_version": 1, "nodes": {COMMIT: {**POSITION, "x": 888}}})
    before = path.read_bytes()
    with pytest.raises(FileExistsError):
        apply_recovery(tmp_path, plan)
    assert path.read_bytes() == before
    with pytest.raises(ValueError, match="已有 Git 布局"):
        apply_recovery(tmp_path, recovery_plan(tmp_path, "backup", "native"))
    assert path.read_bytes() == before


@pytest.mark.parametrize("position", [{**POSITION, "x": float("inf")}, {**POSITION, "y": True}, {**POSITION, "space": "planspace:lane"}])
def test_invalid_git_coordinates_are_rejected(position: dict) -> None:
    with pytest.raises(ValueError):
        GitLayout.model_validate({"schema_version": 1, "nodes": {COMMIT: position}})
