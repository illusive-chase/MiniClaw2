"""Host-local meeting history: transcripts, recordings and agent actions.

Every meeting gets its own directory ``<store>/meetings/<meeting_id>/``:

- ``meeting.json``: metadata (times, status, project/lane, model, counts)
- ``timeline.jsonl``: append-only entries. A record or action written again
  under the same id replaces the earlier line when the timeline is read, so
  a voice message can move from "transcribing" to "done" or "error" without
  rewriting the file.
- ``audio/<record_id>.wav``: every push-to-talk recording. It is written
  before transcription, so a recording whose transcription failed is kept.

The directory stays on this host: the metadata sync excludes ``meetings/``
(see ``migrations/inventory.py``) because recordings are large and private.
This module never imports the registry. The meeting process writes history
and the main app reads it.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import threading
import time
import uuid
import wave
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .records import TranscriptRecord

logger = logging.getLogger(__name__)

MEETINGS_DIRNAME = "meetings"
META_FILENAME = "meeting.json"
TIMELINE_FILENAME = "timeline.jsonl"
AUDIO_DIRNAME = "audio"

_MEETING_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_AUDIO_STEM = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
_AUDIO_NAME = re.compile(r"^[A-Za-z0-9_-]{1,80}\.wav$")

MeetingStatus = Literal["live", "ended", "disconnected"]
ActionStatus = Literal["ok", "pending", "rejected", "error"]
ActionSource = Literal["agent", "panel"]

#: Tools that change workspace state or the meeting's bound project/lane.
#: Read-only lookups are persisted too, but the panel hides them by default.
MUTATING_TOOLS = frozenset({
    "create_draft",
    "update_draft",
    "delete_draft",
    "promote_draft",
    "rerun_node",
    "stop_node",
    "resolve_gate",
    "select_project",
    "select_lane",
})

_READ_ONLY_SUMMARIES = {
    "list_projects": "查看项目列表",
    "list_lanes": "查看车道列表",
    "describe_context": "查看当前上下文",
    "inspect_nodes": "查看画布节点",
    "list_gates": "查看待处理门控",
}

_FIELD_NAMES = {
    "prompt_draft": "提示词",
    "motivation": "标题",
    "scheduled_deps": "依赖",
}

_BULKY_RESULT_KEYS = ("nodes", "projects", "lanes", "gates")
_MAX_TEXT = 4000


def valid_meeting_id(meeting_id: str) -> bool:
    return bool(_MEETING_ID.match(meeting_id or ""))


def new_action_id() -> str:
    return "a_" + uuid.uuid4().hex[:16]


# ---------------------------------------------------------------- models ---


class MeetingAction(BaseModel):
    """One tool call made during a meeting, by the agent or a panel click."""

    model_config = ConfigDict(extra="forbid")

    action_id: str
    ts: float
    tool: str
    source: ActionSource = "agent"
    mutating: bool = True
    status: ActionStatus = "ok"
    summary: str = ""
    detail: str = ""
    node_id: str = ""
    label: str = ""
    code: str = ""
    message: str = ""
    project_id: str = ""
    lane_id: str = ""
    arguments: dict[str, Any] = Field(default_factory=dict)
    result: dict[str, Any] = Field(default_factory=dict)

    def event_fields(self) -> dict[str, Any]:
        """The fields sent live over the wire (no raw arguments/result)."""
        return self.model_dump(exclude={"arguments", "result"})


class MeetingMeta(BaseModel):
    model_config = ConfigDict(extra="ignore")

    meeting_id: str
    started_at: float
    updated_at: float
    ended_at: float | None = None
    status: MeetingStatus = "live"
    title: str = ""
    project_id: str = ""
    project_name: str = ""
    lane_id: str = ""
    lane_title: str = ""
    provider: str = ""
    model_preset_id: str = ""
    stt: str = ""
    language: str = "zh"
    record_count: int = 0
    voice_count: int = 0
    voice_error_count: int = 0
    action_count: int = 0
    change_count: int = 0


# --------------------------------------------------------------- actions ---


def _short(node_id: str) -> str:
    return node_id[-8:] if node_id else ""


def _clip(text: str, limit: int = _MAX_TEXT) -> str:
    return text if len(text) <= limit else text[:limit] + "…"


def _trim(value: Any) -> Any:
    if isinstance(value, str):
        return _clip(value)
    if isinstance(value, dict):
        return {str(key): _trim(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_trim(item) for item in value[:50]]
    return value


def _trim_result(result: dict[str, Any]) -> dict[str, Any]:
    trimmed: dict[str, Any] = {}
    for key, value in result.items():
        if key in _BULKY_RESULT_KEYS and isinstance(value, list):
            trimmed[f"{key}_count"] = len(value)
            continue
        trimmed[key] = _trim(value)
    return trimmed


def _action_status(tool: str, result: dict[str, Any]) -> ActionStatus:
    raw = str(result.get("status") or "")
    if raw in {"needs_confirmation", "needs_ack"}:
        return "pending"
    if raw == "rejected":
        return "rejected"
    if raw == "error":
        return "error"
    if tool == "promote_draft" and result.get("ok") is False:
        return "rejected"
    if tool == "stop_node" and result.get("ok") is False:
        return "error"
    return "ok"


def _action_summary(
    tool: str,
    status: ActionStatus,
    arguments: dict[str, Any],
    result: dict[str, Any],
    *,
    label: str,
    node_id: str,
) -> str:
    name = f"「{label}」" if label else (f" {_short(node_id)}" if node_id else "")
    ok = status == "ok"
    if tool == "create_draft":
        if ok:
            text = f"创建草稿{name}"
            if result.get("lane_mode") == "auto":
                text += "，自动车道已开始执行"
            return text
        if status == "pending":
            return "创建草稿需要确认（自动车道建好会立刻执行）"
        return "创建草稿失败"
    if tool == "update_draft":
        if ok:
            fields = [
                _FIELD_NAMES.get(str(key), str(key))
                for key in arguments
                if key != "node_id"
            ]
            suffix = f"（{'、'.join(fields)}）" if fields else ""
            return f"修改草稿{name}{suffix}"
        return f"修改草稿{name}失败"
    if tool == "delete_draft":
        if ok:
            return f"删除草稿{name}"
        if status == "pending":
            return f"删除草稿{name}需要你确认"
        return f"删除草稿{name}失败"
    if tool == "promote_draft":
        if ok:
            return f"提升执行{name}"
        if status == "pending":
            return f"提升执行{name}需要你确认"
        if status == "rejected":
            return f"提升执行{name}未通过"
        return f"提升执行{name}失败"
    if tool == "rerun_node":
        source = str(arguments.get("node_id") or "")
        source_name = f" {_short(source)}" if source else ""
        if ok:
            return f"为节点{source_name}创建重跑草稿"
        if status == "pending":
            return f"重跑节点{source_name}需要你确认"
        return f"重跑节点{source_name}失败"
    if tool == "stop_node":
        return f"停止节点{name}" if ok else f"停止节点{name}失败"
    if tool == "resolve_gate":
        gate = str(arguments.get("gate_id") or "")
        verdict = "允许" if arguments.get("allow") else "拒绝"
        if ok:
            return f"回复门控 {_short(gate)}（{verdict}）"
        if status == "rejected":
            return "权限门控不能在会议里放行"
        return "处理门控失败"
    if tool == "select_project":
        project = result.get("project") if isinstance(result.get("project"), dict) else {}
        project_name = str(
            project.get("name") or arguments.get("project") or ""
        )
        return f"切换到项目「{project_name}」" if ok else "切换项目失败"
    if tool == "select_lane":
        lane = result.get("lane") if isinstance(result.get("lane"), dict) else {}
        lane_title = str(lane.get("title") or arguments.get("lane") or "")
        return f"切换到车道「{lane_title}」" if ok else "切换车道失败"
    base = _READ_ONLY_SUMMARIES.get(tool, tool)
    return base if ok else f"{base}失败"


def build_action(
    tool: str,
    arguments: dict[str, Any] | None,
    result: dict[str, Any] | None,
    *,
    source: ActionSource = "agent",
    ts: float | None = None,
    project_id: str = "",
    lane_id: str = "",
    known_labels: dict[str, str] | None = None,
    action_id: str | None = None,
) -> MeetingAction:
    """Describe one coordinator tool call for the timeline."""
    args = dict(arguments or {})
    res = dict(result or {}) if isinstance(result, dict) else {}
    status = _action_status(tool, res)
    node = res.get("node") if isinstance(res.get("node"), dict) else {}
    node_id = str(
        node.get("node_id")
        or res.get("created_draft_id")
        or res.get("node_id")
        or args.get("node_id")
        or ""
    )
    label = str(node.get("label") or "")
    if not label and node_id and known_labels:
        label = known_labels.get(node_id, "")
    detail = ""
    if tool in {"create_draft", "update_draft"}:
        detail = str(args.get("prompt_draft") or node.get("prompt_draft") or "")
    message = str(res.get("message") or "")
    return MeetingAction(
        action_id=action_id or new_action_id(),
        ts=time.time() if ts is None else ts,
        tool=tool,
        source=source,
        mutating=tool in MUTATING_TOOLS,
        status=status,
        summary=_action_summary(
            tool, status, args, res, label=label, node_id=node_id
        ),
        detail=_clip(detail, 1200),
        node_id=node_id,
        label=label,
        code=str(res.get("code") or ""),
        message=_clip(message, 600),
        project_id=project_id,
        lane_id=lane_id,
        arguments=_trim(args),
        result=_trim_result(res),
    )


# ---------------------------------------------------------------- files ---


def _atomic_write_text(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def _read_meta(directory: Path) -> MeetingMeta | None:
    try:
        payload = json.loads((directory / META_FILENAME).read_text(encoding="utf-8"))
        return MeetingMeta.model_validate(payload)
    except (OSError, ValueError, ValidationError):
        return None


def read_timeline(directory: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Fold ``timeline.jsonl`` into records and actions in first-seen order.

    A truncated last line (a write in progress, or a crash) is skipped.
    """
    records: dict[str, dict[str, Any]] = {}
    actions: dict[str, dict[str, Any]] = {}
    try:
        handle = (directory / TIMELINE_FILENAME).open("r", encoding="utf-8")
    except OSError:
        return [], []
    with handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if not isinstance(entry, dict):
                continue
            kind = entry.pop("kind", "")
            if kind == "record":
                key = str(entry.get("record_id") or "")
                if key:
                    records[key] = entry
            elif kind == "action":
                key = str(entry.get("action_id") or "")
                if key:
                    actions[key] = entry
    return list(records.values()), list(actions.values())


