"""The multi-project timeline: watch list, Plans, per-project metadata, node graph.

Three kinds of durable record live at the metadata root and travel with sync:

``timeline.json``
    Which projects the timeline shows, in row order, plus the lanes the user
    hid. Structurally the sibling of ``home.json``: a revision hash for
    optimistic concurrency on writes, a lenient read that drops archived or
    deleted projects, and a local-wins three-way merge before the Git merge.

``timeline/plans/<plan_id>.json``
    One user-authored Plan per file: a titled date range inside a project (or
    outside every project, the virtual row) that may depend on other Plans and
    carry bound nodes. A file per Plan means two devices adding Plans never
    touch the same path; only the same Plan edited on both sides can collide,
    and that is settled by ``updated_at`` (local wins a tie) during the merge.

``timeline/meta/<project_key>.json``
    Per-project presentation metadata: the user's timeline preview override
    for a node, the order of nodes inside a day, and the stacking order of
    Plans. Every entry carries its own ``updated_at`` so the merge settles
    each independently.

Everything else the timeline draws is derived on read from node records and
never stored: which nodes are visible, the day each one lands on, and the
dependency/resume edges after hidden nodes are contracted away.

The v26 ``schedule/`` entries are no longer read. Their files stay where they
are so an existing store keeps validating and syncing; the timeline starts
with an empty set of Plans.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .migrations.access import storage_function
from .migrations.transaction import atomic_json


TIMELINE_FILENAME = "timeline.json"
#: Legacy v26 schedule entries: validated and merged, never read by the UI.
SCHEDULE_DIRNAME = "schedule"
TIMELINE_DIRNAME = "timeline"
PLANS_DIRNAME = "timeline/plans"
META_DIRNAME = "timeline/meta"
#: The meta file key for Plans that belong to no project (the virtual row).
VIRTUAL_PROJECT_KEY = "virtual"
#: First visit with no watch list: seed it with this many recently active projects.
DEFAULT_WATCH_COUNT = 5
MAX_TITLE_LENGTH = 200
MAX_BODY_LENGTH = 20_000
MAX_PREVIEW_LENGTH = 2_000
MAX_PROMPT_LENGTH = 4_000
MAX_RANGE_DAYS = 400

_PLAN_ID = re.compile(r"^p_[0-9a-f]{6,32}$")
_LEGACY_ENTRY_ID = re.compile(r"^s_[0-9a-f]{6,32}$")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_META_KEY = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

EntryType = Literal["note", "summary", "todo", "milestone"]
TodoState = Literal["open", "done", "cancelled"]


class TimelineConflictError(RuntimeError):
    """The client edited a watch list or Plan that has since changed."""


class ScheduleConflictError(RuntimeError):
    """Legacy name kept so old callers importing it do not break."""


# ---------------------------------------------------------------------------
# Watch list
# ---------------------------------------------------------------------------


class TimelineWatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: Literal[1] = 1
    projects: list[str] = Field(default_factory=list)
    #: True until the user reorders by hand; the client then keeps the order.
    auto_ordered: bool = True
    #: Lanes the user took off the timeline. They stay out of the rows but are
    #: still listed by the project, so restoring one is a single click and the
    #: Plans and bindings inside it never look deleted.
    hidden_lanes: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _unique(self) -> "TimelineWatch":
        if len(set(self.projects)) != len(self.projects):
            raise ValueError("a project appears twice on the timeline")
        if len(set(self.hidden_lanes)) != len(self.hidden_lanes):
            raise ValueError("a direction is hidden twice on the timeline")
        return self

    def revision(self) -> str:
        canonical = json.dumps(
            self.model_dump(), ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def load_timeline(store_root: Path) -> TimelineWatch | None:
    path = store_root / TIMELINE_FILENAME
    if not path.exists():
        return None
    try:
        return TimelineWatch.model_validate(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError) as exc:
        raise ValueError(f"invalid timeline watch list {path}: {exc}") from exc


@storage_function
def save_timeline(store_root: Path, watch: TimelineWatch) -> None:
    atomic_json(
        store_root / TIMELINE_FILENAME,
        TimelineWatch.model_validate(watch.model_dump()).model_dump(),
    )


def reconcile_timeline(
    watch: TimelineWatch | None,
    active_ids: Sequence[str],
    *,
    seed: Sequence[str] = (),
) -> tuple[TimelineWatch, bool]:
    """Drop projects that are gone; seed a missing list from ``seed``.

    Unlike ``home.json`` the watch list is a *subset*: a project created on
    another device does not join it on its own. Hidden lanes are kept as-is
    here — a lane that no longer exists is harmless, and dropping it would
    resurrect it (visible again) the moment it reappeared. Returns the
    converged list and whether it differs from the input (``None`` always
    counts as changed).
    """
    active = set(active_ids)
    if watch is None:
        seeded = [project_id for project_id in seed if project_id in active]
        return TimelineWatch(projects=list(dict.fromkeys(seeded))), True
    kept = [project_id for project_id in watch.projects if project_id in active]
    result = watch.model_copy(update={"projects": kept})
    return result, kept != watch.projects


def merge_timeline(base: Path, local: Path, remote: Path) -> None:
    """Three-way merge of ``timeline.json`` before the Git merge; local wins.

    Removals on either side are honoured, additions from the remote are
    appended after the local order, and ``auto_ordered`` turns false as soon
    as either side has ordered by hand. Hidden lanes union: a lane hidden on
    either side stays hidden, and a lane the ancestor had hidden but a side
    showed again (an explicit restore) wins over the ancestor. The result is
    written to both sides so Git sees no difference to merge.
    """
    paths = [root / TIMELINE_FILENAME for root in (base, local, remote)]
    if not any(path.exists() for path in paths):
        return
    ancestor, ours, theirs = (
        load_timeline(root) or TimelineWatch(projects=[]) for root in (base, local, remote)
    )
    if not paths[1].exists():
        ours = theirs if paths[2].exists() else ours
    if not paths[2].exists():
        theirs = ours
    removed = (set(ancestor.projects) - set(ours.projects)) | (
        set(ancestor.projects) - set(theirs.projects)
    )
    merged = [project_id for project_id in ours.projects if project_id not in removed]
    for project_id in theirs.projects:
        if project_id not in removed and project_id not in merged:
            merged.append(project_id)
    # A side that no longer hides a lane the ancestor hid means the user put
    # it back, so that lane is not re-hidden by the other side's older copy.
    restored = set(ancestor.hidden_lanes) - set(ours.hidden_lanes)
    restored |= set(ancestor.hidden_lanes) - set(theirs.hidden_lanes)
    hidden = [
        lane_id
        for lane_id in dict.fromkeys([*ours.hidden_lanes, *theirs.hidden_lanes])
        if lane_id not in restored
    ]
    result = TimelineWatch(
        projects=merged,
        auto_ordered=ours.auto_ordered and theirs.auto_ordered,
        hidden_lanes=hidden,
    )
    payload = result.model_dump()
    atomic_json(local / TIMELINE_FILENAME, payload)
    atomic_json(remote / TIMELINE_FILENAME, payload)


# ---------------------------------------------------------------------------
# Shared validation helpers
# ---------------------------------------------------------------------------


def _check_date(value: str | None) -> str | None:
    if value is None:
        return None
    if not _DATE.match(value):
        raise ValueError("dates must use the form YYYY-MM-DD")
    date.fromisoformat(value)
    return value


def day_range(start: str, end: str) -> tuple[str, str]:
    first, last = date.fromisoformat(_check_date(start) or ""), date.fromisoformat(_check_date(end) or "")
    if last < first:
        raise ValueError("range must not end before it starts")
    if (last - first).days > MAX_RANGE_DAYS:
        raise ValueError(f"range must be at most {MAX_RANGE_DAYS} days")
    return first.isoformat(), last.isoformat()


def now() -> float:
    return time.time()


def _read_bytes(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _updated_at(payload: bytes) -> float:
    try:
        value = json.loads(payload).get("updated_at")
    except (ValueError, AttributeError):
        return 0.0
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.0


def _newer(local: bytes, remote: bytes) -> bytes:
    """The survivor of a two-sided edit: newer ``updated_at`` wins, local ties."""
    return local if _updated_at(local) >= _updated_at(remote) else remote


def _merge_per_file(base: Path, local: Path, remote: Path, dirname: str) -> None:
    """Settle per-file conflicts in one directory before the Git merge.

    A file only one side touched merges cleanly in Git and is left alone. When
    both sides changed the same file differently, the newer ``updated_at``
    wins (local on a tie); a file deleted on one side and edited on the other
    survives with the edit, since dropping a user's fresh change is the worse
    loss. The winner is written to both sides.
    """
    names: set[str] = set()
    for root in (base, local, remote):
        directory = root / dirname
        if directory.is_dir():
            names.update(path.name for path in directory.glob("*.json"))
    for name in sorted(names):
        before, ours, theirs = (
            _read_bytes(root / dirname / name) for root in (base, local, remote)
        )
        if ours == theirs or theirs == before or ours == before:
            continue
        if ours is None or theirs is None:
            survivor = ours if ours is not None else theirs
        else:
            survivor = _newer(ours, theirs)
        assert survivor is not None
        for root in (local, remote):
            target = root / dirname / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(survivor)


# ---------------------------------------------------------------------------
# Plans
# ---------------------------------------------------------------------------


class Plan(BaseModel):
    """A titled date range on the timeline, optionally bound to a project.

    ``project_id is None`` puts the Plan in the virtual row (no project yet);
    such a Plan never binds nodes. ``node_ids`` is the user's binding — a node
    belongs to at most one Plan, which the reader settles deterministically
    when two devices bound the same node to different Plans.
    """

    model_config = ConfigDict(extra="forbid")

    id: str
    project_id: str | None = None
    title: str
    body: str = ""
    date_start: str
    date_end: str
    depends_on: list[str] = Field(default_factory=list)
    node_ids: list[str] = Field(default_factory=list)
    created_at: float
    updated_at: float
    origin_machine_id: str = ""

    @field_validator("id")
    @classmethod
    def _validate_id(cls, value: str) -> str:
        if not _PLAN_ID.match(value):
            raise ValueError("plan id must use the form p_ followed by hex digits")
        return value

    @field_validator("title")
    @classmethod
    def _validate_title(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("title must not be empty")
        if len(normalized) > MAX_TITLE_LENGTH:
            raise ValueError(f"title must be at most {MAX_TITLE_LENGTH} characters")
        return normalized

    @field_validator("body")
    @classmethod
    def _validate_body(cls, value: str) -> str:
        if len(value) > MAX_BODY_LENGTH:
            raise ValueError(f"body must be at most {MAX_BODY_LENGTH} characters")
        return value

    @field_validator("date_start", "date_end")
    @classmethod
    def _validate_dates(cls, value: str) -> str:
        checked = _check_date(value)
        assert checked is not None
        return checked

    @model_validator(mode="after")
    def _check_shape(self) -> "Plan":
        if self.date_end < self.date_start:
            raise ValueError("a plan must not end before it starts")
        if len(set(self.depends_on)) != len(self.depends_on):
            raise ValueError("plan dependencies must be unique")
        if self.id in self.depends_on:
            raise ValueError("a plan cannot depend on itself")
        if len(set(self.node_ids)) != len(self.node_ids):
            raise ValueError("node references must be unique")
        if self.project_id is None and self.node_ids:
            raise ValueError("a plan outside a project cannot bind nodes")
        return self


def new_plan_id() -> str:
    return f"p_{uuid4().hex[:12]}"


def _plan_path(store_root: Path, plan_id: str) -> Path:
    if not _PLAN_ID.match(plan_id):
        raise ValueError("invalid plan id")
    return store_root / PLANS_DIRNAME / f"{plan_id}.json"


def load_plan_file(path: Path) -> Plan:
    try:
        plan = Plan.model_validate(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError) as exc:
        raise ValueError(f"invalid plan {path}: {exc}") from exc
    if path.stem != plan.id:
        raise ValueError(f"plan {path} does not match its id {plan.id}")
    return plan


def load_plan(store_root: Path, plan_id: str) -> Plan | None:
    path = _plan_path(store_root, plan_id)
    if not path.exists():
        return None
    return load_plan_file(path)


def list_plans(store_root: Path) -> list[Plan]:
    directory = store_root / PLANS_DIRNAME
    if not directory.is_dir():
        return []
    return [load_plan_file(path) for path in sorted(directory.glob("p_*.json"))]


@storage_function
def save_plan(store_root: Path, plan: Plan) -> None:
    atomic_json(
        _plan_path(store_root, plan.id),
        Plan.model_validate(plan.model_dump()).model_dump(),
    )


@storage_function
def delete_plan_file(store_root: Path, plan_id: str) -> bool:
    path = _plan_path(store_root, plan_id)
    if not path.exists():
        return False
    path.unlink()
    return True


def merge_plans(base: Path, local: Path, remote: Path) -> None:
    """Settle per-Plan conflicts before the Git merge (same rule as schedule)."""
    _merge_per_file(base, local, remote, PLANS_DIRNAME)


def plan_has_cycle(edges: dict[str, set[str]]) -> bool:
    """True when the plan dependency graph contains a cycle."""
    state: dict[str, int] = {}
    for start in edges:
        if state.get(start):
            continue
        stack: list[tuple[str, int]] = [(start, 0)]
        while stack:
            node, index = stack.pop()
            if index == 0:
                if state.get(node) == 1:
                    return True
                if state.get(node) == 2:
                    continue
                state[node] = 1
            neighbours = sorted(edges.get(node, ()))
            if index < len(neighbours):
                stack.append((node, index + 1))
                target = neighbours[index]
                if state.get(target) == 1:
                    return True
                if state.get(target, 0) == 0:
                    stack.append((target, 0))
            else:
                state[node] = 2
    return False


# ---------------------------------------------------------------------------
# Per-project presentation metadata
# ---------------------------------------------------------------------------


class UserPreview(BaseModel):
    """A user override of a node's timeline preview. Empty text clears it."""

    model_config = ConfigDict(extra="forbid")

    text: str = ""
    updated_at: float = 0.0

    @field_validator("text")
    @classmethod
    def _validate_text(cls, value: str) -> str:
        if len(value) > MAX_PREVIEW_LENGTH:
            raise ValueError(f"preview must be at most {MAX_PREVIEW_LENGTH} characters")
        return value


