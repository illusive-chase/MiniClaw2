from __future__ import annotations

from pathlib import Path
from typing import TypeVar

from .domain import ContextLayout, GitLayout, LaneLayout
from .migrations.transaction import atomic_json
from .migrations.validation import read_object


GHOST_GIT_NODE_ID = "commit:ghost"

_PositionT = TypeVar("_PositionT")


def discard_transient_git_positions(root: Path) -> None:
    """Remove host-local working-tree positions from a shared snapshot."""
    for path in sorted(root.glob("projects/*/git-layout.json")):
        layout = GitLayout.model_validate(read_object(path))
        if GHOST_GIT_NODE_ID not in layout.nodes:
            continue
        layout.nodes.pop(GHOST_GIT_NODE_ID)
        atomic_json(path, layout.model_dump())


def merge_git_layouts(base: Path, local: Path, remote: Path) -> None:
    """Merge cosmetic Git commit positions without blocking metadata sync."""
    _merge_layouts(
        base,
        local,
        remote,
        "git-layout.json",
        GitLayout,
        ignored_node_ids=frozenset({GHOST_GIT_NODE_ID}),
    )


def merge_lane_layouts(base: Path, local: Path, remote: Path) -> None:
    """Merge cosmetic lane positions without blocking metadata sync."""
    _merge_layouts(
        base,
        local,
        remote,
        "lane-layout.json",
        LaneLayout,
    )


def merge_context_layouts(base: Path, local: Path, remote: Path) -> None:
    """Merge cosmetic context card positions and pins without blocking sync."""
    paths = {
        path.relative_to(root)
        for root in (base, local, remote)
        for path in root.glob("projects/*/context-layout.json")
    }
    for relative in sorted(paths):
        project = relative.parent / "project.json"
        if not all((root / project).is_file() for root in (local, remote)):
            continue
        ancestor, ours, theirs = (
            ContextLayout.model_validate(read_object(root / relative))
            if (root / relative).exists()
            else ContextLayout(schema_version=1, nodes={})
            for root in (base, local, remote)
        )
        merged_nodes = _merge_node_map(ancestor.nodes, ours.nodes, theirs.nodes)
        merged_pinned = _merge_pins(ancestor.pinned, ours.pinned, theirs.pinned)
        payload = ContextLayout(
            schema_version=1,
            nodes=merged_nodes,
            pinned=merged_pinned,
        ).model_dump()
        atomic_json(local / relative, payload)
        atomic_json(remote / relative, payload)


def _merge_node_map(
    ancestor: dict[str, _PositionT],
    ours: dict[str, _PositionT],
    theirs: dict[str, _PositionT],
    *,
    ignored_node_ids: frozenset[str] = frozenset(),
) -> dict[str, _PositionT]:
    """Three-way merge of a position map; atomic per node, local wins on conflict."""
    merged: dict[str, _PositionT] = {}
    for node_id in sorted(
        (ancestor.keys() | ours.keys() | theirs.keys()) - ignored_node_ids
    ):
        before, left, right = ancestor.get(node_id), ours.get(node_id), theirs.get(node_id)
        if left == right:
            value = left
        elif left == before:
            value = right
        elif right == before:
            value = left
        else:
            value = left
        if value is not None:
            merged[node_id] = value
    return merged


def _merge_pins(
    ancestor: list[str], ours: list[str], theirs: list[str],
) -> list[str]:
    """Three-way merge of pinned library entries; preserves additions/removals, local order wins."""
    if ours == theirs:
        return list(dict.fromkeys(ours))
    if ours == ancestor:
        return list(dict.fromkeys(theirs))
    if theirs == ancestor:
        return list(dict.fromkeys(ours))
    removed = (set(ancestor) - set(ours)) | (set(ancestor) - set(theirs))
    merged: list[str] = []
    seen: set[str] = set()
    for entry in (*ours, *theirs):
        if entry not in removed and entry not in seen:
            merged.append(entry)
            seen.add(entry)
    return merged


def _merge_layouts(
    base: Path, local: Path, remote: Path, filename: str,
    model: type[GitLayout] | type[LaneLayout],
    *, ignored_node_ids: frozenset[str] = frozenset(),
) -> None:
    paths = {
        path.relative_to(root)
        for root in (base, local, remote)
        for path in root.glob(f"projects/*/{filename}")
    }
    for relative in sorted(paths):
        project = relative.parent / "project.json"
        if not all((root / project).is_file() for root in (local, remote)):
            continue
        ancestor, ours, theirs = (
            model.model_validate(read_object(root / relative)).nodes
            if (root / relative).exists()
            else {}
            for root in (base, local, remote)
        )
        merged = _merge_node_map(
            ancestor, ours, theirs, ignored_node_ids=ignored_node_ids
        )
        payload = model.model_validate({"schema_version": 1, "nodes": merged}).model_dump()
        atomic_json(local / relative, payload)
        atomic_json(remote / relative, payload)