class MeetingJournal:
    """Writes one meeting's history. Write failures are logged, never raised."""

    def __init__(self, directory: Path, meta: MeetingMeta) -> None:
        self.directory = directory
        self.meta = meta
        self._lock = threading.Lock()
        self._records: dict[str, tuple[str, str | None, bool]] = {}
        self._actions: dict[str, bool] = {}
        records, actions = read_timeline(directory)
        for record in records:
            self._track_record(
                str(record.get("record_id") or ""),
                str(record.get("modality") or "text"),
                record.get("status"),
            )
        for action in actions:
            self._actions[str(action.get("action_id") or "")] = bool(
                action.get("mutating")
            )

    @property
    def audio_dir(self) -> Path:
        return self.directory / AUDIO_DIRNAME

    # --- writes ---

    def write_record(self, record: TranscriptRecord) -> None:
        with self._lock:
            self._track_record(record.record_id, record.modality, record.status)
            if (
                not self.meta.title
                and record.role == "user"
                and record.text.strip()
            ):
                self.meta.title = _clip(record.text.strip().replace("\n", " "), 60)
            self._append({"kind": "record", **record.model_dump()})
            self._save_meta()

    def write_action(self, action: MeetingAction) -> None:
        with self._lock:
            self._actions[action.action_id] = action.mutating
            self._append({"kind": "action", **action.model_dump()})
            self._save_meta()

    def save_audio(self, stem: str, pcm: bytes, rate: int) -> str:
        """Write a mono PCM16 recording as WAV; return its file name or ''."""
        if not pcm or not _AUDIO_STEM.match(stem or ""):
            return ""
        name = f"{stem}.wav"
        try:
            self.audio_dir.mkdir(parents=True, exist_ok=True)
            path = self.audio_dir / name
            tmp = path.with_name(name + ".tmp")
            with wave.open(str(tmp), "wb") as wav:
                wav.setnchannels(1)
                wav.setsampwidth(2)
                wav.setframerate(int(rate))
                wav.writeframes(pcm)
            tmp.replace(path)
        except (OSError, wave.Error):
            logger.warning("failed to save meeting recording %s", name, exc_info=True)
            return ""
        return name

    def update(self, **fields: Any) -> None:
        with self._lock:
            changed = False
            for key, value in fields.items():
                if key not in MeetingMeta.model_fields:
                    continue
                if getattr(self.meta, key) != value:
                    setattr(self.meta, key, value)
                    changed = True
            if changed:
                self._save_meta()

    def finish(self, status: MeetingStatus) -> None:
        self.update(status=status, ended_at=time.time())

    # --- internals ---

    def _track_record(self, record_id: str, modality: str, status: Any) -> None:
        if not record_id:
            return
        self._records[record_id] = (
            modality,
            status if isinstance(status, str) else None,
            True,
        )

    def _append(self, entry: dict[str, Any]) -> None:
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            line = json.dumps(entry, ensure_ascii=False, separators=(",", ":"))
            with (self.directory / TIMELINE_FILENAME).open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except (OSError, TypeError, ValueError):
            logger.warning("failed to append meeting history", exc_info=True)

    def _save_meta(self) -> None:
        records = list(self._records.values())
        self.meta.record_count = len(records)
        self.meta.voice_count = sum(1 for modality, _, _ in records if modality == "voice")
        self.meta.voice_error_count = sum(
            1 for modality, status, _ in records
            if modality == "voice" and status == "error"
        )
        self.meta.action_count = len(self._actions)
        self.meta.change_count = sum(1 for mutating in self._actions.values() if mutating)
        self.meta.updated_at = time.time()
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            _atomic_write_text(
                self.directory / META_FILENAME,
                json.dumps(self.meta.model_dump(), ensure_ascii=False, indent=2),
            )
        except OSError:
            logger.warning("failed to save meeting metadata", exc_info=True)


