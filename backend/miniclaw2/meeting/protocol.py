"""Wire protocol for the meeting session (OpenSkydive protocol v1 shape).

One WebSocket per session. Text frames are JSON envelopes
``{type, id, session, ts, data}`` validated against the typed models below;
binary frames carry media with a 13-byte big-endian header
``>BdI`` (``kind:uint8, ts:float64, seq:uint32``) followed by the payload:

- kind 1: ``screen_frame`` (JPEG, client -> brain)
- kind 2: ``audio_in`` (PCM16 little-endian, mono, 24 kHz, client -> brain)
- kind 3: ``voice_out`` (PCM16 little-endian, mono, 24 kHz, brain -> client)

Client input supports both modalities for both roles: ``input.text.append``
and the binary audio lane ended by ``input.audio.end``. Every turn produces
real-time ``live.transcript`` records.
"""

from __future__ import annotations

import math
import struct
from typing import Annotated, Any, Literal, Union

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from .config import Language

MEDIA_HEADER = struct.Struct(">BdI")
MEDIA_SCREEN_FRAME = 1
MEDIA_AUDIO_IN = 2
MEDIA_VOICE_OUT = 3
MEDIA_KINDS = frozenset({
    MEDIA_SCREEN_FRAME,
    MEDIA_AUDIO_IN,
    MEDIA_VOICE_OUT,
})
AUDIO_RATE = 24000

Modality = Literal["text", "voice"]
Role = Literal["user", "agent"]


class ProtocolError(ValueError):
    """A frame (text envelope or binary media) is malformed."""


# --------------------------------------------------------------- media ---


def encode_media(kind: int, ts: float, seq: int, payload: bytes) -> bytes:
    if kind not in MEDIA_KINDS:
        raise ProtocolError(f"unknown media kind: {kind!r}")
    if not math.isfinite(ts) or ts < 0:
        raise ProtocolError("invalid media timestamp")
    if seq < 0 or seq > 0xFFFFFFFF:
        raise ProtocolError("invalid media sequence")
    return MEDIA_HEADER.pack(kind, float(ts), int(seq)) + payload


def decode_media(frame: bytes) -> tuple[int, float, int, bytes]:
    if len(frame) < MEDIA_HEADER.size:
        raise ProtocolError("media frame is shorter than its header")
    kind, ts, seq = MEDIA_HEADER.unpack_from(frame)
    if kind not in MEDIA_KINDS:
        raise ProtocolError(f"unknown media kind: {kind!r}")
    if not math.isfinite(ts) or ts < 0:
        raise ProtocolError("invalid media timestamp")
    return kind, float(ts), int(seq), bytes(frame[MEDIA_HEADER.size:])


def pcm_valid(payload: bytes) -> bool:
    """PCM16 mono is whole 16-bit samples."""
    return len(payload) % 2 == 0


# ------------------------------------------------------------- messages ---


class _Message(BaseModel):
    model_config = ConfigDict(extra="forbid")


# --- client -> server ---


class SessionCreateMessage(_Message):
    """Opens the session; carries the client's initial choices.

    Carrying the initial STT, model preset, effort and language here (rather
    than in a follow-up ``meeting.config_update``) lets the server build the
    requested brain and prepare only the speech model the user selected,
    never the defaults first.
    """

    type: Literal["session.create"] = "session.create"
    client: str = Field(default="", max_length=128)
    capabilities: list[str] = Field(default_factory=list)
    stt: str | None = Field(default=None, max_length=128)
    model_preset_id: str | None = Field(default=None, max_length=128)
    effort: Literal["fast", "standard", "deep"] | None = None
    language: Language | None = None


class InputTextAppendMessage(_Message):
    """Typed text input for the user (default) or the agent side."""

    type: Literal["input.text.append"] = "input.text.append"
    text: str
    role: Role = "user"
    replay: bool = False


class InputAudioEndMessage(_Message):
    """End of a push-to-talk recording: transcribe the buffered audio.

    ``utterance_id`` is an optional client-chosen id echoed on the resulting
    transcript/error events so the UI can attach them to its voice bubble.
    """

    type: Literal["input.audio.end"] = "input.audio.end"
    role: Role = "user"
    utterance_id: str = Field(default="", max_length=128)