class OrderEntry(BaseModel):
    """A saved ordering of ids (nodes inside one day, or plans in a project)."""

    model_config = ConfigDict(extra="forbid")

    ids: list[str] = Field(default_factory=list)
    updated_at: float = 0.0

    @model_validator(mode="after")
    def _unique(self) -> "OrderEntry":
        if len(set(self.ids)) != len(self.ids):
            raise ValueError("order ids must be unique")
        return self


class TimelineMeta(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: Literal[1] = 1
    user_previews: dict[str, UserPreview] = Field(default_factory=dict)
    node_order: dict[str, OrderEntry] = Field(default_factory=dict)
    plan_order: OrderEntry = Field(default_factory=OrderEntry)

    @field_validator("node_order")
    @classmethod
    def _validate_days(cls, value: dict[str, OrderEntry]) -> dict[str, OrderEntry]:
        for day in value:
            _check_date(day)
        return value


def _check_meta_key(key: str) -> str:
    if not _META_KEY.match(key):
        raise ValueError("invalid timeline meta key")
    return key


def _meta_path(store_root: Path, key: str) -> Path:
    return store_root / META_DIRNAME / f"{_check_meta_key(key)}.json"


def load_meta_file(path: Path) -> TimelineMeta:
    try:
        meta = TimelineMeta.model_validate(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError) as exc:
        raise ValueError(f"invalid timeline meta {path}: {exc}") from exc
    if path.stem != path.name.removesuffix(".json"):
        raise ValueError(f"timeline meta {path} has an invalid name")
    return meta


def load_meta(store_root: Path, key: str) -> TimelineMeta:
    path = _meta_path(store_root, key)
    if not path.exists():
        return TimelineMeta()
    return load_meta_file(path)


def list_meta(store_root: Path) -> dict[str, TimelineMeta]:
    directory = store_root / META_DIRNAME
    if not directory.is_dir():
        return {}
    out: dict[str, TimelineMeta] = {}
    for path in sorted(directory.glob("*.json")):
        out[path.stem] = load_meta_file(path)
    return out


@storage_function
def save_meta(store_root: Path, key: str, meta: TimelineMeta) -> None:
    atomic_json(
        _meta_path(store_root, key),
        TimelineMeta.model_validate(meta.model_dump()).model_dump(),
    )


def _merge_entry(
    base: Any, ours: Any, theirs: Any, stamp: Any
) -> Any:
    """Settle one stamped entry: unchanged side yields; both changed → newer."""
    if ours == theirs:
        return ours
    if ours == base:
        return theirs
    if theirs == base:
        return ours
    if ours is None:
        return theirs
    if theirs is None:
        return ours
    return ours if stamp(ours) >= stamp(theirs) else theirs


def merge_meta(base: TimelineMeta, local: TimelineMeta, remote: TimelineMeta) -> TimelineMeta:
    previews: dict[str, UserPreview] = {}
    for node_id in set(base.user_previews) | set(local.user_previews) | set(remote.user_previews):
        picked = _merge_entry(
            base.user_previews.get(node_id),
            local.user_previews.get(node_id),
            remote.user_previews.get(node_id),
            lambda entry: entry.updated_at,
        )
        if picked is not None:
            previews[node_id] = picked
    node_order: dict[str, OrderEntry] = {}
    for day in set(base.node_order) | set(local.node_order) | set(remote.node_order):
        picked = _merge_entry(
            base.node_order.get(day),
            local.node_order.get(day),
            remote.node_order.get(day),
            lambda entry: entry.updated_at,
        )
        if picked is not None:
            node_order[day] = picked
    plan_order = _merge_entry(
        base.plan_order if base.plan_order.ids or base.plan_order.updated_at else None,
        local.plan_order if local.plan_order.ids or local.plan_order.updated_at else None,
        remote.plan_order if remote.plan_order.ids or remote.plan_order.updated_at else None,
        lambda entry: entry.updated_at,
    ) or OrderEntry()
    return TimelineMeta(
        user_previews=previews, node_order=node_order, plan_order=plan_order
    )


def merge_timeline_meta(base: Path, local: Path, remote: Path) -> None:
    """Settle per-project meta conflicts before the Git merge.

    Each entry (one node's preview, one day's node order, the plan order) is
    merged on its own ``updated_at``; untouched sides yield to the other.
    """
    names: set[str] = set()
    for root in (base, local, remote):
        directory = root / META_DIRNAME
        if directory.is_dir():
            names.update(path.name for path in directory.glob("*.json"))
    for name in sorted(names):
        paths = [root / META_DIRNAME / name for root in (base, local, remote)]
        before, ours, theirs = (_read_bytes(path) for path in paths)
        if ours == theirs or theirs == before or ours == before:
            continue
        if ours is None or theirs is None:
            survivor = ours if ours is not None else theirs
        else:
            try:
                merged = merge_meta(
                    load_meta_file(paths[0]) if paths[0].exists() else TimelineMeta(),
                    load_meta_file(paths[1]),
                    load_meta_file(paths[2]),
                )
            except ValueError:
                survivor = _newer(ours, theirs)
            else:
                survivor = json.dumps(
                    merged.model_dump(), ensure_ascii=False, indent=2
                ).encode("utf-8") + b"\n"
        assert survivor is not None
        for root in (local, remote):
            target = root / META_DIRNAME / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(survivor)


# ---------------------------------------------------------------------------
# Legacy v26 schedule entries (kept for validation and sync only)
# ---------------------------------------------------------------------------


class ScheduleEntry(BaseModel):
    """A v26 schedule entry. Never read by the timeline; validated so old
    files left in a store still pass sync and migration checks."""

    model_config = ConfigDict(extra="forbid")

    id: str
    type: EntryType
    title: str
    body: str = ""
    project_id: str | None = None
    planspace_id: str | None = None
    date: str | None = None
    date_end: str | None = None
    todo_state: TodoState | None = None
    dispatched_node_ids: list[str] = Field(default_factory=list)
    linked_node_ids: list[str] = Field(default_factory=list)
    drafted_by_assistant: bool = False
    created_at: float
    updated_at: float
    origin_machine_id: str = ""

    @field_validator("id")
    @classmethod
    def _validate_id(cls, value: str) -> str:
        if not _LEGACY_ENTRY_ID.match(value):
            raise ValueError("schedule entry id must use the form s_ followed by hex digits")
        return value

    @field_validator("date", "date_end")
    @classmethod
    def _validate_dates(cls, value: str | None) -> str | None:
        return _check_date(value)


def load_entry_file(path: Path) -> ScheduleEntry:
    try:
        entry = ScheduleEntry.model_validate(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError) as exc:
        raise ValueError(f"invalid schedule entry {path}: {exc}") from exc
    if path.stem != entry.id:
        raise ValueError(f"schedule entry {path} does not match its id {entry.id}")
    return entry


def merge_schedule(base: Path, local: Path, remote: Path) -> None:
    """Settle legacy schedule entry conflicts before the Git merge."""
    _merge_per_file(base, local, remote, SCHEDULE_DIRNAME)


# ---------------------------------------------------------------------------
# Derived node graph (never persisted)
# ---------------------------------------------------------------------------


#: Node states the timeline draws: finished work plus anything still active.
VISIBLE_STATES = frozenset({
    "done", "running", "queued", "waiting", "awaiting_human_input",
})
#: Node states the timeline reads as "a human is needed now".
WAITING_STATES = frozenset({"waiting", "awaiting_human_input"})
RUNNING_STATES = frozenset({"running", "queued"})


def local_day(timestamp: float, tz_offset_minutes: int) -> str:
    """Calendar day of ``timestamp`` in the viewer's zone.

    ``tz_offset_minutes`` follows ``Date.prototype.getTimezoneOffset``: UTC
    minus local, so UTC+8 is ``-480``.
    """
    moment = datetime.fromtimestamp(timestamp, timezone.utc) - timedelta(minutes=tz_offset_minutes)
    return moment.date().isoformat()


def _stamp(payload: dict[str, Any]) -> float | None:
    for key in ("finished_at", "started_at", "created_at"):
        value = payload.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
    return None


def _first_line(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    for line in value.splitlines():
        text = " ".join(line.split())
        if text:
            return text
    return ""


def node_day(
    payload: dict[str, Any], *, tz_offset_minutes: int, today: str
) -> str:
    """The day a visible node lands on.

    Finished work lands on the local day it finished (falling back to its
    start or creation time); anything still active lands on today, so running
    or waiting work is always on the today line.
    """
    if payload.get("state") == "done":
        stamp = _stamp(payload)
        if stamp is not None:
            return local_day(stamp, tz_offset_minutes)
    return today


def default_preview(payload: dict[str, Any], preview: dict[str, str] | None) -> str:
    """Preview text with no user override: preview.json summary, then its
    motivation, then the node's own summary or the first line of its prompt."""
    fields = preview or {}
    summary = (fields.get("summary") or "").strip()
    if summary:
        return summary
    motivation = (fields.get("motivation") or "").strip()
    if motivation:
        return motivation
    return (
        _first_line(payload.get("summary"))
        or _first_line(payload.get("prompt"))
        or _first_line(payload.get("prompt_draft"))
    )


def _raw_upstream(
    payload: dict[str, Any], by_id: dict[str, dict[str, Any]]
) -> tuple[list[str], str | None]:
    """Raw upstream node ids: ``scheduled_deps`` plus the resume/continue source.

    The continue source follows the canvas rule: an explicit
    ``resume_from_node_id`` always counts; ``parent_node_id`` counts only for
    an agent node that is not a review, was not proposed, declares no
    ``scheduled_deps``, and whose parent is not a Git op.
    """
    deps: list[str] = []
    raw_deps = payload.get("scheduled_deps")
    if isinstance(raw_deps, list):
        for dep in raw_deps:
            if isinstance(dep, str) and dep and dep not in deps:
                deps.append(dep)
    resume = payload.get("resume_from_node_id")
    if not (isinstance(resume, str) and resume):
        resume = None
        parent_id = payload.get("parent_node_id")
        if (
            isinstance(parent_id, str)
            and parent_id
            and payload.get("kind") == "agent"
            and payload.get("category") != "review"
            and not payload.get("proposed_by")
            and not deps
        ):
            parent = by_id.get(parent_id)
            if parent is not None and parent.get("kind") != "op":
                resume = parent_id
    return deps, resume


def visible_upstream(
    payload: dict[str, Any],
    by_id: dict[str, dict[str, Any]],
    visible_ids: set[str],
) -> tuple[list[str], list[str]]:
    """Contract hidden nodes out of one node's dependency and resume edges.

    A dep or resume that points at a hidden node (failed, cancelled, Git op,
    draft, or a node in a hidden lane) walks that node's own upstream until it
    reaches a visible ancestor, so hiding a failed attempt never breaks the
    chain. Cycles are cut by a visited set; missing nodes contribute nothing.
    """
    deps, resume = _raw_upstream(payload, by_id)

    def resolve(starts: Iterable[str]) -> list[str]:
        out: list[str] = []
        stack = list(reversed(list(starts)))
        seen: set[str] = set()
        while stack:
            current = stack.pop()
            if current in seen:
                continue
            seen.add(current)
            if current in visible_ids:
                if current not in out:
                    out.append(current)
                continue
            hidden = by_id.get(current)
            if hidden is None:
                continue
            sub_deps, sub_resume = _raw_upstream(hidden, by_id)
            stack.extend(reversed(sub_deps))
            if sub_resume:
                stack.append(sub_resume)
        return out

    return resolve(deps), resolve([resume] if resume else [])


# ---------------------------------------------------------------------------
# Node fact cache
# ---------------------------------------------------------------------------


_FACT_KEYS = (
    "id", "kind", "state", "category", "planspace_id", "summary", "prompt",
    "prompt_draft", "created_at", "started_at", "finished_at", "proposed_by",
    "scheduled_deps", "resume_from_node_id", "parent_node_id",
)

_PREVIEW_FIELDS = ("motivation", "summary", "next_implications")


class TimelineNodeIndex:
    """Raw node fields and previews across projects, re-parsing only changed files.

    The same trade as ``ActiveNodesIndex``: building ``Node`` models for every
    record on every timeline read is what this avoids. Only the handful of
    fields the timeline draws are kept.
    """

    def __init__(self) -> None:
        self._cache: dict[str, dict[str, tuple[int, int, dict[str, Any]]]] = {}
        self._previews: dict[str, dict[str, tuple[int, int, dict[str, str]]]] = {}

    def retain_projects(self, project_ids: set[str]) -> None:
        for known in list(self._cache):
            if known not in project_ids:
                self._cache.pop(known, None)
                self._previews.pop(known, None)

    def payloads(self, store_root: Path, project_id: str) -> list[dict[str, Any]]:
        cached = self._cache.get(project_id) or {}
        fresh: dict[str, tuple[int, int, dict[str, Any]]] = {}
        out: list[dict[str, Any]] = []
        hosts = store_root / "projects" / project_id / "hosts"
        for path in hosts.glob("*/nodes/*/node.json"):
            key = str(path)
            try:
                stat = path.stat()
            except OSError:
                continue
            signature = (stat.st_mtime_ns, stat.st_size)
            hit = cached.get(key)
            if hit is not None and (hit[0], hit[1]) == signature:
                fresh[key] = hit
                out.append(hit[2])
                continue
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(raw, dict) or not isinstance(raw.get("id"), str):
                continue
            facts = {name: raw.get(name) for name in _FACT_KEYS}
            fresh[key] = (signature[0], signature[1], facts)
            out.append(facts)
        self._cache[project_id] = fresh
        return out

    def previews(self, store_root: Path, project_id: str) -> dict[str, dict[str, str]]:
        """Agent-written ``preview.json`` fields per node id, cached by mtime."""
        cached = self._previews.get(project_id) or {}
        fresh: dict[str, tuple[int, int, dict[str, str]]] = {}
        out: dict[str, dict[str, str]] = {}
        hosts = store_root / "projects" / project_id / "hosts"
        for path in hosts.glob("*/nodes/*/preview.json"):
            node_id = path.parent.name
            key = str(path)
            try:
                stat = path.stat()
            except OSError:
                continue
            signature = (stat.st_mtime_ns, stat.st_size)
            hit = cached.get(key)
            if hit is not None and (hit[0], hit[1]) == signature:
                fresh[key] = hit
                out[node_id] = hit[2]
                continue
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(raw, dict):
                continue
            fields = {
                name: raw[name] if isinstance(raw.get(name), str) else ""
                for name in _PREVIEW_FIELDS
            }
            fresh[key] = (signature[0], signature[1], fields)
            out[node_id] = fields
        self._previews[project_id] = fresh
        return out