class MeetingHistoryStore:
    """The ``meetings/`` directory: open journals, list and load meetings."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    @classmethod
    def for_store(cls, store_root: Path) -> MeetingHistoryStore:
        return cls(Path(store_root) / MEETINGS_DIRNAME)

    def _dir(self, meeting_id: str) -> Path | None:
        if not valid_meeting_id(meeting_id):
            return None
        return self.root / meeting_id

    def open(
        self, meeting_id: str, *, started_at: float | None = None
    ) -> MeetingJournal | None:
        directory = self._dir(meeting_id)
        if directory is None:
            return None
        meta = _read_meta(directory)
        if meta is None:
            now = time.time()
            meta = MeetingMeta(
                meeting_id=meeting_id,
                started_at=started_at or now,
                updated_at=now,
            )
        else:
            meta = meta.model_copy(update={"status": "live", "ended_at": None})
        journal = MeetingJournal(directory, meta)
        with journal._lock:  # noqa: SLF001 - initial save under the same lock
            journal._save_meta()  # noqa: SLF001
        return journal

    def mark_interrupted(self) -> int:
        """Mark meetings still "live" on disk as disconnected.

        Called when a meeting process starts: it has no connections yet, so
        any meeting recorded as live was cut off by a previous process.
        """
        count = 0
        try:
            directories = [item for item in self.root.iterdir() if item.is_dir()]
        except OSError:
            return 0
        for directory in directories:
            meta = _read_meta(directory)
            if meta is None or meta.status != "live":
                continue
            meta.status = "disconnected"
            meta.ended_at = meta.ended_at or meta.updated_at
            try:
                _atomic_write_text(
                    directory / META_FILENAME,
                    json.dumps(meta.model_dump(), ensure_ascii=False, indent=2),
                )
                count += 1
            except OSError:
                logger.warning("failed to mark meeting %s interrupted", meta.meeting_id)
        return count

    def list(self, *, limit: int = 100) -> list[MeetingMeta]:
        try:
            directories = [item for item in self.root.iterdir() if item.is_dir()]
        except OSError:
            return []
        metas = [
            meta for meta in (_read_meta(item) for item in directories)
            if meta is not None and valid_meeting_id(meta.meeting_id)
        ]
        metas.sort(key=lambda meta: meta.started_at, reverse=True)
        return metas[: max(0, limit)]

    def load(self, meeting_id: str) -> dict[str, Any] | None:
        directory = self._dir(meeting_id)
        if directory is None:
            return None
        meta = _read_meta(directory)
        if meta is None:
            return None
        records, actions = read_timeline(directory)
        return {
            "meeting": meta.model_dump(),
            "records": records,
            "actions": actions,
        }

    def delete(self, meeting_id: str) -> bool:
        """Remove one meeting's directory (records, actions, recordings)."""
        directory = self._dir(meeting_id)
        if directory is None or directory.is_symlink() or not directory.is_dir():
            return False
        if _read_meta(directory) is None:
            return False
        shutil.rmtree(directory, ignore_errors=True)
        return not directory.exists()

    def audio_path(self, meeting_id: str, name: str) -> Path | None:
        directory = self._dir(meeting_id)
        if directory is None or not _AUDIO_NAME.match(name or ""):
            return None
        path = directory / AUDIO_DIRNAME / name
        if not path.is_file() or path.is_symlink():
            return None
        return path


__all__ = [
    "MEETINGS_DIRNAME",
    "MUTATING_TOOLS",
    "MeetingAction",
    "MeetingHistoryStore",
    "MeetingJournal",
    "MeetingMeta",
    "build_action",
    "read_timeline",
    "valid_meeting_id",
]
