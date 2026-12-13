"""Domain models — Project, Node, HumanGate, and state enums.

Schema matches PHILOSOPHY §6. The
ontology is two-axis: ``kind`` distinguishes agent, op, and verifier;
``category`` (orthogonal, applies to agent/verifier) distinguishes
planning, regular, and review semantics. Agentic and human reviews are
agents; programmatic reviews are verifiers. ``HumanGate`` is preserved
for inline gates (permission / ask_user) only.
"""

from __future__ import annotations

import time
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any, Literal
from uuid import uuid4

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    StrictInt,
    computed_field,
    field_validator,
    model_validator,
)

from .model_catalog import (
    default_model_preset_id,
    normalize_model_preset_id,
    provider_for_model_preset,
)
from .project_icons import ProjectIcon, default_project_icon


def _new_id() -> str:
    return uuid4().hex[:12]


def _now() -> float:
    return time.time()


class NodeKind(StrEnum):
    AGENT = "agent"
    OP = "op"
    VERIFIER = "verifier"


class NodeState(StrEnum):
    VIRTUAL = "virtual"
    QUEUED = "queued"
    RUNNING = "running"
    WAITING = "waiting"
    AWAITING_HUMAN_INPUT = "awaiting_human_input"
    DONE = "done"
    ERROR = "error"
    CANCELLED = "cancelled"


class Category(StrEnum):
    PLANNING = "planning"
    REGULAR = "regular"
    REVIEW = "review"


class ReviewSubtype(StrEnum):
    AGENTIC_REVIEW = "agentic_review"
    HUMAN_INTERACT_REVIEW = "human_interact_review"
    PROGRAMMATIC_REVIEW = "programmatic_review"
    CODE_REVIEW = "code_review"


class ReviewTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["uncommitted"] = "uncommitted"


class PlanspaceMode(StrEnum):
    AUTO = "auto"
    MANUAL = "manual"


class ArtifactMode(StrEnum):
    DEFAULT = "default"
    MARKDOWN = "markdown"
    HTML = "html"
    SVG = "svg"
    CUSTOM = "custom"


class ProjectPersistenceMode(StrEnum):
    DURABLE = "durable"
    EPHEMERAL = "ephemeral"
    REMOTE = "remote"