class LaneFocusMessage(_Message):
    type: Literal["lane.focus"] = "lane.focus"
    lane_id: str
    selected_node_ids: list[str] = Field(default_factory=list)
    viewport: dict[str, float] = Field(default_factory=dict)


class MeetingConfigUpdateMessage(_Message):
    type: Literal["meeting.config_update"] = "meeting.config_update"
    effort: Literal["fast", "standard", "deep"] | None = None
    model_preset_id: str | None = None
    language: Language | None = None
    stt: str | None = None
    tts: str | None = None


class DraftPromoteMessage(_Message):
    """A promote click from the meeting panel (an explicit confirmation)."""

    type: Literal["draft.promote"] = "draft.promote"
    node_id: str


class MeetingControlMessage(_Message):
    type: Literal["meeting.control"] = "meeting.control"
    action: Literal[
        "pause_agent", "resume_agent", "interrupt", "end_meeting"
    ]


ClientMessage = Annotated[
    Union[
        SessionCreateMessage,
        InputTextAppendMessage,
        InputAudioEndMessage,
        LaneFocusMessage,
        MeetingConfigUpdateMessage,
        MeetingControlMessage,
        DraftPromoteMessage,
    ],
    Field(discriminator="type"),
]

CLIENT_MESSAGE_ADAPTER: TypeAdapter[ClientMessage] = TypeAdapter(ClientMessage)


# --- server -> client ---


class SessionCreatedEvent(_Message):
    type: Literal["session.created"] = "session.created"
    session: str
    brain: str = "miniclaw2-meeting/0.1"
    project_id: str
    meeting_id: str
    language: Language = "zh"
    voice_local: bool = False
    provider: str | None = None


class LiveStateEvent(_Message):
    type: Literal["live.state"] = "live.state"
    on: bool
    provider: str | None = None
    audio_rate: int = AUDIO_RATE
    language: Language = "zh"
    error: str | None = None


class LiveActivityEvent(_Message):
    type: Literal["live.activity"] = "live.activity"
    who: Role
    active: bool
    interrupted: bool = False


class LiveTranscriptEvent(_Message):
    """A real-time transcript record for a user or agent message."""

    type: Literal["live.transcript"] = "live.transcript"
    record_id: str
    role: Role
    modality: Modality
    text: str
    final: bool = False
    ts: float
    language: Language = "zh"
    utterance_id: str = ""
    # Voice recordings: transcription state, kept even when it fails.
    status: Literal["transcribing", "done", "error"] | None = None
    error: str = ""
    audio: str = ""
    duration_ms: int = 0
    interrupted: bool = False
    #: Which client the record came from; ``wecom`` marks a WeCom relay input.
    source: Literal["web", "wecom"] = "web"


class SayEvent(_Message):
    """Asks the client to voice ``text`` itself.

    Sent only when the server produced no ``voice_out`` audio for the reply
    (``tts="off"`` or a failed synthesis), so each reply has one playback path.
    """

    type: Literal["say"] = "say"
    text: str


class ErrorEvent(_Message):
    type: Literal["error"] = "error"
    code: str
    message: str
    utterance_id: str = ""


class TaskProgressEvent(_Message):
    type: Literal["task.progress"] = "task.progress"
    task_id: str
    status: Literal["queued", "running", "done", "error", "cancelled"]
    label: str = ""
    agent_provider: str | None = None


class LaneContextEvent(_Message):
    type: Literal["lane.context"] = "lane.context"
    lane_id: str
    title: str
    mode: Literal["manual", "auto"]


class WorkspaceContextEvent(_Message):
    """The project/lane the meeting is currently bound to (chosen in-conversation)."""

    type: Literal["workspace.context"] = "workspace.context"
    project_id: str = ""
    project_name: str = ""
    lane_id: str = ""
    lane_title: str = ""
    lane_mode: Literal["manual", "auto"] = "manual"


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


class DraftDeletedEvent(_Message):
    type: Literal["draft.deleted"] = "draft.deleted"
    node_id: str


