"""Bidirectional RTVI event schema for the meeting panel.

Every message is a pydantic model with ``extra="forbid"`` so wire drift is
rejected at the boundary instead of silently dropped.
"""

from __future__ import annotations

from typing import Annotated, Literal, Union

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter


class _Message(BaseModel):
    model_config = ConfigDict(extra="forbid")


class MeetingStateEvent(_Message):
    type: Literal["meeting.state"] = "meeting.state"
    status: Literal["listening", "thinking", "speaking", "executing"]
    active_speaker: str | None = None


class TranscriptFinalEvent(_Message):
    type: Literal["transcript.final"] = "transcript.final"
    speaker_id: str
    speaker_name: str
    role: Literal["user", "agent", "guest"] = "user"
    text: str
    language: Literal["zh", "en", "ja"] = "zh"
    ts: float


class TaskProgressEvent(_Message):
    type: Literal["task.progress"] = "task.progress"
    task_id: str
    status: Literal["queued", "running", "done", "error", "cancelled"]
    label: str = ""
    execution_provider: str | None = None


class LaneContextEvent(_Message):
    type: Literal["lane.context"] = "lane.context"
    lane_id: str
    title: str
    mode: Literal["manual", "auto"]


class DraftCreatedEvent(_Message):
    type: Literal["draft.created"] = "draft.created"
    node_id: str
    label: str = ""
    prompt_excerpt: str = ""
    lane_id: str


class DraftUpdatedEvent(_Message):
    type: Literal["draft.updated"] = "draft.updated"
    node_id: str
    fields: list[str] = Field(default_factory=list)
    label: str = ""


class PromoteResultEvent(_Message):
    type: Literal["promote.result"] = "promote.result"
    node_id: str
    ok: bool
    code: str | None = None
    message: str = ""


class GatePendingEvent(_Message):
    type: Literal["gate.pending"] = "gate.pending"
    gate_id: str
    node_id: str
    subtype: Literal["permission", "ask_user"]
    summary: str = ""


class MeetingMinutesEvent(_Message):
    type: Literal["meeting.minutes"] = "meeting.minutes"
    topic: str = ""
    summary: str = ""
    decisions: list[str] = Field(default_factory=list)
    drafts_created: list[str] = Field(default_factory=list)
    gates_open: int = 0


# --- client -> server ---

class LaneFocusMessage(_Message):
    type: Literal["lane.focus"] = "lane.focus"
    lane_id: str
    selected_node_ids: list[str] = Field(default_factory=list)
    viewport: dict[str, float] = Field(default_factory=dict)


class CanvasSnapshotUploadMessage(_Message):
    type: Literal["canvas.snapshot_upload"] = "canvas.snapshot_upload"
    mime_type: str = "image/png"
    image_base64: str
    note: str = ""


class DraftPromoteMessage(_Message):
    type: Literal["draft.promote"] = "draft.promote"
    node_id: str


class GateAckMessage(_Message):
    type: Literal["gate.ack"] = "gate.ack"
    gate_id: str


class MeetingConfigUpdateMessage(_Message):
    type: Literal["meeting.config_update"] = "meeting.config_update"
    execution_provider: str | None = None
    execution_model: str | None = None
    barge_in_mode: Literal["immediate", "turn_aware", "off"] | None = None


class MeetingControlMessage(_Message):
    type: Literal["meeting.control"] = "meeting.control"
    action: Literal["pause_agent", "resume_agent", "end_meeting"]


ServerEvent = Annotated[
    Union[
        MeetingStateEvent,
        TranscriptFinalEvent,
        TaskProgressEvent,
        LaneContextEvent,
        DraftCreatedEvent,
        DraftUpdatedEvent,
        PromoteResultEvent,
        GatePendingEvent,
        MeetingMinutesEvent,
    ],
    Field(discriminator="type"),
]

ClientMessage = Annotated[
    Union[
        LaneFocusMessage,
        CanvasSnapshotUploadMessage,
        DraftPromoteMessage,
        GateAckMessage,
        MeetingConfigUpdateMessage,
        MeetingControlMessage,
    ],
    Field(discriminator="type"),
]

SERVER_EVENT_ADAPTER: TypeAdapter[ServerEvent] = TypeAdapter(ServerEvent)
CLIENT_MESSAGE_ADAPTER: TypeAdapter[ClientMessage] = TypeAdapter(ClientMessage)


def parse_server_event(data: object) -> ServerEvent:
    return SERVER_EVENT_ADAPTER.validate_python(data)


def parse_client_message(data: object) -> ClientMessage:
    return CLIENT_MESSAGE_ADAPTER.validate_python(data)