class RemoteProjectIdentity(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_id: str = Field(min_length=1, pattern=r"^[A-Za-z0-9._-]+$")
    root_path: str = Field(min_length=1)
    root_commit: str | None = Field(default=None, pattern=r"^[0-9a-f]{40,64}$")

    @field_validator("root_path")
    @classmethod
    def _validate_remote_root_path(cls, value: str) -> str:
        if not value.startswith("/") or "\n" in value or "\r" in value:
            raise ValueError("remote root_path must be an absolute POSIX path")
        return value


class RemoteAccessConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ssh_target: str = Field(min_length=1, pattern=r"^[A-Za-z0-9._@:-]+$")
    connect_via: str | None = Field(
        default=None, pattern=r"^[A-Za-z0-9._@:-]+$"
    )
    codex_remote_experimental: bool = False
    codex_path: str = "codex"
    sandbox: Literal["workspaceWrite", "externalSandbox"] = "workspaceWrite"

    @field_validator("ssh_target", "connect_via", "codex_path")
    @classmethod
    def _validate_access_argument(cls, value: str | None) -> str | None:
        if value is not None and (
            not value.strip() or value.startswith("-")
            or any(c in value for c in "\x00\r\n")
        ):
            raise ValueError("远端连接参数无效")
        return value


class RemoteProjectBinding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    remote: RemoteAccessConfig
    projection_path: str = Field(min_length=1)
    projection_hashes: dict[str, str] = Field(default_factory=dict)
    projection_synced_at: float | None = None

    @field_validator("projection_path")
    @classmethod
    def _validate_projection_path(cls, value: str) -> str:
        if not Path(value).is_absolute():
            raise ValueError("projection_path must be absolute")
        return value


TERMINAL_NODE_STATES: frozenset[NodeState] = frozenset({
    NodeState.DONE,
    NodeState.ERROR,
    NodeState.CANCELLED,
})


UNBOUND_ROOT_PATH = "/nonexistent/miniclaw2-unbound"


# Agents launched without the ordinary framework context, category, preview,
# or dependency injection. Explicit artifact intent may add its deliverable
# contract. Named here so the runner, the API, and the tests share one spelling.
COLD_START_AGENT_OP_KIND = "cold_start"

# Whitelist of ``agent_op_kind`` values. Kept here as a plain set rather
# than a StrEnum so a new variant can be added without a schema migration.
KNOWN_AGENT_OP_KINDS: frozenset[str] = frozenset({
    "principle_edit",
    "library_edit",
    COLD_START_AGENT_OP_KIND,
})

# Op kinds that author user-wide library entries. Their launch block replaces
# the ordinary one, which only composes for regular agents — a review or
# planning category would stack two mutually exclusive briefs onto one turn.
AUTHORING_AGENT_OP_KINDS: frozenset[str] = frozenset({
    "principle_edit",
    "library_edit",
})


def normalize_planspace_mode(value: str | None) -> PlanspaceMode:
    """Return a ``PlanspaceMode`` from a string; ``None`` → ``MANUAL``."""
    if value is None:
        return PlanspaceMode.MANUAL
    if not isinstance(value, str):
        raise ValueError(f"unknown planspace mode: {value!r}")
    try:
        return PlanspaceMode(value.lower())
    except ValueError as exc:
        raise ValueError(f"unknown planspace mode: {value!r}") from exc


class GateKind(StrEnum):
    INLINE = "inline"


class GateSubtype(StrEnum):
    PERMISSION = "permission"
    ASK_USER = "ask_user"


class GateState(StrEnum):
    PENDING = "pending"
    RESOLVED = "resolved"


class ReviewBrief(BaseModel):
    check_what: str
    expected: str
    abnormal: str


class TokenUsage(BaseModel):
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    cumulative_output_tokens: int | None = None
    cumulative_cache_creation_tokens: int | None = None


class ArtifactRef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    bytes: int
    mtime: float
    sha256: str
    status: Literal["published", "dropped"]
    reason: str | None = None


class NodePosition(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)

    x: float
    y: float
    space: str = Field(pattern=r"^(canvas|planspace:.+)$")


class NodeLayout(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    schema_version: StrictInt = Field(ge=1, le=1)
    nodes: dict[str, NodePosition]


GitNodeId = Annotated[str, Field(pattern=r"^commit:([0-9a-f]{7,64}|ghost)$")]


class GitPosition(NodePosition):
    space: Literal["canvas"]


class GitLayout(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    schema_version: StrictInt = Field(ge=1, le=1)
    nodes: dict[GitNodeId, GitPosition]


LaneNodeId = Annotated[str, Field(pattern=r"^planspace:.+$")]


class LanePosition(NodePosition):
    space: Literal["canvas"]


class LaneLayout(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    schema_version: StrictInt = Field(ge=1, le=1)
    nodes: dict[LaneNodeId, LanePosition]


ContextNodeId = Annotated[str, Field(pattern=r"^ctx:.+::.+::.+$")]


class ContextLayout(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    schema_version: StrictInt = Field(ge=1, le=1)
    nodes: dict[ContextNodeId, NodePosition]
    # Library entries (``principles.<slug>`` / ``skills.<slug>``) the user
    # dropped onto the canvas without binding them to a node. They render as
    # cards so the canvas can hold a library entry before there is any draft
    # to attach it to; the card's own wire is what eventually binds it.
    pinned: list[str] = Field(default_factory=list)


class Project(BaseModel):
    model_config = ConfigDict(extra="forbid")
    _model_catalog_root: Path | None = PrivateAttr(default=None)

    id: str = Field(default_factory=_new_id)
    root_path: str
    machine_id: str = ""
    machine_label: str = ""
    name: str = ""
    model_preset_id: str = Field(default_factory=default_model_preset_id)
    concurrency: StrictInt = Field(default=1, ge=1)
    preferred_language: str | None = None
    project_context_binding_id: str | None = None
    settings_override: dict[str, Any] = Field(default_factory=dict)
    persistence_mode: ProjectPersistenceMode = ProjectPersistenceMode.DURABLE
    remote: RemoteProjectIdentity | None = None
    temporary: bool = False
    template_id: str | None = None
    tag_ids: list[str] = Field(default_factory=list)
    # Persisted records always carry an icon: v22 wrote one into every existing
    # project, storage validation refuses a record without it, and the create
    # endpoint requires the user to choose one. The default only serves
    # in-process construction (template runs and tests).
    icon: ProjectIcon = Field(default_factory=default_project_icon)
    created_at: float = Field(default_factory=_now)
    archived_at: float | None = None
    node_positions: dict[str, NodePosition] = Field(default_factory=dict)
    planspace_view: dict[str, dict[str, bool]] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _upgrade_legacy_persistence_mode(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        upgraded = dict(value)
        if "persistence_mode" not in upgraded:
            upgraded["persistence_mode"] = (
                ProjectPersistenceMode.EPHEMERAL
                if upgraded.get("temporary") is True
                else ProjectPersistenceMode.DURABLE
            )
        elif "temporary" not in upgraded:
            upgraded["temporary"] = (
                upgraded["persistence_mode"]
                == ProjectPersistenceMode.EPHEMERAL
            )
        return upgraded

    @model_validator(mode="after")
    def _check_project_model_preset(self) -> "Project":
        preset_id = self.model_preset_id.strip()
        if not preset_id:
            raise ValueError("model_preset_id is required")
        object.__setattr__(self, "model_preset_id", preset_id)
        if self.temporary != (
            self.persistence_mode is ProjectPersistenceMode.EPHEMERAL
        ):
            raise ValueError(
                "temporary must be true exactly when persistence_mode is ephemeral"
            )
        if (self.persistence_mode is ProjectPersistenceMode.REMOTE) != (
            self.remote is not None
        ):
            raise ValueError(
                "remote identity must be set exactly when persistence_mode is remote"
            )
        return self

    def bind_model_catalog(self, store_root: Path) -> "Project":
        self._model_catalog_root = store_root
        normalize_model_preset_id(self.model_preset_id, store_root=store_root)
        return self

    @property
    def model_catalog_root(self) -> Path | None:
        return self._model_catalog_root

    @property
    def is_bound(self) -> bool:
        return self.root_path != UNBOUND_ROOT_PATH

    @computed_field
    @property
    def provider(self) -> str:
        return provider_for_model_preset(
            self.model_preset_id, store_root=self._model_catalog_root
        )


class Node(BaseModel):
    model_config = ConfigDict(extra="forbid")
    _model_catalog_root: Path | None = PrivateAttr(default=None)
    _owner_host_id: str = PrivateAttr(default="")

    id: str = Field(default_factory=_new_id)
    project_id: str
    kind: NodeKind = NodeKind.AGENT
    op_kind: str | None = None
    # Marks agent-node variants that need special launch handling (e.g.
    # ``"principle_edit"`` for the agent that authors principles). Kept
    # as ``str | None`` — see ``KNOWN_AGENT_OP_KINDS`` for the whitelist.
    agent_op_kind: str | None = None
    state: NodeState = NodeState.QUEUED
    rev: int = Field(default=0, ge=0)
    parent_node_id: str | None = None
    planspace_id: str | None = None
    context_bundle_id: str | None = None
    context_bundle_path: str | None = None
    model_preset_id: str | None = None
    provider_session_id: str | None = None
    provider_turn_id: str | None = None
    origin_machine_id: str = ""
    template_instance_id: str | None = None
    # Read-only compatibility for nodes persisted by the retired embedded
    # template editor. New code does not populate or interpret these fields.
    template_source_node_id: str | None = None
    template_source_model_preset_id: str | None = None
    template_source_motivation: str | None = None
    commit_before: str | None = None
    commit_after: str | None = None
    prompt: str = ""
    # Category axis (orthogonal to kind). Required for AGENT; must be
    # None for OP. Defaulted to REGULAR for AGENT in the after-validator.
    category: Category | None = None
    subtype: ReviewSubtype | None = None
    brief: ReviewBrief | None = None
    review_target: ReviewTarget | None = None
    # Virtual-node-only fields. ``prompt_draft`` becomes ``prompt`` at
    # promotion; ``scheduled_deps`` are node ids that must reach a
    # terminal state before this virtual is eligible to promote.
    prompt_draft: str | None = None
    scheduled_deps: list[str] = Field(default_factory=list)
    # Virtual-only intent promoted into the corresponding launch settings.
    pending_extra_principles: list[str] = Field(default_factory=list)
    pending_extra_skills: list[dict[str, Any]] = Field(default_factory=list)
    # Draft-time intent: inject the ask-user encouragement block at launch.
    qa_mode: bool = False
    # Framework-side observation: publish the worktree delta for this run.
    diff_review: bool = False
    # Draft-time intent: what shape of deliverable this node must publish.
    # Unlike pending_extra_*, these are read directly off the node at launch
    # and therefore survive promotion untouched.
    artifact_mode: ArtifactMode = ArtifactMode.DEFAULT
    artifact_spec: str = ""
    resume_from_node_id: str | None = None
    verify_script_ref: str | None = None
    proposed_by: str | None = None
    obsolete_reason: str | None = None
    summary: str | None = None
    error: str | None = None
    usage: TokenUsage | None = None
    artifacts: list[ArtifactRef] = Field(default_factory=list)
    system_context_snapshot: str = ""
    # Exact per-node instructions prepared for the provider system prompt.
    # This is kept separate from ContextSpace's system text for auditing;
    # providers place it before that context when composing the prompt.
    launch_instructions_snapshot: str = ""
    settings_snapshot: dict[str, Any] = Field(default_factory=dict)
    created_at: float = Field(default_factory=_now)
    started_at: float | None = None
    finished_at: float | None = None

    @model_validator(mode="after")
    def _check_invariants(self) -> "Node":
        artifact_names = [artifact.name for artifact in self.artifacts]
        if len(artifact_names) != len(set(artifact_names)):
            raise ValueError("artifact names must be unique per node")
        if self.kind is not NodeKind.AGENT:
            if self.agent_op_kind is not None:
                raise ValueError(
                    "agent_op_kind is only valid on agent nodes"
                )
            if self.pending_extra_principles:
                raise ValueError(
                    "pending_extra_principles is only valid on agent nodes"
                )
            if self.pending_extra_skills:
                raise ValueError(
                    "pending_extra_skills is only valid on agent nodes"
                )
            if self.qa_mode:
                raise ValueError("qa_mode is only valid on agent nodes")
            if self.diff_review:
                raise ValueError("diff_review is only valid on agent nodes")
            if self.artifact_mode is not ArtifactMode.DEFAULT:
                raise ValueError(
                    "artifact_mode is only valid on agent nodes"
                )
            if self.artifact_spec:
                raise ValueError(
                    "artifact_spec is only valid on agent nodes"
                )
        if (
            self.agent_op_kind is not None
            and self.agent_op_kind not in KNOWN_AGENT_OP_KINDS
        ):
            raise ValueError(
                f"unknown agent_op_kind: {self.agent_op_kind!r}"
            )
        if (
            self.agent_op_kind in AUTHORING_AGENT_OP_KINDS
            and self.category is not None
            and self.category is not Category.REGULAR
        ):
            raise ValueError(
                f"{self.agent_op_kind} requires category=regular"
            )
        if self.agent_op_kind == COLD_START_AGENT_OP_KIND:
            # Every field rejected here is a channel through which the
            # framework would put text in front of the agent. The point of a
            # cold start is that none of them do.
            if self.category is not None and self.category is not Category.REGULAR:
                raise ValueError(
                    f"{COLD_START_AGENT_OP_KIND} requires category=regular"
                )
            if self.scheduled_deps:
                raise ValueError(
                    f"{COLD_START_AGENT_OP_KIND} nodes must not carry "
                    "scheduled_deps: the dependency block injects upstream "
                    "conclusions; use parent_node_id for ordering"
                )
            if self.resume_from_node_id is not None:
                raise ValueError(
                    f"{COLD_START_AGENT_OP_KIND} nodes must not resume a "
                    "prior session"
                )
            if self.pending_extra_principles:
                raise ValueError(
                    f"pending_extra_principles is not available on "
                    f"{COLD_START_AGENT_OP_KIND} nodes"
                )
            if self.qa_mode:
                # Not because the ask-user tool is absent — it is present on
                # both providers — but because the Q/A block is itself a layer
                # of injected prompt.
                raise ValueError(
                    f"qa_mode is not available on "
                    f"{COLD_START_AGENT_OP_KIND} nodes"
                )
        if self.qa_mode and self.category is Category.REVIEW:
            raise ValueError("qa_mode is not available on review nodes")
        if self.diff_review and self.category is Category.REVIEW:
            raise ValueError("diff_review is not available on review nodes")
        if self.artifact_mode is ArtifactMode.CUSTOM:
            if not self.artifact_spec.strip():
                raise ValueError(
                    "artifact_mode=custom requires a non-empty artifact_spec"
                )
        elif self.artifact_spec:
            raise ValueError(
                "artifact_spec is only valid when artifact_mode=custom"
            )
        if self.artifact_mode is not ArtifactMode.DEFAULT:
            if self.category is Category.REVIEW:
                raise ValueError(
                    "artifact_mode is not available on review nodes"
                )
            if self.agent_op_kind in AUTHORING_AGENT_OP_KINDS:
                raise ValueError(
                    f"artifact_mode is not available on {self.agent_op_kind} nodes"
                )
        if self.kind is NodeKind.OP:
            if self.category is not None:
                raise ValueError("op nodes must not carry a category")
            if (
                self.subtype is not None
                or self.brief is not None
                or self.review_target is not None
            ):
                raise ValueError("op nodes must not carry review fields")
            if self.verify_script_ref is not None:
                raise ValueError("op nodes must not carry verify_script_ref")
        elif self.kind is NodeKind.VERIFIER:
            if self.category is not Category.REVIEW:
                raise ValueError("verifier nodes must be category=review")
            if self.subtype is not ReviewSubtype.PROGRAMMATIC_REVIEW:
                raise ValueError(
                    "verifier nodes require subtype=programmatic_review"
                )
            if self.brief is None:
                raise ValueError("verifier nodes require a brief")
            if self.review_target is not None:
                raise ValueError(
                    "review_target is only valid on code_review nodes"
                )
            if self.prompt or self.prompt_draft:
                raise ValueError("verifier nodes must not carry prompt text")
            if not self.verify_script_ref:
                raise ValueError("verifier nodes require verify_script_ref")
        else:
            if self.model_preset_id is None or not self.model_preset_id.strip():
                raise ValueError("agent nodes require model_preset_id")
            preset_id = self.model_preset_id.strip()
            object.__setattr__(self, "model_preset_id", preset_id)
            # AGENT — category required, default to REGULAR
            if self.category is None:
                object.__setattr__(self, "category", Category.REGULAR)
            if self.category is Category.REGULAR:
                if self.subtype is not None:
                    raise ValueError("regular agents must not carry a subtype")
                if self.brief is not None:
                    raise ValueError("regular agents must not carry a brief")
                if self.review_target is not None:
                    raise ValueError(
                        "review_target is only valid on code_review nodes"
                    )
            elif self.category is Category.REVIEW:
                if self.subtype is None:
                    raise ValueError("review agents require a subtype")
                if self.subtype is ReviewSubtype.PROGRAMMATIC_REVIEW:
                    raise ValueError("programmatic_review requires kind=verifier")
                if (
                    self.subtype is not ReviewSubtype.CODE_REVIEW
                    and self.brief is None
                ):
                    raise ValueError("review agents require a brief")
                if self.subtype is ReviewSubtype.CODE_REVIEW:
                    if self.review_target is None:
                        object.__setattr__(self, "review_target", ReviewTarget())
                elif self.review_target is not None:
                    raise ValueError(
                        "review_target is only valid on code_review nodes"
                    )
            elif self.review_target is not None:
                raise ValueError("review_target is only valid on code_review nodes")
            if self.verify_script_ref is not None:
                raise ValueError("agent nodes must not carry verify_script_ref")
        if self.state is NodeState.VIRTUAL:
            if self.started_at is not None or self.finished_at is not None:
                raise ValueError("virtual nodes must not carry started_at/finished_at")
        return self

    def bind_owner_host(self, machine_id: str) -> "Node":
        self._owner_host_id = machine_id
        return self

    @computed_field
    @property
    def owner_host_id(self) -> str:
        return self._owner_host_id

    def bind_model_catalog(self, store_root: Path) -> "Node":
        self._model_catalog_root = store_root
        if self.model_preset_id is not None:
            normalize_model_preset_id(
                self.model_preset_id, store_root=store_root
            )
        return self

    @property
    def model_catalog_root(self) -> Path | None:
        return self._model_catalog_root

    @computed_field
    @property
    def provider(self) -> str | None:
        if self.model_preset_id is None:
            return None
        return provider_for_model_preset(
            self.model_preset_id, store_root=self._model_catalog_root
        )


class HumanGate(BaseModel):
    id: str = Field(default_factory=_new_id)
    node_id: str
    kind: GateKind = GateKind.INLINE
    subtype: GateSubtype
    tool_name: str
    tool_input: dict[str, Any] = Field(default_factory=dict)
    suggestions: list[Any] = Field(default_factory=list)
    state: GateState = GateState.PENDING
    response: dict[str, Any] | None = None
    created_at: float = Field(default_factory=_now)
    resolved_at: float | None = None