class PromoteResultEvent(_Message):
    type: Literal["promote.result"] = "promote.result"
    node_id: str
    ok: bool
    code: str | None = None
    message: str = ""


class MeetingActionEvent(_Message):
    """One tool call made in the meeting (agent tool or panel click).

    Persisted to the meeting history; ``mutating`` marks calls that changed
    workspace state or the meeting's project/lane, which the panel shows
    inline in the conversation.
    """

    type: Literal["meeting.action"] = "meeting.action"
    action_id: str
    ts: float
    tool: str
    source: Literal["agent", "panel"] = "agent"
    mutating: bool = True
    status: Literal["ok", "pending", "rejected", "error"] = "ok"
    summary: str = ""
    detail: str = ""
    node_id: str = ""
    label: str = ""
    code: str = ""
    message: str = ""
    project_id: str = ""
    lane_id: str = ""


class GatePendingEvent(_Message):
    type: Literal["gate.pending"] = "gate.pending"
    gate_id: str
    node_id: str
    subtype: Literal["permission", "ask_user"]
    summary: str = ""


class MeetingConfigEvent(_Message):
    type: Literal["meeting.config"] = "meeting.config"
    config: dict[str, Any] = Field(default_factory=dict)


class SpeechModelEvent(_Message):
    """Local speech model download/load progress for the meeting panel."""

    type: Literal["speech.model"] = "speech.model"
    spec: str
    state: Literal["downloading", "loading", "ready", "error"]
    progress: float = 0.0
    message: str = ""


class MeetingMinutesEvent(_Message):
    type: Literal["meeting.minutes"] = "meeting.minutes"
    topic: str = ""
    summary: str = ""
    decisions: list[str] = Field(default_factory=list)
    drafts_created: list[str] = Field(default_factory=list)
    gates_open: int = 0
    records: int = 0
    actions: int = 0
    meeting_id: str = ""
    history: bool = False


ServerEvent = Annotated[
    Union[
        SessionCreatedEvent,
        LiveStateEvent,
        LiveActivityEvent,
        LiveTranscriptEvent,
        SayEvent,
        ErrorEvent,
        TaskProgressEvent,
        LaneContextEvent,
        WorkspaceContextEvent,
        DraftCreatedEvent,
        DraftUpdatedEvent,
        DraftDeletedEvent,
        PromoteResultEvent,
        MeetingActionEvent,
        GatePendingEvent,
        MeetingConfigEvent,
        SpeechModelEvent,
        MeetingMinutesEvent,
    ],
    Field(discriminator="type"),
]

SERVER_EVENT_ADAPTER: TypeAdapter[ServerEvent] = TypeAdapter(ServerEvent)


def parse_server_event(data: object) -> ServerEvent:
    return SERVER_EVENT_ADAPTER.validate_python(data)


def parse_client_message(data: object) -> ClientMessage:
    return CLIENT_MESSAGE_ADAPTER.validate_python(data)


def parse_client_envelope(raw: str) -> ClientMessage:
    """Decode one client text frame: ``{type, data, ...}``."""
    import json

    try:
        envelope = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ProtocolError(f"invalid JSON frame: {exc}") from exc
    if not isinstance(envelope, dict):
        raise ProtocolError("envelope must be a JSON object")
    etype = envelope.get("type")
    if not isinstance(etype, str) or not etype:
        raise ProtocolError("envelope requires a type")
    data = envelope.get("data", {})
    if not isinstance(data, dict):
        raise ProtocolError("envelope data must be an object")
    payload = {"type": etype, **data}
    try:
        return parse_client_message(payload)
    except ValidationError as exc:
        raise ProtocolError(str(exc)) from exc


def encode_envelope(
    event: ServerEvent | dict[str, Any],
    *,
    session: str,
    event_id: str,
    ts: float,
) -> dict[str, Any]:
    """Wrap a validated server event in the protocol envelope."""
    if isinstance(event, BaseModel):
        payload = event.model_dump()
    else:
        payload = dict(event)
    etype = payload.pop("type")
    data: dict[str, Any] = {}
    for key, value in payload.items():
        data[key] = value
    return {
        "type": etype,
        "id": event_id,
        "session": session,
        "ts": ts,
        "data": data,
    }
