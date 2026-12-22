"""Wire-neutral models for the meeting workspace port."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

NodeKindName = Literal["agent", "op", "verifier"]
CategoryName = Literal["planning", "regular", "review"]
NodeStateName = Literal[
    "virtual",
    "queued",
    "running",
    "waiting",
    "awaiting_human_input",
    "done",
    "error",
    "cancelled",
]
GateSubtypeName = Literal["permission", "ask_user"]

PROMOTE_CODES = frozenset({
    "already_promoted",
    "dependencies_not_terminal",
    "git_unavailable",
    "node_not_virtual",
    "preview_write_failed",
    "project_unavailable",
    "prompt_required",
    "resume_session_unavailable",
    "resume_source_missing",
    "resume_source_not_terminal",
    "virtual_not_found",
    "virtual_obsolete",
})


class ProjectInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: str
    name: str
    archived: bool = False
    lane_count: int = 0


class LaneInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    lane_id: str
    title: str
    mode: Literal["manual", "auto"]
    archived: bool = False


class NodeView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    node_id: str
    lane_id: str
    kind: NodeKindName = "agent"
    category: CategoryName | None = "regular"
    state: NodeStateName = "virtual"
    label: str = ""
    prompt_draft: str | None = None
    motivation: str = ""
    scheduled_deps: list[str] = Field(default_factory=list)
    proposed_by: str | None = None
    obsolete_reason: str | None = None


class GateView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    gate_id: str
    node_id: str
    subtype: GateSubtypeName
    tool_name: str = ""
    summary: str = ""


class PromoteOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ok: bool
    node: NodeView | None = None
    code: str | None = None
    message: str = ""


class ParticipantInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    speaker_id: str
    speaker_name: str
    role: Literal["user", "agent", "guest"] = "user"
    language: Literal["zh", "en", "ja"] = "zh"
