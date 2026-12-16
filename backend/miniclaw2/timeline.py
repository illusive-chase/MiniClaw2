"""The multi-project timeline: watch list, schedule entries, derived activity.

Two kinds of durable record live at the metadata root and travel with sync:

``timeline.json``
    Which projects the timeline shows, in row order. Structurally the sibling
    of ``home.json``: a revision hash for optimistic concurrency on writes, a
    lenient read that drops archived/deleted projects, and a local-wins
    three-way merge before the Git merge.

``schedule/<entry_id>.json``
    One user-authored entry per file — a note, a summary, a todo or a
    milestone. A file per entry means two devices adding entries never touch
    the same path; only the same entry edited on both sides can collide, and
    that is settled by ``updated_at`` (local wins a tie) during the merge.

Everything else the timeline draws is derived on read from node records and
never stored: per-day finished steps, who is waiting for a human, and the
execution state of a dispatched todo. Failures and published artifacts are
deliberately not derived — the timeline answers "what got done", and a step
that failed and was fixed by a rerun should not leave a mark.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .migrations.access import storage_function
from .migrations.transaction import atomic_json


TIMELINE_FILENAME = "timeline.json"
SCHEDULE_DIRNAME = "schedule"
#: The ``proposed_by`` prefix a dispatched virtual carries.
SCHEDULE_PROPOSER_PREFIX = "schedule:"
#: First visit with no watch list: seed it with this many recently active projects.
DEFAULT_WATCH_COUNT = 5
MAX_TITLE_LENGTH = 200
MAX_BODY_LENGTH = 20_000
MAX_RANGE_DAYS = 400

_ENTRY_ID = re.compile(r"^s_[0-9a-f]{6,32}$")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

EntryType = Literal["note", "summary", "todo", "milestone"]
TodoState = Literal["open", "done", "cancelled"]


class TimelineConflictError(RuntimeError):
    """The client edited a watch list that has since changed on the server."""


class ScheduleConflictError(RuntimeError):
    """The client edited an entry that has since changed on the server."""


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
    #: entries inside it never look deleted.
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
# Schedule entries
# ---------------------------------------------------------------------------


def _check_date(value: str | None) -> str | None:
    if value is None:
        return None
    if not _DATE.match(value):
        raise ValueError("dates must use the form YYYY-MM-DD")
    date.fromisoformat(value)
    return value


class ScheduleEntry(BaseModel):
    """A user-authored (or user-accepted) item drawn on the timeline.

    Dates are local calendar dates without a time zone: a deadline of
    ``2026-12-18`` means that day wherever the user is looking from.
    """

    model_config = ConfigDict(extra="forbid")

    id: str
    type: EntryType
    title: str
    body: str = ""
    project_id: str | None = None
    planspace_id: str | None = None
    date: str | None = None
    date_end: str | None = None
    #: Only the user's own verdict. A dispatched todo's execution state is
    #: derived from ``dispatched_node_ids`` and never written here.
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
        if not _ENTRY_ID.match(value):
            raise ValueError("schedule entry id must use the form s_ followed by hex digits")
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

    @field_validator("date", "date_end")
    @classmethod
    def _validate_dates(cls, value: str | None) -> str | None:
        return _check_date(value)

    @model_validator(mode="after")
    def _check_shape(self) -> "ScheduleEntry":
        if self.planspace_id is not None and self.project_id is None:
            raise ValueError("a direction-scoped entry must name its project")
        if self.type == "summary":
            if self.date is None or self.date_end is None:
                raise ValueError("a summary covers a date range")
            if self.date_end < self.date:
                raise ValueError("a summary must not end before it starts")
        else:
            if self.date_end is not None:
                raise ValueError("only summaries carry date_end")
            if self.type in ("note", "milestone") and self.date is None:
                raise ValueError(f"a {self.type} needs a date")
        if self.type == "todo":
            if self.todo_state is None:
                raise ValueError("a todo needs todo_state")
        elif self.todo_state is not None:
            raise ValueError("only todos carry todo_state")
        if self.type != "todo" and self.dispatched_node_ids:
            raise ValueError("only todos can be dispatched")
        if self.dispatched_node_ids and self.project_id is None:
            raise ValueError("a dispatched todo must belong to a project")
        for ids in (self.dispatched_node_ids, self.linked_node_ids):
            if len(set(ids)) != len(ids):
                raise ValueError("node references must be unique")
        return self


def new_entry_id() -> str:
    return f"s_{uuid4().hex[:12]}"


def _entry_path(store_root: Path, entry_id: str) -> Path:
    if not _ENTRY_ID.match(entry_id):
        raise ValueError("invalid schedule entry id")
    return store_root / SCHEDULE_DIRNAME / f"{entry_id}.json"


def load_entry_file(path: Path) -> ScheduleEntry:
    try:
        entry = ScheduleEntry.model_validate(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError) as exc:
        raise ValueError(f"invalid schedule entry {path}: {exc}") from exc
    if path.stem != entry.id:
        raise ValueError(f"schedule entry {path} does not match its id {entry.id}")
    return entry


def load_entry(store_root: Path, entry_id: str) -> ScheduleEntry | None:
    path = _entry_path(store_root, entry_id)
    if not path.exists():
        return None
    return load_entry_file(path)


def list_entries(store_root: Path) -> list[ScheduleEntry]:
    directory = store_root / SCHEDULE_DIRNAME
    if not directory.is_dir():
        return []
    entries: list[ScheduleEntry] = []
    for path in sorted(directory.glob("s_*.json")):
        entries.append(load_entry_file(path))
    return entries


@storage_function
def save_entry(store_root: Path, entry: ScheduleEntry) -> None:
    atomic_json(
        _entry_path(store_root, entry.id),
        ScheduleEntry.model_validate(entry.model_dump()).model_dump(),
    )


@storage_function
def delete_entry_file(store_root: Path, entry_id: str) -> bool:
    path = _entry_path(store_root, entry_id)
    if not path.exists():
        return False
    path.unlink()
    return True


def merge_schedule(base: Path, local: Path, remote: Path) -> None:
    """Settle per-entry conflicts before the Git merge.

    A file only one side touched merges cleanly in Git and is left alone. When
    both sides changed the same entry differently, the newer ``updated_at``
    wins (local on a tie); an entry deleted on one side and edited on the
    other survives with the edit, since dropping a user's fresh change is the
    worse loss. The winner is written to both sides.
    """
    names: set[str] = set()
    for root in (base, local, remote):
        directory = root / SCHEDULE_DIRNAME
        if directory.is_dir():
            names.update(path.name for path in directory.glob("s_*.json"))
    for name in sorted(names):
        before, ours, theirs = (
            _read_bytes(root / SCHEDULE_DIRNAME / name) for root in (base, local, remote)
        )
        if ours == theirs or theirs == before or ours == before:
            # One side untouched: Git applies the other side's change cleanly.
            continue
        if ours is None or theirs is None:
            # Deleted on one side, changed on the other: keep the change.
            survivor = ours if ours is not None else theirs
        else:
            survivor = ours if _updated_at(ours) >= _updated_at(theirs) else theirs
        assert survivor is not None
        for root in (local, remote):
            target = root / SCHEDULE_DIRNAME / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(survivor)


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
    return float(value) if isinstance(value, (int, float)) else 0.0


# ---------------------------------------------------------------------------
# Derived activity (never persisted)
# ---------------------------------------------------------------------------


#: Node states the timeline reads as "a human is needed now".
WAITING_STATES = frozenset({"waiting", "awaiting_human_input"})
RUNNING_STATES = frozenset({"running", "queued"})


@dataclass
class DayCell:
    done: int = 0
    #: Every step that finished that day, not a sample: the day panel lists
    #: them all and loads one node's detail on demand.
    samples: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class RowActivity:
    days: dict[str, DayCell] = field(default_factory=dict)
    waiting: list[dict[str, Any]] = field(default_factory=list)
    running: int = 0
    last_activity_at: float | None = None


#: A day with more finished steps than this is pathological; the cap keeps one
#: corrupt node history from bloating every timeline read.
MAX_SAMPLES_PER_DAY = 200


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


def _label(payload: dict[str, Any]) -> str:
    for key in ("summary", "prompt", "prompt_draft"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            text = " ".join(value.split())
            return text if len(text) <= 120 else text[:119] + "…"
    return ""


def accumulate(
    rows: dict[str, RowActivity],
    payload: dict[str, Any],
    *,
    lane_key: str | None,
    start: str,
    end: str,
    tz_offset_minutes: int,
) -> None:
    """Fold one node record into its project row and (optionally) lane row.

    ``rows`` is keyed ``""`` for the project row and the lane id for lanes.
    Only work the timeline draws is counted: a ``kind="op"`` node is Git
    bookkeeping (commit, pull --rebase) rather than a step, and a failed node
    is left out entirely — the timeline shows what got done, not the noise
    around it. A task that was fixed by a rerun therefore reads as one
    finished step, and nothing else.
    """
    if payload.get("kind") == "op":
        return
    state = payload.get("state")
    if not isinstance(state, str) or state == "virtual":
        return
    targets = [rows.setdefault("", RowActivity())]
    if lane_key:
        targets.append(rows.setdefault(lane_key, RowActivity()))
    stamp = _stamp(payload)
    for row in targets:
        if stamp is not None and (row.last_activity_at is None or stamp > row.last_activity_at):
            row.last_activity_at = stamp
        if state in WAITING_STATES:
            row.waiting.append({
                "node_id": payload.get("id"),
                "label": _label(payload),
                "planspace_id": payload.get("planspace_id"),
                "state": state,
            })
        elif state in RUNNING_STATES:
            row.running += 1
    finished = payload.get("finished_at")
    if state != "done" or not isinstance(finished, (int, float)):
        return
    day = local_day(float(finished), tz_offset_minutes)
    if day < start or day > end:
        return
    for row in targets:
        cell = row.days.setdefault(day, DayCell())
        cell.done += 1
        if len(cell.samples) < MAX_SAMPLES_PER_DAY:
            cell.samples.append({
                "node_id": payload.get("id"),
                "label": _label(payload),
                "state": state,
                "planspace_id": payload.get("planspace_id"),
            })


#: Execution states of a dispatched todo, worst first. The todo shows the
#: worst of its dispatched steps.
DISPATCH_SEVERITY = ("missing", "error", "waiting", "running", "queued", "pending", "cancelled", "done")


def dispatch_state(states: Iterable[str]) -> str | None:
    """Collapse dispatched node states into one todo state.

    ``pending`` is a virtual that has not started; ``missing`` a node that is
    gone (deleted, or not synced to this device yet).
    """
    mapped: list[str] = []
    for state in states:
        if state in WAITING_STATES:
            mapped.append("waiting")
        elif state == "virtual":
            mapped.append("pending")
        elif state in DISPATCH_SEVERITY:
            mapped.append(state)
        else:
            mapped.append("missing")
    if not mapped:
        return None
    return min(mapped, key=DISPATCH_SEVERITY.index)


def day_range(start: str, end: str) -> tuple[str, str]:
    first, last = date.fromisoformat(_check_date(start) or ""), date.fromisoformat(_check_date(end) or "")
    if last < first:
        raise ValueError("range must not end before it starts")
    if (last - first).days > MAX_RANGE_DAYS:
        raise ValueError(f"range must be at most {MAX_RANGE_DAYS} days")
    return first.isoformat(), last.isoformat()


def now() -> float:
    return time.time()


# ---------------------------------------------------------------------------
# Node fact cache
# ---------------------------------------------------------------------------


_FACT_KEYS = (
    "id", "kind", "state", "planspace_id", "summary", "prompt", "prompt_draft",
    "created_at", "started_at", "finished_at", "proposed_by",
)


class TimelineNodeIndex:
    """Raw node fields across projects, re-parsing only changed files.

    The same trade as ``ActiveNodesIndex``: building ``Node`` models for every
    record on every timeline read is what this avoids. Only the handful of
    fields the timeline draws are kept — ``kind`` included, so Git ops can be
    recognised without loading the whole record.
    """

    def __init__(self) -> None:
        self._cache: dict[str, dict[str, tuple[int, int, dict[str, Any]]]] = {}

    def retain_projects(self, project_ids: set[str]) -> None:
        for known in list(self._cache):
            if known not in project_ids:
                self._cache.pop(known, None)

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
