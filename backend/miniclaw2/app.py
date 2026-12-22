"""FastAPI app: session-shaped REST + WebSocket gateway over ProjectRegistry.

A "session" id is a project id; each ``user_message`` spawns a new
agent node; resume continuation is explicit via an optional resume
source.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote
from uuid import uuid4

from anyio import CancelScope
from fastapi import FastAPI, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from .migrations.errors import MigrationError
from .migrations.catalog import CURRENT_VERSION, MINIMUM_VERSION
from pydantic import BaseModel, ConfigDict, Field, StrictInt, ValidationError, field_validator

from .active_nodes import ACTIVE_STATES, ActiveNodesIndex, collect_active_entries
from .artifacts import INLINE_TEXT_CAP, stored_artifact_path, stored_artifacts_dir
from .contextspace import (
    contextspace_root,
    delete_principle,
    describe_project_contextspace,
    get_principle,
    list_principles,
    load_context_bundle_for_node,
    load_context_bundle_sources_for_node,
    planspace_display_title,
    read_project_context,
    read_template_instances,
)
from .code_files import (
    ANALYSIS_CAP as CODE_ANALYSIS_CAP,
    CodeFileError,
    is_python_path,
    list_tree as list_code_tree,
    read_code_file,
    resolve_visible as resolve_visible_code_path,
)
from .code_index import CodeIndexService
from .code_analysis import ANALYZER_VERSION
from .context_refresh import cancel_context_task, context_refresh_status, start_context_task
from .diff_review import build_diff_artifact
from .node_search import NodeSearchIndex
from .domain import (
    TERMINAL_NODE_STATES,
    ContextNodeId,
    GitNodeId,
    GitPosition,
    LaneNodeId,
    LanePosition,
    Node,
    NodeKind,
    NodePosition,
    ProjectPersistenceMode,
    RemoteAccessConfig,
    RemoteProjectIdentity,
)
from .node_projection import node_list_projection
from .events import (
    ContextRefreshUpdated,
    InteractionResponse,
    Interrupt,
    ReplayRequest,
    UserMessage,
)
from .feishu_bridge import FeishuBridge, FeishuBridgeError
from .meeting.routes import install_meeting_routes
from .remote_answers import RemoteAnswers, RemoteAnswersError
from .wecom_bridge import WecomBridge, WecomBridgeError
from .file_manager import (
    RevealError,
    RevealUnsupportedError,
    reveal_directory,
    reveal_path,
)
from .git_state import (
    GIT_EMPTY_TREE_SHA,
    commit_graph,
    git_head,
    is_git_repo,
    node_diff,
    write_tree_snapshot,
)
from .global_config import (
    CodeReviewSettings,
    ModelPreset,
    SyncSettings,
    ToolRequestSettings,
    global_config_path,
    load_global_config,
    save_global_config,
)
from .language import normalize_preferred_language, project_preferred_language
from .model_catalog import list_model_presets
from .path_resolve import LinkBase, resolve_markdown_href
from .providers.claude_native import hook_runtime
from .providers.claude_native.hook_installer import install_hooks
from .providers.agy_hooks import install_agy_hooks
from .providers.claude_native.paths import default_data_dir
from .registry import (
    NonNativeNodeError,
    NonNativeProjectError,
    PlanspaceArchivedError,
    PlanspaceModePreconditionError,
    ProjectArchivedError,
    ProjectRegistry,
    RemoteProjectionBusyError,
)
from .remote_transport import RemoteTransportError
from .replay import LiveReplayBuffer
from .skills import (
    SkillError,
    delete_agent_skill,
    get_agent_skill,
    import_agent_skill,
    list_agent_skills,
)
from .store import StoreReadOnlyError
from .self_update import (
    UpdateChecker,
    UpdateError,
    consume_pending_exit,
)
from . import daemon as daemon_client
from .host_beacons import host_timeline, list_hosts as list_known_hosts
from .sync import SyncError
from .sync_local import SyncLocalSettings, sync_local
from .codex_env import CodexEnvConfig, codex_env_status, load_codex_env, save_codex_env
from .agy_env import AgyEnvConfig, agy_env_status, load_agy_env, save_agy_env
from .sync_overview import SyncOverview
from .tags import Tag
from .home_layout import HomeConflictError, HomeItem, HomeLayout
from .timeline import (
    EntryType,
    ScheduleConflictError,
    TimelineConflictError,
    TimelineWatch,
    TodoState,
)
from .project_icons import ProjectIcon, default_project_icon
from .templates import (
    SCHEMA_VERSION as TEMPLATE_SCHEMA_VERSION,
    SerializerError,
    Template,
    TemplateError,
    apply_user_template,
    delete_user_template,
    launch_template,
    list_templates,
    list_user_templates,
    load_template,
    load_user_template,
    rewrite_user_template,
    serialize_selection,
)
from .webauth import (
    PASSCODE_ENV,
    SESSION_COOKIE,
    PasscodeGuard,
    PasscodeLockedError,
    is_passcode_exempt,
)

logger = logging.getLogger(__name__)
#: This backend process's incarnation. A supervisor passes the id it chose so
#: it can recognize its own child; otherwise each process mints one.
BOOT_ID = os.environ.get(daemon_client.BOOT_ID_ENV) or uuid4().hex

# The reading page is not boxed into the 380px side panel the way an inline
# artifact preview is, so it can carry a longer document than the artifact
# inline cap allows. Four times INLINE_TEXT_CAP keeps the two in the same
# family while giving long design docs room to render whole.
MARKDOWN_READ_CAP = 4 * INLINE_TEXT_CAP
WORKING_TREE_DIFF_CAPTURE_ATTEMPTS = 3


class CreateSessionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cwd: str | None = None
    model_preset_id: str | None = None
    auto_commit: bool | None = None
    preferred_language: str | None = None
    temporary: bool = False
    persistence_mode: ProjectPersistenceMode | None = None
    remote: RemoteProjectIdentity | None = None
    remote_access: RemoteAccessConfig | None = None
    remote_initialization: Literal["existing", "cloned", "init"] = "existing"
    remote_clone_url: str | None = None
    name: str
    icon: ProjectIcon
    create_missing_cwd: bool = False
    concurrency: StrictInt | None = Field(default=None, ge=1)

    @field_validator("name")
    @classmethod
    def _require_name(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("project name must not be empty")
        return normalized


class PasscodeLoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    passcode: str


class UpdateGlobalDefaultsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    default_model_preset_id: str | None = None
    auto_commit: bool | None = None
    preferred_language: str | None = None
    concurrency: StrictInt | None = Field(default=None, ge=1)
    codex_rate_limit_auto_retry: bool | None = None


class UpdateCodeReviewSettingsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model_preset_id: str | None = None


class UpdateToolRequestSettingsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    timeout_seconds: StrictInt | None = Field(default=None, ge=1)
    timeout_action: Literal["accept", "reject"] | None = None


class ReorderModelPresetsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ids: list[str]


class BatchModelPresetsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["delete", "set_status", "duplicate"]
    ids: list[str]
    status: Literal["active", "compatibility"] | None = None


class FeishuRegisterRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["create", "join"]
    app_id: str | None = None


class FeishuSettingsRequest(BaseModel):
    """Only the fields present change; ``app_secret`` is write-only."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool | None = None
    brand: Literal["feishu", "lark"] | None = None
    app_id: str | None = Field(default=None, max_length=128)
    app_secret: str | None = Field(default=None, max_length=256)
    delay_seconds: StrictInt | None = Field(default=None, ge=0, le=24 * 3600)
    poll_seconds: StrictInt | None = Field(default=None, ge=5, le=3600)


class WecomSettingsRequest(BaseModel):
    """Only the fields present change; ``secret`` is write-only."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool | None = None
    bot_id: str | None = Field(default=None, max_length=128)
    secret: str | None = Field(default=None, max_length=256)
    delay_seconds: StrictInt | None = Field(default=None, ge=0, le=24 * 3600)


class RemoteAnswersRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    channel: Literal["none", "feishu", "wecom"]


class SetupSyncRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    remote_url: str
    privacy_acknowledged: bool = False


class UpdateHostProfileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str | None = None
    icon: str | None = None
    color: str | None = None


class UpdateCodexEnvRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool | None = None
    script_path: str | None = Field(default=None, max_length=4096)


class UpdateAgyEnvRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool | None = None
    script_path: str | None = Field(default=None, max_length=4096)


class UpdateSyncLocalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    metadata_overdue_hours: StrictInt | None = None
    project_overdue_hours: StrictInt | None = None
    metadata_probe_enabled: bool | None = None
    metadata_probe_minutes: StrictInt | None = None
    source_probe_enabled: bool | None = None
    source_probe_minutes: StrictInt | None = None


class RenameSessionRequest(BaseModel):
    name: str


class CreateTagRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    color: str | None = None


class UpdateTagRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    color: str | None = None


class UpdateSessionTagsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tag_ids: list[str]


class ReplaceHomeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[HomeItem]
    base_revision: str


class ReplaceTimelineWatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    projects: list[str]
    auto_ordered: bool
    base_revision: str
    hidden_lanes: list[str] = Field(default_factory=list)


class CreateScheduleEntryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: EntryType
    title: str
    body: str = ""
    project_id: str | None = None
    planspace_id: str | None = None
    date: str | None = None
    date_end: str | None = None
    todo_state: TodoState | None = None
    linked_node_ids: list[str] = Field(default_factory=list)
    drafted_by_assistant: bool = False


class UpdateScheduleEntryRequest(BaseModel):
    """Partial update; only fields present in the body change."""

    model_config = ConfigDict(extra="forbid")

    base_updated_at: float
    type: EntryType | None = None
    title: str | None = None
    body: str | None = None
    project_id: str | None = None
    planspace_id: str | None = None
    date: str | None = None
    date_end: str | None = None
    todo_state: TodoState | None = None
    linked_node_ids: list[str] | None = None


class DispatchScheduleEntryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base_updated_at: float
    #: ``None`` creates a new direction named ``new_direction_title``.
    planspace_id: str | None = None
    new_direction_title: str | None = None


class HomeLayoutResponse(BaseModel):
    version: int
    revision: str
    items: list[HomeItem]


class UpdateSessionPreferencesRequest(BaseModel):
    preferred_language: str | None = None
    concurrency: StrictInt | None = Field(default=None, ge=1)


class SessionInfo(BaseModel):
    id: str
    created_at: float
    turns: int
    model_preset_id: str
    provider: str = "codex"
    concurrency: int = 1
    active_count: int = 0
    queued_count: int = 0
    preferred_language: str | None = None
    temporary: bool = False
    template_id: str | None = None
    tag_ids: list[str] = Field(default_factory=list)
    icon: ProjectIcon = Field(default_factory=default_project_icon)
    last_activity_at: float | None = None
    archived_at: float | None = None
    name: str = ""
    machine_id: str = ""
    local_machine_id: str = ""
    created_on_machine_label: str = ""
    bound_here: bool = True
    read_only: bool = False
    can_delete: bool = True
    can_bind_here: bool = False
    can_archive: bool = False
    can_unarchive: bool = False
    # Empty unless this host has a local binding: an unbound project's
    # `root_path` is a sentinel, not a directory anyone could open.
    root_path: str = ""
    hosts: list[dict[str, Any]] = Field(default_factory=list)
    last_sync_at: float | None = None
    project_context_binding_id: str | None = None
    node_positions: dict[str, NodePosition] = Field(default_factory=dict)
    git_positions: dict[str, GitPosition] = Field(default_factory=dict)
    lane_positions: dict[str, LanePosition] = Field(default_factory=dict)
    context_positions: dict[str, NodePosition] = Field(default_factory=dict)
    # Library entries the user parked on the canvas without binding them.
    context_pins: list[str] = Field(default_factory=list)
    # Runtime capabilities are explicit so clients can hide controls that the
    # selected persistence mode cannot support on this host.
    persistence_mode: ProjectPersistenceMode = ProjectPersistenceMode.DURABLE
    capabilities: dict[str, bool] = Field(default_factory=dict)
    remote: RemoteProjectIdentity | None = None
    projection_ready: bool = False
    remote_access: RemoteAccessConfig | None = None
    projection_synced_at: float | None = None


class ActiveNodeGate(BaseModel):
    id: str
    subtype: str
    tool_name: str
    summary: str


class ActiveNodeEntry(BaseModel):
    project_id: str
    project_name: str
    node_id: str
    state: str
    category: str | None = None
    kind: str
    op_kind: str | None = None
    planspace_id: str | None = None
    planspace_title: str | None = None
    label: str = ""
    started_at: float | None = None
    finished_at: float | None = None
    gate: ActiveNodeGate | None = None


class ActiveNodesResponse(BaseModel):
    generated_at: float
    entries: list[ActiveNodeEntry]


class UpdateNodeLayoutRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    updates: dict[str, NodePosition] = Field(default_factory=dict)
    remove: list[str] = Field(default_factory=list)
    only_missing: bool = False


class UpdateGitLayoutRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    updates: dict[GitNodeId, GitPosition] = Field(default_factory=dict)
    remove: list[GitNodeId] = Field(default_factory=list)


class UpdateLaneLayoutRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    updates: dict[LaneNodeId, LanePosition] = Field(default_factory=dict)
    remove: list[LaneNodeId] = Field(default_factory=list)


class UpdateContextLayoutRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    updates: dict[ContextNodeId, NodePosition] = Field(default_factory=dict)
    remove: list[ContextNodeId] = Field(default_factory=list)
    # Library entries parked on the canvas: a drop with no node under the
    # cursor keeps the entry visible as a card instead of discarding it.
    pin: list[str] = Field(default_factory=list)
    unpin: list[str] = Field(default_factory=list)


class BindProjectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    root_path: str | None = None
    remote: RemoteAccessConfig | None = None
    unverified_acknowledged: bool = False


class UpdatePlanspaceViewRequest(BaseModel):
    planspaces: dict[str, dict[str, bool]] = Field(default_factory=dict)


class CreateBlankPlanspaceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = None
    seed: str
    mode: str | None = None
    model_preset_id: str | None = None


class UpdatePlanspaceModeRequest(BaseModel):
    mode: str


class ArchiveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    archived: bool


class UpdateVirtualRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_planspace_mode: Literal["manual", "auto"] | None = None
    prompt_draft: str | None = None
    category: str | None = None
    subtype: str | None = None
    brief: dict[str, Any] | None = None
    review_target: dict[str, Any] | None = None
    motivation: str | None = None
    scheduled_deps: list[str] | None = None
    pending_extra_principles: list[str] | None = None
    pending_extra_skills: list[str | dict[str, Any]] | None = None
    qa_mode: bool | None = None
    diff_review: bool | None = None
    artifact_mode: str | None = None
    artifact_spec: str | None = None
    agent_op_kind: str | None = None
    model_preset_id: str | None = None
    obsolete_reason: str | None = None


class CreateVirtualRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    prompt_draft: str
    category: str | None = None
    subtype: str | None = None
    brief: dict[str, Any] | None = None
    review_target: dict[str, Any] | None = None
    motivation: str | None = None
    scheduled_deps: list[str] | None = None
    pending_extra_principles: list[str] | None = None
    pending_extra_skills: list[str | dict[str, Any]] | None = None
    qa_mode: bool | None = None
    diff_review: bool | None = None
    artifact_mode: str | None = None
    artifact_spec: str | None = None
    agent_op_kind: str | None = None
    model_preset_id: str | None = None
    planspace_id: str | None = None
    parent_node_id: str | None = None
    resume_from_node_id: str | None = None


class ImportSkillRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: str
    slug: str | None = None


class EventRecord(BaseModel):
    seq: int
    event: dict[str, Any]


class NodeDiffResponse(BaseModel):
    kind: str
    text: str
    error: str | None = None


class NodePathsResponse(BaseModel):
    """Durable filesystem locations an agent in another project can read.

    These point at the store copy rather than the workspace one: the workspace
    `.miniclaw2/outputs/<nid>` is rewritten on every rerun and holds no
    preview, while the store directory keeps the validated preview and the
    published artifacts side by side under a single path.
    """

    node_dir: str
    preview_path: str
    artifacts_dir: str
    artifact_paths: dict[str, str]


class GitCommitRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message: str = ""


class LinkBaseModel(BaseModel):
    """Where the frontend wants a relative href resolved from."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["project-root", "project-file", "artifact"] = "project-root"
    path: str | None = None


class CodeIndexRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    prioritize: list[str] = Field(default_factory=list)


class ResolveLinkRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    href: str
    base: LinkBaseModel | None = None


class RevealPathRequest(BaseModel):
    """Ask the file manager to show a path.

    ``path`` is deliberately unconstrained: this endpoint neither reads the
    target nor executes it (see ``file_manager.select_command``), so a path
    outside the project leaks nothing. The read endpoint, which does return
    bytes, is the one that stays inside the root.
    """

    model_config = ConfigDict(extra="forbid")

    path: str


class TemplateArgumentMeta(BaseModel):
    """A template argument as rendered in the instantiation dialog."""

    name: str
    description: str = ""
    default: str | None = None
    required: bool = True
    declared: bool = True


class TemplateInputMeta(BaseModel):
    """A named upstream port the caller binds to an existing node."""

    name: str
    description: str = ""


class TemplateWarningMeta(BaseModel):
    """Non-fatal schema complaint the template editor surfaces."""

    code: str
    name: str = ""
    message: str = ""


class TemplateSummary(BaseModel):
    slug: str
    name: str
    brief: str
    allowed_model_preset_ids: list[str]
    auto_commit: bool
    node_count: int
    nodes: list[dict[str, Any]] = Field(default_factory=list)
    schema_version: int = TEMPLATE_SCHEMA_VERSION
    arguments: list[TemplateArgumentMeta] = Field(default_factory=list)
    inputs: list[TemplateInputMeta] = Field(default_factory=list)
    warnings: list[TemplateWarningMeta] = Field(default_factory=list)


class TemplateDetail(BaseModel):
    slug: str
    name: str
    brief: str
    allowed_model_preset_ids: list[str]
    auto_commit: bool
    node_count: int
    nodes: list[dict[str, Any]] = Field(default_factory=list)
    schema_version: int = TEMPLATE_SCHEMA_VERSION
    arguments: list[TemplateArgumentMeta] = Field(default_factory=list)
    inputs: list[TemplateInputMeta] = Field(default_factory=list)
    warnings: list[TemplateWarningMeta] = Field(default_factory=list)


class SkillSummary(BaseModel):
    id: str
    kind: Literal["skill"]
    slug: str
    name: str
    title: str
    description: str
    path: str
    files: list[str]
    body: str | None = None
    content_hash: str
    version: str | None = None
    dependencies: list[str] = Field(default_factory=list)
    import_source: str | None = None
    import_kind: str | None = None
    imported_at: float | None = None
    package_id: str | None = None
    package_members: list[str] | None = None
    auto_attach_package: bool | None = None


class SkillDetail(SkillSummary):
    body: str


class TemplateRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model_preset_id: str


class SaveUserTemplateRequest(BaseModel):
    name: str
    brief: str = ""
    node_ids: list[str] = Field(default_factory=list)


class SaveUserTemplateResponse(BaseModel):
    slug: str
    name: str
    brief: str
    node_count: int


class UserTemplateArgumentWrite(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    description: str = ""
    # Missing and explicit null both mean required; "" is an optional value.
    default: str | None = None


class UserTemplateInputWrite(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    description: str = ""


class UserTemplateNodeWrite(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    kind: str
    category: str
    subtype: str | None = None
    brief: dict[str, Any] | None = None
    prompt: str
    motivation: str = ""
    scheduled_deps: list[str] = Field(default_factory=list)
    resume_from: str | None = None
    #: Model this node runs on. ``None`` inherits the project preset at apply.
    model_preset_id: str | None = None
    #: Deliverable shape this node must publish. ``None`` means default.
    artifact_mode: str | None = None
    artifact_spec: str | None = None


class RewriteUserTemplateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    brief: str = ""
    nodes: list[UserTemplateNodeWrite] = Field(default_factory=list)
    arguments: list[UserTemplateArgumentWrite] = Field(default_factory=list)
    inputs: list[UserTemplateInputWrite] = Field(default_factory=list)


class GitReviewRequest(BaseModel):
    """Optional body for ``POST /sessions/{sid}/git/review``.

    ``planspace_id`` is the lane the review node should live in. It stays
    optional because an unlaned review is legitimate when no lane is in
    focus; the backend must not guess a lane in that case.
    """

    model_config = ConfigDict(extra="forbid")

    planspace_id: str | None = None


class ApplyUserTemplateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    planspace_id: str
    anchor_node_id: str | None = None
    arguments: dict[str, str] = Field(default_factory=dict)
    input_bindings: dict[str, str] = Field(default_factory=dict)


class ApplyUserTemplateResponse(BaseModel):
    node_ids: list[str]
    instance_id: str


def _template_detail_payload(template: Template) -> dict[str, Any]:
    """Add editable prompt source only to detail responses.

    ``Template.metadata()`` also powers both list endpoints, which refresh in
    the library UI. Keeping full prompt text in this detail-only branch avoids
    making every library refresh download every template's source files.
    """
    payload = template.metadata()
    payload["nodes"] = [
        {
            **node.metadata(),
            "prompt": node.prompt,
            "motivation": node.summary,
        }
        for node in template.nodes
    ]
    return payload


def create_app(
    registry: ProjectRegistry | None = None,
    update_checker: UpdateChecker | None = None,
    feishu_bridge: FeishuBridge | None = None,
    wecom_bridge: WecomBridge | None = None,
) -> FastAPI:
    from contextlib import asynccontextmanager

    registry = registry if registry is not None else ProjectRegistry(initialize=False)
    update_checker = update_checker if update_checker is not None else UpdateChecker()
    feishu = feishu_bridge if feishu_bridge is not None else FeishuBridge(registry)
    wecom = wecom_bridge if wecom_bridge is not None else WecomBridge(registry)
    # Each host answers remotely through one channel; the router forwards
    # gates to the active bridge only.
    remote = RemoteAnswers(registry, feishu=feishu, wecom=wecom)
    configured_passcode = os.environ.get(PASSCODE_ENV)
    passcode_guard = (
        PasscodeGuard(configured_passcode) if configured_passcode is not None else None
    )

    # Per-app so tests do not inherit one another's cached node facts.
    active_nodes_index = ActiveNodesIndex()
    node_search_index = NodeSearchIndex()
    # The code-reading cache follows whichever store this app serves.
    code_index = CodeIndexService(lambda: registry.store.root)
    sync_overview = SyncOverview(
        registry, update_checker, daemon_active=daemon_client.supervised,
    )
    # Touch the source head now: it must describe the code this process
    # loaded, not whatever the checkout holds when someone first asks.
    _ = update_checker.running_head

    def beacon_extras() -> dict[str, Any]:
        state = update_checker.state()
        return {
            "head": update_checker.running_head,
            "upstream_behind": state.behind if state.is_repo else None,
            "daemon": daemon_client.supervised(),
        }

    def initialize_registry() -> None:
        initialize = getattr(registry, "initialize", None)
        if initialize is not None:
            initialize()

    def project_is_native(sid: str) -> bool:
        checker = getattr(registry, "is_native", None)
        return bool(checker(sid)) if checker is not None else True

    def require_native_project(sid: str) -> None:
        guard = getattr(registry, "require_native", None)
        if guard is not None:
            guard(sid)

    def require_unarchived_project(sid: str) -> None:
        guard = getattr(registry, "assert_unarchived", None)
        if guard is not None:
            guard(sid)

    def require_execution_project(sid: str) -> None:
        guard = getattr(registry, "require_execution_project", None)
        if guard is not None:
            try:
                guard(sid)
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc
            return
        require_native_project(sid)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        try:
            initialize_registry()
        except MigrationError as exc:
            _app.state.storage_error = exc.payload()
            yield
            return
        if consume_pending_exit(registry.store.root):
            yield
            return
        # Attach before scheduling: runners read the observer when built.
        registry.gate_observer = remote
        await remote.start()
        registry.store.sync.beacon_extras = beacon_extras
        registry.git_observer = sync_overview.schedule_project_refresh
        if registry.is_runtime_owner:
            sync_overview.start(registry.broadcast_workspace)
        schedule_all = getattr(registry, "schedule_all", None)
        if schedule_all is not None:
            schedule_all()
        # Both native Claude CLIs need hooks in their own profile, matching the
        # directory watched by ClaudeNativeSession. Installation is idempotent.
        hook_runtime.ensure_token()
        _set_hook_port_from_env()
        for provider in ("claude", "tclaude"):
            try:
                install_hooks(default_data_dir(provider) / "settings.json")
            except Exception:  # noqa: BLE001
                logger.exception("failed to install %s hooks", provider)
        try:
            install_agy_hooks()
        except Exception:  # noqa: BLE001
            logger.exception("failed to install agy hooks")
        try:
            yield
        finally:
            await sync_overview.stop()
            # Close the long connection gracefully: a connection that dies
            # without a close frame keeps receiving clicks it cannot answer.
            try:
                await remote.stop()
            except Exception:  # noqa: BLE001
                logger.exception("failed to stop the remote-answer bridge")
            close_remote_transports = getattr(
                registry, "close_remote_transports", None
            )
            if close_remote_transports is not None:
                close_remote_transports()
            try:
                await code_index.shutdown()
            except Exception:  # noqa: BLE001
                logger.exception("failed to stop code analysis processes")
            stop_meeting = getattr(_app.state, "stop_meeting_server", None)
            if callable(stop_meeting):
                try:
                    stop_meeting()
                except Exception:  # noqa: BLE001
                    logger.exception("failed to stop the meeting server")

    app = FastAPI(title="MiniClaw2", lifespan=lifespan)
    install_meeting_routes(
        app,
        registry=registry,
        require_execution_project=require_execution_project,
    )
    app.state.storage_error = None
    app.state.storage_syncing = False
    app.state.storage_requests = 0
    app.state.update_checker = update_checker
    app.state.sync_overview = sync_overview
    app.state.feishu = feishu
    app.state.wecom = wecom
    app.state.remote_answers = remote
    app.state.code_index = code_index
    app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=6)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def record_hook_port(request: Request, call_next):
        if app.state.storage_error is None:
            try:
                initialize_registry()
            except MigrationError as exc:
                app.state.storage_error = exc.payload()
        _record_hook_port_from_scope(request.scope)
        return await call_next(request)

    @app.middleware("http")
    async def storage_admission(request: Request, call_next):
        error = app.state.storage_error
        exempt = request.url.path.startswith(("/migrations/", "/assets/", "/auth/")) or request.url.path in {"/", "/health"}
        if error and not exempt:
            return JSONResponse(status_code=503, content=error)
        if exempt:
            return await call_next(request)
        if app.state.storage_syncing:
            return JSONResponse(status_code=503, content={"detail": "元数据正在同步，请稍后重试"})
        app.state.storage_requests += 1
        try:
            return await call_next(request)
        finally:
            app.state.storage_requests -= 1

    def meeting_bearer_authorized(request: Request) -> bool:
        """A meeting process may call workspace routes with its join token.

        Global meeting tokens carry an empty project claim and may use any
        project's meeting routes (the user picks the project in conversation).
        """
        parts = [part for part in request.url.path.split("/") if part]
        project_scope: str | None
        if len(parts) >= 4 and parts[0] == "sessions" and parts[2] == "meeting":
            if parts[3] == "token":
                return False
            project_scope = parts[1]
        elif len(parts) == 2 and parts[0] == "meeting" and parts[1] == "projects":
            project_scope = None
        else:
            return False
        header = request.headers.get("authorization", "")
        if not header.startswith("Bearer "):
            return False
        raw_token = header[len("Bearer "):].strip()
        if not raw_token:
            return False
        from .meeting.local_config import load_meeting_local
        from .meeting.token import TokenError, verify_token

        secret = load_meeting_local(registry.store.root).join_secret
        if not secret:
            return False
        try:
            verify_token(secret, raw_token, project_id=project_scope)
        except TokenError:
            return False
        return True

    @app.middleware("http")
    async def passcode_admission(request: Request, call_next):
        if (
            passcode_guard is None
            or is_passcode_exempt(request.url.path)
            or meeting_bearer_authorized(request)
        ):
            return await call_next(request)
        if not passcode_guard.has_session(request.cookies.get(SESSION_COOKIE)):
            return JSONResponse(
                status_code=401,
                content={
                    "state": "auth_required",
                    "detail": "需要输入访问密码",
                },
            )
        return await call_next(request)

    @app.middleware("http")
    async def archived_project_admission(request: Request, call_next):
        parts = [part for part in request.url.path.split("/") if part]
        if len(parts) >= 2 and parts[0] == "sessions":
            sid = parts[1]
            allowed = (
                len(parts) == 2
                or (len(parts) == 3 and parts[2] in {"archive", "tags", "icon"})
            )
            if not allowed:
                project = registry.get_project(sid)
                if project is not None and project.archived_at is not None:
                    return JSONResponse(
                        status_code=409,
                        content={"detail": "项目已归档；取消归档后可继续操作"},
                    )
        return await call_next(request)

    @app.exception_handler(MigrationError)
    async def migration_error(_request: Request, exc: MigrationError) -> JSONResponse:
        return JSONResponse(status_code=409, content=exc.payload())

    @app.exception_handler(Exception)
    async def unexpected_error(request: Request, exc: Exception) -> JSONResponse:
        logger.error("请求处理失败：%s %s", request.method, request.url.path,
                     exc_info=(type(exc), exc, exc.__traceback__))
        return JSONResponse(status_code=500, content={
            "state": "internal_error", "detail": "服务端处理请求时发生异常；请保留原数据并查看后端日志，勿手工合并存储。",
        })

    @app.get("/migrations/plan")
    def get_migration_plan() -> dict[str, Any]:
        from .global_config import miniclaw_home
        from .migrations.plan import migration_plan

        if app.state.storage_syncing:
            raise MigrationError("waiting_for_idle", "元数据正在同步，请结束后重新查看迁移计划")
        # Read `_store` directly: `registry.store` would initialize the store,
        # which is exactly what a blocked storage must not do. Falling back to
        # the configured home keeps the plan readable before any load succeeds.
        store = getattr(registry, "_store", None)
        return migration_plan(store.root if store is not None else miniclaw_home())

    @app.get("/migrations/status")
    async def migration_status() -> dict[str, Any]:
        if app.state.storage_syncing:
            return {"state": "waiting_for_idle", "target": CURRENT_VERSION, "minimum": MINIMUM_VERSION,
                    "detail": "元数据正在同步，请稍后重试", "sync_progress": registry.store.sync.progress}
        return {"state": "ready", "target": CURRENT_VERSION, "minimum": MINIMUM_VERSION,
                "detail": "存储格式已就绪", **(app.state.storage_error or {})}

    @app.get("/health")
    def storage_health(response: Response) -> dict[str, Any]:
        dev_instance = os.environ.get("MINICLAW_DEV_INSTANCE_TOKEN")
        if dev_instance:
            response.headers["X-MiniClaw-Dev-Instance"] = dev_instance
        return {
            "status": "maintenance" if app.state.storage_error or app.state.storage_syncing else "ok",
            # The update pipeline and the browser both wait for the new
            # process: ``boot_id`` names this incarnation, ``head`` its code.
            "head": update_checker.running_head,
            "boot_id": BOOT_ID,
            "daemon": daemon_client.supervised(),
        }

    @app.get("/auth/state")
    def auth_state(request: Request) -> dict[str, bool]:
        return {
            "required": passcode_guard is not None,
            "authenticated": passcode_guard is None
            or passcode_guard.has_session(request.cookies.get(SESSION_COOKIE)),
            "locked": passcode_guard.locked if passcode_guard is not None else False,
        }

    @app.post("/auth/login")
    def auth_login(body: PasscodeLoginRequest) -> Response:
        if passcode_guard is None:
            return Response(status_code=204)
        try:
            token, remaining = passcode_guard.login(body.passcode)
        except PasscodeLockedError:
            return JSONResponse(
                status_code=423,
                content={
                    "state": "auth_locked",
                    "detail": "登录已锁定，请重启后端",
                },
            )
        if token is None:
            if remaining == 0:
                logger.warning(
                    "web passcode login locked after repeated failures at %s",
                    time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                )
                return JSONResponse(
                    status_code=423,
                    content={
                        "state": "auth_locked",
                        "detail": "登录已锁定，请重启后端",
                    },
                )
            return JSONResponse(
                status_code=401,
                content={
                    "state": "auth_invalid",
                    "detail": f"密码错误，还可尝试 {remaining} 次",
                },
            )
        response = Response(status_code=204)
        response.set_cookie(
            SESSION_COOKIE,
            token,
            httponly=True,
            samesite="strict",
            path="/",
        )
        return response

    @app.post("/auth/logout")
    def auth_logout(request: Request) -> Response:
        if passcode_guard is not None:
            passcode_guard.logout(request.cookies.get(SESSION_COOKIE))
        response = Response(status_code=204)
        response.delete_cookie(
            SESSION_COOKIE,
            httponly=True,
            samesite="strict",
            path="/",
        )
        return response

    @app.exception_handler(NonNativeProjectError)
    async def non_native_project_error(
        _request: Request, exc: NonNativeProjectError
    ) -> JSONResponse:
        return JSONResponse(status_code=403, content={"detail": str(exc)})

    @app.exception_handler(ProjectArchivedError)
    async def project_archived_error(
        _request: Request, exc: ProjectArchivedError
    ) -> JSONResponse:
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.exception_handler(PlanspaceArchivedError)
    async def planspace_archived_error(
        _request: Request, exc: PlanspaceArchivedError
    ) -> JSONResponse:
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.exception_handler(NonNativeNodeError)
    async def non_native_node_error(
        _request: Request, exc: NonNativeNodeError
    ) -> JSONResponse:
        return JSONResponse(status_code=403, content={"detail": str(exc)})

    @app.exception_handler(StoreReadOnlyError)
    async def read_only_store_error(
        _request: Request, exc: StoreReadOnlyError
    ) -> JSONResponse:
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.exception_handler(FeishuBridgeError)
    async def feishu_bridge_error(
        _request: Request, exc: FeishuBridgeError
    ) -> JSONResponse:
        content: dict[str, Any] = {"detail": str(exc)}
        if exc.state is not None:
            content["state"] = exc.state
        return JSONResponse(status_code=exc.status, content=content)

    @app.exception_handler(WecomBridgeError)
    async def wecom_bridge_error(
        _request: Request, exc: WecomBridgeError
    ) -> JSONResponse:
        return JSONResponse(status_code=exc.status, content={"detail": str(exc)})

    @app.exception_handler(RemoteAnswersError)
    async def remote_answers_error(
        _request: Request, exc: RemoteAnswersError
    ) -> JSONResponse:
        return JSONResponse(status_code=exc.status, content={"detail": str(exc)})

    # Bridge state lives on the event loop: every handler below is async so
    # FastAPI never runs it on a worker thread beside the loop. Changes made
    # through a bridge hold the router's lock, so none interleaves with a
    # channel switch.
    @app.get("/remote-answers", response_model=dict[str, Any])
    async def remote_answers_status() -> dict[str, Any]:
        return remote.status()

    @app.put("/remote-answers", response_model=dict[str, Any])
    async def remote_answers_channel(body: RemoteAnswersRequest) -> dict[str, Any]:
        await remote.set_channel(body.channel)
        return remote.status()

    @app.get("/feishu/status", response_model=dict[str, Any])
    async def feishu_status(refresh: bool = False) -> dict[str, Any]:
        return await feishu.status(refresh=refresh)

    @app.put("/feishu/settings", response_model=dict[str, Any])
    async def feishu_settings(body: FeishuSettingsRequest) -> dict[str, Any]:
        async with remote.while_active("feishu"):
            await feishu.update_settings(body.model_dump(exclude_unset=True))
        return await feishu.status()

    @app.post("/feishu/register", response_model=dict[str, Any])
    async def feishu_register(body: FeishuRegisterRequest) -> dict[str, Any]:
        async with remote.while_active("feishu"):
            return await feishu.begin_registration(body.mode, body.app_id)

    @app.get("/feishu/register", response_model=dict[str, Any] | None)
    async def feishu_registration() -> dict[str, Any] | None:
        return feishu.registration_status()

    @app.delete("/feishu/register", response_model=dict[str, Any] | None)
    async def feishu_cancel_registration() -> dict[str, Any] | None:
        return await feishu.cancel_registration()

    @app.post("/feishu/pairing", response_model=dict[str, Any])
    async def feishu_pairing() -> dict[str, Any]:
        async with remote.while_active("feishu"):
            return feishu.start_pairing()

    @app.delete("/feishu/binding", response_model=dict[str, Any])
    async def feishu_unbind(force: bool = False) -> dict[str, Any]:
        async with remote.while_active("feishu"):
            await feishu.unbind(force=force)
        return await feishu.status()

    @app.post("/feishu/test", response_model=dict[str, Any])
    async def feishu_test() -> dict[str, Any]:
        async with remote.while_active("feishu"):
            return await feishu.send_test()

    @app.get("/wecom/status", response_model=dict[str, Any])
    async def wecom_status() -> dict[str, Any]:
        return await wecom.status()

    @app.put("/wecom/settings", response_model=dict[str, Any])
    async def wecom_settings(body: WecomSettingsRequest) -> dict[str, Any]:
        async with remote.while_active("wecom"):
            await wecom.update_settings(body.model_dump(exclude_unset=True))
        return await wecom.status()

    @app.post("/wecom/register", response_model=dict[str, Any])
    async def wecom_register() -> dict[str, Any]:
        async with remote.while_active("wecom"):
            return await wecom.begin_registration()

    @app.get("/wecom/register", response_model=dict[str, Any] | None)
    async def wecom_registration() -> dict[str, Any] | None:
        return wecom.registration_status()

    @app.delete("/wecom/register", response_model=dict[str, Any] | None)
    async def wecom_cancel_registration() -> dict[str, Any] | None:
        return await wecom.cancel_registration()

    @app.post("/wecom/pairing", response_model=dict[str, Any])
    async def wecom_pairing() -> dict[str, Any]:
        async with remote.while_active("wecom"):
            return wecom.start_pairing()

    @app.post("/wecom/reconnect", response_model=dict[str, Any])
    async def wecom_reconnect() -> dict[str, Any]:
        async with remote.while_active("wecom"):
            await wecom.reconnect()
        return await wecom.status()

    @app.delete("/wecom/binding", response_model=dict[str, Any])
    async def wecom_unbind() -> dict[str, Any]:
        async with remote.while_active("wecom"):
            await wecom.unbind()
        return await wecom.status()

    @app.post("/wecom/test", response_model=dict[str, Any])
    async def wecom_test() -> dict[str, Any]:
        async with remote.while_active("wecom"):
            return await wecom.send_test()

    async def gate_relays(sid: str) -> dict[str, dict[str, Any]]:
        if registry.get_project(sid) is None:
            raise HTTPException(404, "session not found")
        return remote.relays_for(sid)

    app.add_api_route(
        "/sessions/{sid}/gate-relays", gate_relays,
        methods=["GET"], response_model=dict[str, dict[str, Any]],
    )
    # The pre-WeCom name of the same view.
    app.add_api_route(
        "/sessions/{sid}/feishu-relays", gate_relays,
        methods=["GET"], response_model=dict[str, dict[str, Any]],
    )

    @app.get("/model-presets", response_model=list[dict[str, Any]])
    def list_model_presets_endpoint() -> list[dict[str, Any]]:
        return [
            preset.metadata()
            for preset in list_model_presets(store_root=registry.store.root)
        ]

    @app.get("/global-state", response_model=dict[str, Any])
    def get_global_state() -> dict[str, Any]:
        return _global_state_payload(registry.store.root)

    async def run_storage_sync(operation: Callable[[], Any]) -> dict[str, Any]:
        if app.state.storage_syncing or app.state.storage_requests > 1:
            raise HTTPException(409, "等待其他存储请求完成后再同步")
        if any(_context_task_running(project.id) for project in registry.list_projects()):
            raise HTTPException(409, "等待上下文刷新完成后再同步")
        try:
            registry.prepare_storage_sync()
        except SyncError as exc:
            raise HTTPException(409, str(exc)) from exc
        app.state.storage_syncing = True
        generation = registry.store.sync.publication_generation
        completed = False
        try:
            worker = asyncio.create_task(run_in_threadpool(operation))
            try:
                await asyncio.shield(worker)
            except asyncio.CancelledError:
                with CancelScope(shield=True):
                    while not worker.done():
                        try:
                            await asyncio.shield(worker)
                        except asyncio.CancelledError:
                            continue
                    worker.result()
                raise
            completed = True
        except SyncError as exc:
            raise HTTPException(409, str(exc)) from exc
        finally:
            try:
                if completed or registry.store.sync.publication_generation != generation:
                    registry.reload_from_store()
            finally:
                app.state.storage_syncing = False
                registry.finish_storage_sync()
        return await run_in_threadpool(_global_state_payload, registry.store.root)

    @app.post("/global-state/sync/setup", response_model=dict[str, Any])
    async def setup_sync(req: SetupSyncRequest) -> dict[str, Any]:
        registry.store.assert_writable()
        if not req.privacy_acknowledged:
            raise HTTPException(
                400,
                "confirm that the private remote will contain full agent transcripts and tool output",
            )
        remote_url = req.remote_url.strip()
        if not remote_url:
            raise HTTPException(400, "git remote URL is required")
        def configure() -> None:
            registry.store.sync.setup_existing_store(remote_url)
            config = load_global_config(registry.store.root)
            save_global_config(
                config.model_copy(update={"sync": SyncSettings(remote_url=remote_url)}),
                registry.store.root,
            )
            registry.store.sync.schedule_commit("configure metadata sync")
            registry.store.sync.sync_now()

        return await run_storage_sync(configure)

    @app.post("/global-state/sync", response_model=dict[str, Any])
    async def sync_now() -> dict[str, Any]:
        try:
            return await run_storage_sync(registry.store.sync.sync_now)
        finally:
            sync_overview.poke()

    @app.post("/global-state/sync/check", response_model=dict[str, Any])
    async def check_sync_remote() -> dict[str, Any]:
        # Fetching holds only the remote-refs lock, so it runs off the event
        # loop without the storage gate that a real sync needs.
        try:
            await asyncio.to_thread(registry.store.sync.check_remote)
        except SyncError as exc:
            raise HTTPException(409, str(exc)) from exc
        sync_overview.poke()
        return await asyncio.to_thread(_global_state_payload, registry.store.root)

    @app.get("/sync-overview", response_model=dict[str, Any])
    def get_sync_overview() -> dict[str, Any]:
        """Local refs and cached scans only; never contacts a remote."""
        return sync_overview.overview()

    @app.post("/sync-overview/refresh", response_model=dict[str, Any])
    async def refresh_sync_overview() -> dict[str, Any]:
        """Re-scan bound project checkouts now (local Git only)."""
        await asyncio.to_thread(sync_overview.scan_projects)
        return await asyncio.to_thread(sync_overview.overview)

    @app.get("/global-state/sync-local", response_model=dict[str, Any])
    def get_sync_local_settings() -> dict[str, Any]:
        return sync_overview.settings().model_dump()

    @app.patch("/global-state/sync-local", response_model=dict[str, Any])
    def update_sync_local_settings(req: UpdateSyncLocalRequest) -> dict[str, Any]:
        changes = {key: value for key, value in req.model_dump().items() if value is not None}
        try:
            updated = sync_local(registry.store.root).update_settings(changes)
        except ValidationError as exc:
            raise HTTPException(422, str(exc)) from exc
        sync_overview.poke()
        return updated.model_dump()

    @app.get("/global-state/codex-env", response_model=dict[str, Any])
    def get_codex_env() -> dict[str, Any]:
        """Host-local; the file never syncs to other devices."""
        return codex_env_status(registry.store.root)

    @app.patch("/global-state/codex-env", response_model=dict[str, Any])
    def update_codex_env(req: UpdateCodexEnvRequest) -> dict[str, Any]:
        changes = {key: value for key, value in req.model_dump().items() if value is not None}
        current = load_codex_env(registry.store.root)
        try:
            save_codex_env(
                registry.store.root,
                CodexEnvConfig.model_validate({**current.model_dump(), **changes}),
            )
        except (ValueError, ValidationError) as exc:
            raise HTTPException(422, str(exc)) from exc
        return codex_env_status(registry.store.root)

    @app.get("/global-state/agy-env", response_model=dict[str, Any])
    def get_agy_env() -> dict[str, Any]:
        """Host-local; the file never syncs to other devices."""
        return agy_env_status(registry.store.root)

    @app.patch("/global-state/agy-env", response_model=dict[str, Any])
    def update_agy_env(req: UpdateAgyEnvRequest) -> dict[str, Any]:
        changes = {key: value for key, value in req.model_dump().items() if value is not None}
        current = load_agy_env(registry.store.root)
        try:
            save_agy_env(
                registry.store.root,
                AgyEnvConfig.model_validate({**current.model_dump(), **changes}),
            )
        except (ValueError, ValidationError) as exc:
            raise HTTPException(422, str(exc)) from exc
        return agy_env_status(registry.store.root)

    @app.get("/hosts", response_model=dict[str, Any])
    def get_hosts() -> dict[str, Any]:
        """Every known host with what local refs say about it; no network IO."""
        return list_known_hosts(
            registry.store.root, registry.store.sync, sync_local(registry.store.root),
            source_repo=update_checker.repo_root,
        )

    @app.get("/hosts/{machine_id}/timeline", response_model=list[dict[str, Any]])
    def get_host_timeline(machine_id: str) -> list[dict[str, Any]]:
        if not machine_id or "/" in machine_id or machine_id.startswith("."):
            raise HTTPException(400, "invalid machine id")
        return host_timeline(registry.store.root, machine_id)

    @app.patch("/hosts/self", response_model=dict[str, Any])
    async def update_own_host(req: UpdateHostProfileRequest) -> dict[str, Any]:
        try:
            profile = await asyncio.to_thread(
                registry.store.update_own_profile,
                label=req.label, icon=req.icon, color=req.color,
            )
        except (ValueError, ValidationError) as exc:
            raise HTTPException(422, str(exc)) from exc
        await registry.broadcast_workspace({"type": "hosts_changed", "seq": 0})
        return profile.model_dump()

    @app.patch("/global-state/defaults", response_model=dict[str, Any])
    def update_global_defaults(
        req: UpdateGlobalDefaultsRequest,
    ) -> dict[str, Any]:
        registry.store.assert_writable()
        config = load_global_config(registry.store.root)
        updates: dict[str, Any] = {}
        if "default_model_preset_id" in req.model_fields_set:
            if req.default_model_preset_id is None:
                raise HTTPException(422, "default_model_preset_id cannot be null")
            updates["default_model_preset_id"] = req.default_model_preset_id.strip()
        if "auto_commit" in req.model_fields_set:
            if req.auto_commit is None:
                raise HTTPException(422, "auto_commit cannot be null")
            updates["auto_commit"] = req.auto_commit
        if "preferred_language" in req.model_fields_set:
            try:
                updates["preferred_language"] = normalize_preferred_language(
                    req.preferred_language
                )
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc
        if "concurrency" in req.model_fields_set:
            if req.concurrency is None:
                raise HTTPException(422, "concurrency cannot be null")
            updates["concurrency"] = req.concurrency
        if "codex_rate_limit_auto_retry" in req.model_fields_set:
            if req.codex_rate_limit_auto_retry is None:
                raise HTTPException(422, "codex_rate_limit_auto_retry 不能为 null")
            updates["codex_rate_limit_auto_retry"] = req.codex_rate_limit_auto_retry
        try:
            save_global_config(
                config.model_copy(
                    update={"defaults": config.defaults.model_copy(update=updates)}
                ),
                registry.store.root,
            )
            registry.store.sync.schedule_commit("update global defaults")
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return _global_state_payload(registry.store.root)

    @app.patch("/global-state/code-review", response_model=dict[str, Any])
    def update_code_review_settings(
        req: UpdateCodeReviewSettingsRequest,
    ) -> dict[str, Any]:
        registry.store.assert_writable()
        if req.model_preset_id is None:
            raise HTTPException(422, "model_preset_id cannot be null")
        config = load_global_config(registry.store.root)
        try:
            save_global_config(
                config.model_copy(
                    update={
                        "code_review": CodeReviewSettings(
                            model_preset_id=req.model_preset_id.strip()
                        )
                    }
                ),
                registry.store.root,
            )
            registry.store.sync.schedule_commit("update code review settings")
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return _global_state_payload(registry.store.root)

    @app.patch("/global-state/tool-requests", response_model=dict[str, Any])
    def update_tool_request_settings(
        req: UpdateToolRequestSettingsRequest,
    ) -> dict[str, Any]:
        registry.store.assert_writable()
        config = load_global_config(registry.store.root)
        updates = req.model_dump(exclude_unset=True)
        if any(value is None for value in updates.values()):
            raise HTTPException(422, "tool request settings cannot be null")
        try:
            tool_requests = ToolRequestSettings.model_validate(
                {**config.tool_requests.model_dump(), **updates}
            )
            save_global_config(
                config.model_copy(update={"tool_requests": tool_requests}),
                registry.store.root,
            )
            registry.store.sync.schedule_commit("update tool request settings")
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return _global_state_payload(registry.store.root)

    @app.post("/global-state/model-presets", response_model=dict[str, Any], status_code=201)
    def create_model_preset(preset: ModelPreset) -> dict[str, Any]:
        registry.store.assert_writable()
        config = load_global_config(registry.store.root)
        if any(item.id == preset.id for item in config.model_presets):
            raise HTTPException(409, f"model preset already exists: {preset.id}")
        try:
            save_global_config(
                config.model_copy(
                    update={"model_presets": [*config.model_presets, preset]}
                ),
                registry.store.root,
            )
            registry.store.sync.schedule_commit(f"create model preset {preset.id}")
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return _global_state_payload(registry.store.root)

    @app.put("/global-state/model-presets/order", response_model=dict[str, Any])
    def reorder_model_presets(req: ReorderModelPresetsRequest) -> dict[str, Any]:
        registry.store.assert_writable()
        config = load_global_config(registry.store.root)
        current_ids = [item.id for item in config.model_presets]
        if len(req.ids) != len(current_ids) or sorted(req.ids) != sorted(current_ids):
            raise HTTPException(
                400, "preset order must be a permutation of configured presets"
            )
        by_id = {item.id: item for item in config.model_presets}
        ordered = [by_id[preset_id] for preset_id in req.ids]
        try:
            save_global_config(
                config.model_copy(update={"model_presets": ordered}),
                registry.store.root,
            )
            registry.store.sync.schedule_commit("reorder model presets")
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return _global_state_payload(registry.store.root)

    @app.put("/global-state/model-presets/{preset_id}", response_model=dict[str, Any])
    def replace_model_preset(
        preset_id: str,
        preset: ModelPreset,
    ) -> dict[str, Any]:
        registry.store.assert_writable()
        if preset.id != preset_id:
            raise HTTPException(400, "preset id in path and body must match")
        config = load_global_config(registry.store.root)
        if not any(item.id == preset_id for item in config.model_presets):
            raise HTTPException(404, f"model preset not found: {preset_id}")
        try:
            save_global_config(
                config.model_copy(
                    update={
                        "model_presets": [
                            preset if item.id == preset_id else item
                            for item in config.model_presets
                        ]
                    }
                ),
                registry.store.root,
            )
            registry.store.sync.schedule_commit(f"update model preset {preset.id}")
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return _global_state_payload(registry.store.root)

    @app.delete("/global-state/model-presets/{preset_id}", status_code=204)
    def delete_model_preset(preset_id: str) -> Response:
        registry.store.assert_writable()
        config = load_global_config(registry.store.root)
        if not any(item.id == preset_id for item in config.model_presets):
            raise HTTPException(404, f"model preset not found: {preset_id}")
        blocker = _model_preset_delete_blocker(registry, config, preset_id)
        if blocker is not None:
            raise HTTPException(409, blocker)
        save_global_config(
            config.model_copy(
                update={
                    "model_presets": [
                        item for item in config.model_presets if item.id != preset_id
                    ]
                }
            ),
            registry.store.root,
        )
        registry.store.sync.schedule_commit(f"delete model preset {preset_id}")
        return Response(status_code=204)

    @app.post(
        "/global-state/model-presets/{preset_id}/duplicate",
        response_model=dict[str, Any],
        status_code=201,
    )
    def duplicate_model_preset(preset_id: str) -> dict[str, Any]:
        registry.store.assert_writable()
        config = load_global_config(registry.store.root)
        source = next(
            (item for item in config.model_presets if item.id == preset_id), None
        )
        if source is None:
            raise HTTPException(404, f"model preset not found: {preset_id}")
        duplicate = _copy_model_preset(
            source,
            {item.id for item in config.model_presets},
            {item.label for item in config.model_presets},
        )
        next_presets: list[ModelPreset] = []
        for item in config.model_presets:
            next_presets.append(item)
            if item.id == preset_id:
                next_presets.append(duplicate)
        try:
            save_global_config(
                config.model_copy(update={"model_presets": next_presets}),
                registry.store.root,
            )
            registry.store.sync.schedule_commit(f"duplicate model preset {preset_id}")
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {
            "state": _global_state_payload(registry.store.root),
            "preset": duplicate.metadata(),
        }

    @app.post("/global-state/model-presets/batch", response_model=dict[str, Any])
    def batch_model_presets(req: BatchModelPresetsRequest) -> dict[str, Any]:
        registry.store.assert_writable()
        config = load_global_config(registry.store.root)
        existing = {item.id: item for item in config.model_presets}
        seen: set[str] = set()
        target_ids = [
            preset_id
            for preset_id in req.ids
            if not (preset_id in seen or seen.add(preset_id))
        ]
        for preset_id in target_ids:
            if preset_id not in existing:
                raise HTTPException(
                    404, f"model preset not found: {preset_id}"
                )
        deleted: list[str] = []
        updated: list[str] = []
        created: list[dict[str, str]] = []
        skipped: list[dict[str, str]] = []

        if req.action == "delete":
            for preset_id in target_ids:
                blocker = _model_preset_delete_blocker(
                    registry, config, preset_id
                )
                if blocker is not None:
                    skipped.append({"id": preset_id, "reason": blocker})
                else:
                    deleted.append(preset_id)
            if deleted:
                next_presets = [
                    item for item in config.model_presets if item.id not in deleted
                ]
                try:
                    save_global_config(
                        config.model_copy(update={"model_presets": next_presets}),
                        registry.store.root,
                    )
                    registry.store.sync.schedule_commit(
                        f"delete {len(deleted)} model presets"
                    )
                except ValueError as exc:
                    raise HTTPException(400, str(exc)) from exc
        elif req.action == "set_status":
            if req.status is None:
                raise HTTPException(400, "status is required for set_status")
            targets = set(target_ids)
            next_presets = []
            for item in config.model_presets:
                if item.id not in targets or item.status == req.status:
                    next_presets.append(item)
                    continue
                if req.status == "compatibility":
                    if item.id == config.defaults.default_model_preset_id:
                        skipped.append(
                            {
                                "id": item.id,
                                "reason": "cannot deactivate the default model preset",
                            }
                        )
                        next_presets.append(item)
                        continue
                    if item.id == config.code_review.model_preset_id:
                        skipped.append(
                            {
                                "id": item.id,
                                "reason": "cannot deactivate the code review model preset",
                            }
                        )
                        next_presets.append(item)
                        continue
                next_presets.append(item.model_copy(update={"status": req.status}))
                updated.append(item.id)
            if updated:
                try:
                    save_global_config(
                        config.model_copy(update={"model_presets": next_presets}),
                        registry.store.root,
                    )
                    registry.store.sync.schedule_commit(
                        f"update status of {len(updated)} model presets"
                    )
                except ValueError as exc:
                    raise HTTPException(400, str(exc)) from exc
        else:
            known_ids = {item.id for item in config.model_presets}
            known_labels = {item.label for item in config.model_presets}
            targets = set(target_ids)
            next_presets = []
            for item in config.model_presets:
                next_presets.append(item)
                if item.id not in targets:
                    continue
                duplicate = _copy_model_preset(item, known_ids, known_labels)
                known_ids.add(duplicate.id)
                known_labels.add(duplicate.label)
                next_presets.append(duplicate)
                created.append({"source_id": item.id, "id": duplicate.id})
            try:
                save_global_config(
                    config.model_copy(update={"model_presets": next_presets}),
                    registry.store.root,
                )
                registry.store.sync.schedule_commit(
                    f"duplicate {len(created)} model presets"
                )
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc

        return {
            "state": _global_state_payload(registry.store.root),
            "deleted": deleted,
            "updated": updated,
            "created": created,
            "skipped": skipped,
        }

    def _require_hook_token(request: Request) -> None:
        auth = request.headers.get("Authorization", "")
        expected = f"Bearer {hook_runtime.token()}"
        if auth != expected:
            raise HTTPException(status_code=403, detail="invalid hook token")

    @app.post("/hook/ask")
    async def hook_ask(request: Request) -> JSONResponse:
        _require_hook_token(request)
        body = await request.json()
        node_id = body.get("node_id")
        payload = body.get("payload")
        if not isinstance(node_id, str) or not isinstance(payload, dict):
            raise HTTPException(400, "invalid hook payload")
        dispatcher = hook_runtime.get_ask_dispatcher(node_id)
        if dispatcher is None:
            raise HTTPException(404, f"no active session for node {node_id!r}")
        try:
            directive = await dispatcher(payload)
        except Exception as exc:  # noqa: BLE001
            logger.exception("hook_ask dispatcher failed")
            raise HTTPException(500, f"ask dispatch failed: {exc}") from exc
        return JSONResponse(content=directive)

    @app.post("/hook/session-ready")
    async def hook_session_ready(request: Request) -> JSONResponse:
        _require_hook_token(request)
        body = await request.json()
        session_id = body.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            raise HTTPException(400, "session_id required")
        hook_runtime.signal_session_ready(session_id)
        return JSONResponse({"ok": True})

    @app.post("/hook/turn-complete")
    async def hook_turn_complete(request: Request) -> JSONResponse:
        _require_hook_token(request)
        body = await request.json()
        node_id = body.get("node_id")
        if not isinstance(node_id, str) or not node_id:
            raise HTTPException(400, "node_id required")
        # node_id is inherited by every descendant of the PTY child, so it
        # names the node but proves nothing. The session id comes from the
        # Stop payload of the process that is actually stopping; without a
        # match the signal is dropped rather than trusted.
        session_id = body.get("session_id")
        owned_session = (
            session_id if isinstance(session_id, str) and session_id else None
        )

        # A subagent still running means this turn must not end: its result
        # would be discarded when the node is reaped, and its completion
        # notification could fork the conversation on a later turn. Refuse
        # the Stop and leave turn-complete unrecorded, so the CLI and the
        # backend agree the turn is still live. The budget inside
        # should_block_stop bounds this, and it is only consulted for the
        # node's own PTY: a descendant's Stop can neither end the turn nor
        # spend the budget.
        if owned_session is not None and hook_runtime.is_owned_session(
            node_id, owned_session
        ):
            # The Stop payload carries the CLI's own registry of in-flight
            # work, sampled right now. That is the authoritative answer to
            # what is still running: SubagentStop fires when a subagent
            # merely yields, and reports itself as running when it does,
            # so a ledger built from those events alone never empties.
            raw_running = body.get("running_agent_ids")
            hook_runtime.reconcile_subagents(
                node_id,
                [item for item in raw_running if isinstance(item, str) and item]
                if isinstance(raw_running, list)
                else None,
            )
            if hook_runtime.should_block_stop(node_id):
                pending = hook_runtime.running_subagents(node_id)
                logger.info(
                    "refusing turn end for node %s: %d subagent(s) still running",
                    node_id,
                    len(pending),
                )
                return JSONResponse(
                    {
                        "decision": "block",
                        "reason": _pending_subagent_reason(pending),
                    }
                )
            if hook_runtime.has_running_subagents(node_id):
                # Budget spent. Ending the turn loses those results, which
                # is the lesser harm versus holding the node open forever,
                # but it must not be silent.
                pending = hook_runtime.running_subagents(node_id)
                logger.warning(
                    "node %s is ending its turn with %d subagent(s) still "
                    "running; their results are lost",
                    node_id,
                    len(pending),
                )
                hook_runtime.note_abandoned_subagents(
                    node_id,
                    f"本轮结束时仍有 {len(pending)} 个子代理未结束"
                    f"（{', '.join(pending)}），其结果已丢失。",
                )

        accepted = hook_runtime.signal_turn_complete(node_id, owned_session)
        if not accepted:
            # Expected and harmless for a nested CLI. Logged at warning
            # because the same line is the only symptom if a CLI upgrade
            # ever stops sending session_id: the check is fail-closed, so
            # every turn would then run to the stall timeout instead.
            logger.warning(
                "refused turn-complete for node %s from unowned session %r",
                node_id,
                session_id,
            )
        return JSONResponse({"ok": True, "accepted": accepted})

    @app.post("/hook/subagent")
    async def hook_subagent(request: Request) -> JSONResponse:
        _require_hook_token(request)
        body = await request.json()
        node_id = body.get("node_id")
        agent_id = body.get("agent_id")
        phase = body.get("phase")
        if not isinstance(node_id, str) or not node_id:
            raise HTTPException(400, "node_id required")
        if not isinstance(agent_id, str) or not agent_id:
            raise HTTPException(400, "agent_id required")
        if phase not in ("start", "stop"):
            raise HTTPException(400, "phase must be 'start' or 'stop'")
        agent_type = body.get("agent_type")

        # Same credential problem as turn-complete: MINICLAW_NODE_ID is
        # inherited by every descendant of the PTY child, so a nested
        # claude's subagents would otherwise be charged to this node —
        # holding its turn open, and denying its questions, on behalf of
        # a session it does not own. Only the node's own PTY may write
        # to its ledger.
        session_id = body.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            logger.warning(
                "ignoring subagent %s for node %s: no session id",
                phase,
                node_id,
            )
            return JSONResponse({"ok": True, "accepted": False})
        if not hook_runtime.is_owned_session(node_id, session_id):
            logger.info(
                "ignoring subagent %s for node %s from unowned session %r",
                phase,
                node_id,
                session_id,
            )
            return JSONResponse({"ok": True, "accepted": False})

        if phase == "start":
            hook_runtime.record_subagent_start(
                node_id,
                agent_id,
                agent_type if isinstance(agent_type, str) else "",
            )
        else:
            # The bridge forwards the payload's own registry of in-flight
            # subagents. A SubagentStop is not proof of completion — the
            # agent may merely have yielded — so the ledger is reconciled
            # against that snapshot when one is present.
            raw_running = body.get("running_agent_ids")
            running = (
                [item for item in raw_running if isinstance(item, str) and item]
                if isinstance(raw_running, list)
                else None
            )
            hook_runtime.record_subagent_stop(node_id, agent_id, running)
        return JSONResponse({"ok": True, "accepted": True})

    @app.post("/sessions", response_model=SessionInfo)
    def create_session(req: CreateSessionRequest) -> SessionInfo:
        defaults = load_global_config(registry.store.root).defaults
        persistence_mode = req.persistence_mode or (
            ProjectPersistenceMode.EPHEMERAL
            if req.temporary
            else ProjectPersistenceMode.DURABLE
        )
        try:
            project = registry.create_project(
                cwd=(
                    None
                    if persistence_mode
                    in {
                        ProjectPersistenceMode.EPHEMERAL,
                        ProjectPersistenceMode.REMOTE,
                    }
                    else (req.cwd or os.getcwd())
                ),
                model_preset_id=(
                    req.model_preset_id
                    if "model_preset_id" in req.model_fields_set
                    else defaults.default_model_preset_id
                ),
                auto_commit=(
                    req.auto_commit
                    if "auto_commit" in req.model_fields_set
                    else defaults.auto_commit
                ),
                preferred_language=(
                    req.preferred_language
                    if "preferred_language" in req.model_fields_set
                    else defaults.preferred_language
                ),
                temporary=req.temporary,
                name=req.name,
                icon=req.icon,
                create_missing_cwd=req.create_missing_cwd,
                persistence_mode=persistence_mode,
                remote_identity=req.remote,
                remote_access=req.remote_access,
                remote_initialization=req.remote_initialization,
                remote_clone_url=req.remote_clone_url,
                concurrency=(
                    req.concurrency
                    if req.concurrency is not None
                    else defaults.concurrency
                ),
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(500, str(exc)) from exc
        return _session_info(registry, project)

    @app.get("/home", response_model=HomeLayoutResponse)
    def get_home() -> HomeLayoutResponse:
        return _home_response(registry.home_layout())

    @app.put("/home", response_model=HomeLayoutResponse)
    def put_home(req: ReplaceHomeRequest) -> HomeLayoutResponse:
        try:
            layout = HomeLayout(items=req.items)
            saved = registry.replace_home_layout(layout, base_revision=req.base_revision)
        except HomeConflictError as exc:
            raise HTTPException(409, str(exc)) from exc
        except (ValueError, ValidationError) as exc:
            raise HTTPException(400, str(exc)) from exc
        return _home_response(saved)

    @app.get("/timeline", response_model=dict[str, Any])
    def get_timeline(
        start: str,
        end: str,
        tz_offset: int = 0,
    ) -> dict[str, Any]:
        """Watched projects' derived activity plus every schedule entry.

        ``tz_offset`` is the viewer's ``Date#getTimezoneOffset()``, so a step
        that finished at 01:00 local lands on the viewer's calendar day.
        """
        try:
            return registry.timeline_snapshot(
                start=start, end=end, tz_offset_minutes=tz_offset
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.put("/timeline/watch", response_model=dict[str, Any])
    def put_timeline_watch(req: ReplaceTimelineWatchRequest) -> dict[str, Any]:
        try:
            saved = registry.replace_timeline_watch(
                TimelineWatch(
                    projects=req.projects,
                    auto_ordered=req.auto_ordered,
                    hidden_lanes=req.hidden_lanes,
                ),
                base_revision=req.base_revision,
            )
        except TimelineConflictError as exc:
            raise HTTPException(409, str(exc)) from exc
        except (ValueError, ValidationError) as exc:
            raise HTTPException(400, str(exc)) from exc
        return {
            "version": saved.version,
            "revision": saved.revision(),
            "projects": saved.projects,
            "auto_ordered": saved.auto_ordered,
            "hidden_lanes": saved.hidden_lanes,
        }

    @app.post("/schedule", response_model=dict[str, Any])
    def create_schedule_entry(req: CreateScheduleEntryRequest) -> dict[str, Any]:
        try:
            entry = registry.create_schedule_entry(req.model_dump())
        except (ValueError, ValidationError) as exc:
            raise HTTPException(400, str(exc)) from exc
        return entry.model_dump()

    @app.patch("/schedule/{entry_id}", response_model=dict[str, Any])
    def update_schedule_entry(entry_id: str, req: UpdateScheduleEntryRequest) -> dict[str, Any]:
        fields = {
            key: getattr(req, key)
            for key in req.model_fields_set
            if key != "base_updated_at"
        }
        try:
            entry = registry.update_schedule_entry(
                entry_id, fields, base_updated_at=req.base_updated_at
            )
        except ScheduleConflictError as exc:
            raise HTTPException(409, str(exc)) from exc
        except (ValueError, ValidationError) as exc:
            raise HTTPException(400, str(exc)) from exc
        if entry is None:
            raise HTTPException(404, "schedule entry not found")
        return entry.model_dump()

    @app.delete("/schedule/{entry_id}", status_code=204)
    def delete_schedule_entry(entry_id: str) -> Response:
        try:
            deleted = registry.delete_schedule_entry(entry_id)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if not deleted:
            raise HTTPException(404, "schedule entry not found")
        return Response(status_code=204)

    @app.post("/schedule/{entry_id}/dispatch", response_model=dict[str, Any])
    async def dispatch_schedule_entry(
        entry_id: str, req: DispatchScheduleEntryRequest
    ) -> dict[str, Any]:
        try:
            entry, node = registry.dispatch_schedule_entry(
                entry_id,
                planspace_id=req.planspace_id,
                new_direction_title=req.new_direction_title,
                base_updated_at=req.base_updated_at,
            )
        except KeyError as exc:
            raise HTTPException(404, "schedule entry not found") from exc
        except ScheduleConflictError as exc:
            raise HTTPException(409, str(exc)) from exc
        except (ValueError, ValidationError) as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"entry": entry.model_dump(), "node": node.model_dump()}

    @app.get("/tags", response_model=list[Tag])
    def list_tags() -> list[Tag]:
        return registry.store.list_tags()

    @app.post("/tags", response_model=Tag)
    def create_tag(req: CreateTagRequest) -> Tag:
        try:
            return registry.store.create_tag(req.name, req.color)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.patch("/tags/{tag_id}", response_model=Tag)
    def update_tag(tag_id: str, req: UpdateTagRequest) -> Tag:
        try:
            tag = registry.store.update_tag(
                tag_id,
                name=req.name if "name" in req.model_fields_set else None,
                color=req.color if "color" in req.model_fields_set else None,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if tag is None:
            raise HTTPException(404, "tag not found")
        return tag

    @app.delete("/tags/{tag_id}", status_code=204)
    def delete_tag(tag_id: str) -> Response:
        if not registry.delete_tag(tag_id):
            raise HTTPException(404, "tag not found")
        return Response(status_code=204)

    @app.get("/active-nodes", response_model=ActiveNodesResponse)
    def list_active_nodes() -> ActiveNodesResponse:
        """Nodes running, needing a human, or recently finished, workspace-wide.

        This is the initial/reconciliation snapshot for the workspace stream.
        """
        entries = collect_active_entries(registry, active_nodes_index)
        return ActiveNodesResponse(
            generated_at=time.time(),
            entries=[
                ActiveNodeEntry(
                    project_id=entry.project_id,
                    project_name=entry.project_name,
                    node_id=entry.node_id,
                    state=entry.state,
                    category=entry.category,
                    kind=entry.kind,
                    op_kind=entry.op_kind,
                    planspace_id=entry.planspace_id,
                    planspace_title=entry.planspace_title,
                    label=entry.label,
                    started_at=entry.started_at,
                    finished_at=entry.finished_at,
                    gate=ActiveNodeGate(**entry.gate) if entry.gate else None,
                )
                for entry in entries
            ],
        )

    def self_update_blockers() -> list[dict[str, str]]:
        # Only genuinely-busy nodes block an update. The sweep also reports
        # recently-finished nodes so the notification bell can list them, and
        # a done node must not hold the update back.
        blockers = {
            (entry.project_id, entry.node_id): {
                "project_id": entry.project_id,
                "project_name": entry.project_name,
                "node_id": entry.node_id,
                "state": entry.state,
            }
            for entry in collect_active_entries(registry, active_nodes_index)
            if entry.state in ACTIVE_STATES
        }
        for project, node_id in registry.finalizing_runner_nodes():
            blockers.setdefault(
                (project.id, node_id),
                {
                    "project_id": project.id,
                    "project_name": project.name,
                    "node_id": node_id,
                    "state": "finalizing",
                },
            )
        return list(blockers.values())

    def self_update_payload() -> dict[str, Any]:
        return {
            **asdict(update_checker.state()),
            "blockers": self_update_blockers(),
            "daemon": daemon_client.supervised(),
            "running_head": update_checker.running_head,
        }

    @app.get("/self-update", response_model=dict[str, Any])
    def get_self_update() -> dict[str, Any]:
        return self_update_payload()

    @app.post("/self-update/check", response_model=dict[str, Any])
    async def check_self_update() -> dict[str, Any]:
        """Fetch the source remote now, on top of the background probe."""
        try:
            await asyncio.to_thread(update_checker.check_remote)
        except UpdateError as exc:
            raise HTTPException(409, str(exc)) from exc
        sync_overview.poke()
        return await asyncio.to_thread(self_update_payload)

    @app.get("/self-update/progress", response_model=dict[str, Any])
    async def self_update_progress() -> dict[str, Any]:
        if not daemon_client.supervised():
            return {"daemon": False, "update": None}
        try:
            status = await asyncio.to_thread(daemon_client.request, "status")
        except daemon_client.DaemonError as exc:
            raise HTTPException(503, str(exc)) from exc
        return {"daemon": True, "phase": status.get("phase"), "update": status.get("update")}

    @app.get("/self-update/last-run", response_model=dict[str, Any] | None)
    def self_update_last_run() -> dict[str, Any] | None:
        return daemon_client.last_update_run(registry.store.root)

    def watch_daemon_update(update_id: str) -> None:
        """Reopen scheduling if the supervisor rejects the run before stopping us.

        A run that gets past its checks ends this process, so only a rejection
        is ever observed here.
        """
        async def watch() -> None:
            while True:
                await asyncio.sleep(1.0)
                try:
                    status = await asyncio.to_thread(daemon_client.request, "status")
                except daemon_client.DaemonError:
                    continue
                run = status.get("update") or {}
                if run.get("id") != update_id:
                    continue
                if run.get("status") not in {None, "running"}:
                    registry.cancel_self_update()
                    return

        task = asyncio.get_running_loop().create_task(watch())
        app.state.daemon_update_watch = task

    @app.post("/self-update/apply", response_model=dict[str, Any])
    async def apply_self_update() -> dict[str, Any]:
        if not registry.prepare_self_update():
            raise HTTPException(409, "已有自更新正在进行")
        applied = False
        try:
            blockers = await asyncio.to_thread(self_update_blockers)
            if blockers:
                names = ", ".join(
                    f"{entry['project_name']}/{entry['node_id'][:8]} "
                    f"({entry['state']})"
                    for entry in blockers
                )
                raise HTTPException(409, f"仍有活跃节点，无法更新：{names}")
            if daemon_client.supervised():
                # The supervisor stops this process, fast-forwards, rebuilds
                # what changed, restarts, and rolls back on failure.
                try:
                    state = await asyncio.to_thread(update_checker.preflight)
                    target = ((state.commits[-1].sha if state.commits else state.upstream)
                              if state.behind > 0 else state.head)
                    assert target is not None
                    response = await asyncio.to_thread(
                        daemon_client.request, "update", target=target,
                        running_head=update_checker.running_head,
                    )
                except UpdateError as exc:
                    raise HTTPException(409, str(exc)) from exc
                except daemon_client.DaemonError as exc:
                    raise HTTPException(503, str(exc)) from exc
                applied = True
                watch_daemon_update(str(response.get("update_id") or ""))
                return {
                    "ok": True,
                    "mode": "daemon",
                    "update_id": response.get("update_id"),
                    "old_head": state.head,
                    "new_head": target,
                    "changed_paths": [],
                    "restart_commands": [],
                    "message": "MiniClaw2 正在更新，完成后页面会自动刷新",
                }
            try:
                result = await asyncio.to_thread(
                    update_checker.apply, registry.store.root
                )
            except UpdateError as exc:
                raise HTTPException(409, str(exc)) from exc
            applied = True
        finally:
            if not applied:
                registry.cancel_self_update()
        print("MiniClaw2 已快进更新，将退出进程。", flush=True)
        if result.restart_commands:
            print("重启前请执行：", flush=True)
            for command in result.restart_commands:
                print(f"  {command}", flush=True)
        else:
            print("无需额外安装或构建步骤，可直接重启。", flush=True)
        update_checker.schedule_exit(registry.store.root)
        return {
            "ok": True,
            "mode": "exit",
            "old_head": result.old_head,
            "new_head": result.new_head,
            "changed_paths": result.changed_paths,
            "restart_commands": result.restart_commands,
            "message": "更新已完成，MiniClaw2 即将退出；按上面的命令重启，或改用 miniclaw2 daemon start 获得自动重启",
        }

    @app.get(
        "/sessions",
        response_model=list[SessionInfo],
        response_model_exclude={
            "__all__": {"node_positions", "git_positions", "lane_positions", "context_positions", "context_pins"}
        },
    )
    def list_sessions() -> list[SessionInfo]:
        return [
            _session_info(registry, project, include_positions=False)
            for project in registry.list_projects()
        ]

    @app.get("/sessions/{sid}", response_model=SessionInfo)
    def get_session(sid: str) -> SessionInfo:
        project = registry.get_project(sid)
        if project is None:
            raise HTTPException(404, "session not found")
        return _session_info(registry, project)

    @app.patch("/sessions/{sid}/archive", response_model=SessionInfo)
    async def set_session_archive(sid: str, req: ArchiveRequest) -> SessionInfo:
        try:
            if req.archived:
                project, busy = registry.archive_project(sid)
                if busy:
                    raise HTTPException(409, {"busy": busy})
            else:
                project = registry.unarchive_project(sid)
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc
        if project is None:
            raise HTTPException(404, "session not found")
        return _session_info(registry, project, include_positions=False)

    @app.post("/sessions/{sid}/hosts", response_model=SessionInfo)
    def bind_session_host(sid: str, req: BindProjectRequest) -> SessionInfo:
        project = registry.get_project(sid)
        if project is None:
            raise HTTPException(404, "session not found")
        # This is the sole mutation allowed before this host has a local path.
        try:
            project = registry.bind_project_here(
                sid,
                req.root_path,
                remote_access=req.remote,
                unverified_acknowledged=req.unverified_acknowledged,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if project is None:
            raise HTTPException(404, "session not found")
        return _session_info(registry, project)

    @app.post("/sessions/{sid}/projection/sync", response_model=dict[str, Any])
    def sync_session_projection(sid: str) -> dict[str, Any]:
        project = registry.get_project(sid)
        if project is None:
            raise HTTPException(404, "session not found")
        try:
            result = registry.sync_remote_projection(sid)
        except NonNativeProjectError as exc:
            raise HTTPException(409, str(exc)) from exc
        except RemoteProjectionBusyError as exc:
            raise HTTPException(409, str(exc)) from exc
        except (RemoteTransportError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from exc
        return {
            "ok": True,
            "file_count": result.file_count,
            "distorted_paths": list(result.distorted_paths),
            "projection_synced_at": result.binding.projection_synced_at,
        }

    @app.put("/sessions/{sid}/remote-access", response_model=SessionInfo)
    def configure_remote_access(sid: str, req: RemoteAccessConfig) -> SessionInfo:
        try:
            project = registry.configure_remote_access(sid, req)
        except KeyError as exc:
            raise HTTPException(404, "session not found") from exc
        except (NonNativeProjectError, RemoteProjectionBusyError) as exc:
            raise HTTPException(409, str(exc)) from exc
        except (ValueError, RemoteTransportError) as exc:
            raise HTTPException(400, str(exc)) from exc
        return _session_info(registry, project)

    @app.delete("/sessions/{sid}/hosts/{mid}", response_model=SessionInfo)
    async def unbind_session_host(sid: str, mid: str) -> SessionInfo:
        info = await run_in_threadpool(_unbind_session_host, sid, mid)
        await code_index.forget(sid)
        return info

    def _unbind_session_host(sid: str, mid: str) -> SessionInfo:
        project = registry.get_project(sid)
        if project is None:
            raise HTTPException(404, "session not found")
        if mid != registry.store.machine.id:
            raise HTTPException(400, "only this device's binding can be removed")
        try:
            project = registry.unbind_project_here(sid)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc
        if project is None:
            raise HTTPException(404, "session not found")
        return _session_info(registry, project)

    @app.post("/sessions/{sid}/reveal", response_model=dict[str, Any])
    def reveal_session_root(sid: str) -> dict[str, Any]:
        """Open the project directory in this machine's file manager.

        Deliberately not gated on ``read_only``: a read-only store still lets
        the human look at the tree, and a store-level write lock has nothing to
        do with whether a folder may be opened. What it *is* gated on is a local
        binding, because without one there is no directory on this machine.
        """
        project = registry.get_project(sid)
        if project is None:
            raise HTTPException(404, "session not found")
        if project.temporary:
            raise HTTPException(400, "临时项目没有持久工作目录")
        if project.persistence_mode is ProjectPersistenceMode.REMOTE:
            raise HTTPException(400, "远端项目没有可打开的本地权威目录")
        if not registry.is_native_project(project):
            raise HTTPException(409, "此设备尚未配置项目路径")
        try:
            reveal_directory(project.root_path)
        except RevealUnsupportedError as exc:
            raise HTTPException(501, str(exc)) from exc
        except RevealError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"root_path": project.root_path}

    @app.get("/sessions/{sid}/git", response_model=dict[str, Any])
    def get_git_state(sid: str) -> dict[str, Any]:
        project = registry.get_project(sid)
        if project is None:
            raise HTTPException(404, "session not found")
        if project.temporary:
            raise HTTPException(400, "临时项目不支持 Git 操作，请使用持久项目")
        status = registry.git_status(sid)
        if status is None:
            raise HTTPException(404, "session not found")
        nodes = registry.list_nodes(sid) or []
        refs = {
            sha
            for node in nodes
            for sha in (node.commit_before, node.commit_after)
            if sha
        }
        ref_timestamps: dict[str, float] = {}
        for node in nodes:
            for sha in (node.commit_before, node.commit_after):
                if sha and (sha not in ref_timestamps or node.created_at < ref_timestamps[sha]):
                    ref_timestamps[sha] = node.created_at
        commits = commit_graph(
            project.root_path,
            refs,
            registry.store.read_git_aliases(sid),
            ref_timestamps,
            status,
            {
                mid: payload["head"]
                for mid, payload in registry.store.read_host_heads(sid).items()
                if mid != registry.store.machine.id
            },
        )
        return {"status": asdict(status), "commits": [asdict(item) for item in commits]}

    @app.get("/sessions/{sid}/git/diff", response_model=dict[str, Any])
    def get_working_tree_diff(sid: str) -> dict[str, Any]:
        project = registry.get_project(sid)
        if project is None:
            raise HTTPException(404, "session not found")
        if project.temporary:
            raise HTTPException(400, "临时项目不支持 Git 差异查看")
        require_native_project(sid)
        # The temporary index is seeded from HEAD. If HEAD moves while it is
        # populated, that tree must not be paired with either commit state.
        for _attempt in range(WORKING_TREE_DIFF_CAPTURE_ATTEMPTS):
            captured_at = time.time()
            base_tree = git_head(project.root_path) or GIT_EMPTY_TREE_SHA
            head_tree = write_tree_snapshot(project.root_path)
            if head_tree is None:
                raise HTTPException(500, "无法捕获当前 Git working tree")
            if (git_head(project.root_path) or GIT_EMPTY_TREE_SHA) != base_tree:
                continue
            return build_diff_artifact(
                project.root_path,
                base_tree=base_tree,
                head_tree=head_tree,
                started_at=captured_at,
                ended_at=captured_at,
                concurrent_node_ids=[],
            )
        raise HTTPException(409, "Git HEAD 在捕获 working tree 时持续变化，请重试")

    @app.post("/sessions/{sid}/git/commit", response_model=dict[str, Any])
    async def git_commit(sid: str, req: GitCommitRequest) -> dict[str, Any]:
        project = registry.get_project(sid)
        if project is None:
            raise HTTPException(404, "session not found")
        try:
            node = registry.spawn_git_op(sid, "commit", message=req.message)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if node is None:
            raise HTTPException(409, "project unavailable")
        return {"node": node.model_dump()}

    @app.post("/sessions/{sid}/git/review", response_model=dict[str, Any])
    async def git_review(
        sid: str,
        req: GitReviewRequest | None = None,
    ) -> dict[str, Any]:
        project = registry.get_project(sid)
        if project is None:
            raise HTTPException(404, "session not found")
        try:
            node = await registry.spawn_code_review(
                sid, planspace_id=req.planspace_id if req else None
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if node is None:
            raise HTTPException(409, "project unavailable")
        return {"node": node.model_dump()}

    @app.post("/sessions/{sid}/git/pull", response_model=dict[str, Any])
    async def git_pull(sid: str) -> dict[str, Any]:
        project = registry.get_project(sid)
        if project is None:
            raise HTTPException(404, "session not found")
        require_native_project(sid)
        if not registry.quiescent(sid):
            raise HTTPException(409, "project must be idle before pulling")
        try:
            node = registry.spawn_git_op(sid, "pull")
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if node is None:
            raise HTTPException(409, "project unavailable")
        return {"node": node.model_dump()}

    @app.post("/sessions/{sid}/git/push", response_model=dict[str, Any])
    async def git_push(sid: str) -> dict[str, Any]:
        project = registry.get_project(sid)
        if project is None:
            raise HTTPException(404, "session not found")
        require_native_project(sid)
        try:
            result = await registry.git_push(sid)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if result is None:
            raise HTTPException(404, "session not found")
        status, error = result
        if error is not None:
            raise HTTPException(409, error)
        return {"status": asdict(status)}

    @app.patch("/sessions/{sid}", response_model=SessionInfo)
    def rename_session(sid: str, req: RenameSessionRequest) -> SessionInfo:
        try:
            project = registry.rename_project(sid, req.name)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if project is None:
            raise HTTPException(404, "session not found")
        return _session_info(registry, project)

    @app.patch("/sessions/{sid}/icon", response_model=SessionInfo)
    def update_session_icon(sid: str, req: ProjectIcon) -> SessionInfo:
        try:
            project = registry.update_project_icon(sid, req)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if project is None:
            raise HTTPException(404, "session not found")
        return _session_info(registry, project, include_positions=False)

    @app.patch("/sessions/{sid}/tags", response_model=SessionInfo)
    def update_session_tags(
        sid: str,
        req: UpdateSessionTagsRequest,
    ) -> SessionInfo:
        project = registry.update_project_tags(sid, req.tag_ids)
        if project is None:
            raise HTTPException(404, "session not found")
        return _session_info(registry, project)

    @app.patch("/sessions/{sid}/preferences", response_model=SessionInfo)
    async def update_session_preferences(
        sid: str,
        req: UpdateSessionPreferencesRequest,
    ) -> SessionInfo:
        kwargs: dict[str, Any] = {}
        if "preferred_language" in req.model_fields_set:
            kwargs["preferred_language"] = req.preferred_language
        if "concurrency" in req.model_fields_set:
            if req.concurrency is None:
                raise HTTPException(422, "concurrency must be a positive integer")
            kwargs["concurrency"] = req.concurrency
        try:
            project = registry.update_project_preferences(sid, **kwargs)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if project is None:
            raise HTTPException(404, "session not found")
        return _session_info(registry, project)

    @app.patch("/sessions/{sid}/node-layout", response_model=SessionInfo)
    def update_node_layout(sid: str, req: UpdateNodeLayoutRequest) -> SessionInfo:
        try:
            project = registry.update_node_layout(sid, req.updates, remove=req.remove, only_missing=req.only_missing)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        if project is None:
            raise HTTPException(404, "session not found")
        return _session_info(registry, project)

    @app.patch("/sessions/{sid}/git-layout", response_model=SessionInfo)
    def update_git_layout(sid: str, req: UpdateGitLayoutRequest) -> SessionInfo:
        try:
            project = registry.update_git_layout(sid, req.updates, remove=req.remove)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        if project is None:
            raise HTTPException(404, "项目不存在")
        return _session_info(registry, project)

    @app.patch("/sessions/{sid}/lane-layout", response_model=SessionInfo)
    def update_lane_layout(sid: str, req: UpdateLaneLayoutRequest) -> SessionInfo:
        try:
            project = registry.update_lane_layout(sid, req.updates, remove=req.remove)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        if project is None:
            raise HTTPException(404, "项目不存在")
        return _session_info(registry, project)

    @app.patch("/sessions/{sid}/context-layout", response_model=SessionInfo)
    def update_context_layout(sid: str, req: UpdateContextLayoutRequest) -> SessionInfo:
        try:
            project = registry.update_context_layout(
                sid,
                req.updates,
                remove=req.remove,
                pin=req.pin,
                unpin=req.unpin,
            )
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        if project is None:
            raise HTTPException(404, "项目不存在")
        return _session_info(registry, project)

    @app.patch("/sessions/{sid}/planspace-view", response_model=dict[str, Any])
    def update_planspace_view(
        sid: str,
        req: UpdatePlanspaceViewRequest,
    ) -> dict[str, Any]:
        project = registry.update_planspace_view(sid, req.planspaces)
        if project is None:
            raise HTTPException(404, "session not found")
        return describe_project_contextspace(project, store_root=registry.store.root)

    @app.delete("/sessions/{sid}")
    async def delete_session(sid: str) -> dict[str, bool]:
        # In the threadpool, exactly as when this endpoint was synchronous;
        # only the cache cleanup below needs the loop.
        if not await run_in_threadpool(registry.delete_project, sid):
            raise HTTPException(404, "session not found")
        await code_index.forget(sid)
        node_search_index.forget_project(sid)
        return {"ok": True}

    @app.get("/sessions/{sid}/contextspace", response_model=dict[str, Any])
    def get_session_contextspace(sid: str) -> dict[str, Any]:
        project = registry.get_project(sid)
        if project is None:
            raise HTTPException(404, "session not found")
        return describe_project_contextspace(project, store_root=registry.store.root)

    @app.get("/sessions/{sid}/files", response_model=dict[str, Any])
    def get_session_file(sid: str, role: str) -> dict[str, Any]:
        project = registry.get_project(sid)
        if project is None:
            raise HTTPException(404, "session not found")
        if role != "context":
            raise HTTPException(400, "role must be 'context'")
        require_native_project(sid)
        result = read_project_context(project)
        if result is None:
            raise HTTPException(404, "file not found")
        return result

    def _project_root(sid: str) -> Path:
        """The bound project root, failing the way the file endpoints do."""
        project = registry.get_project(sid)
        if project is None:
            raise HTTPException(404, "session not found")
        require_native_project(sid)
        return Path(project.root_path)

    @app.post("/sessions/{sid}/files/resolve", response_model=dict[str, Any])
    def resolve_session_link(sid: str, req: ResolveLinkRequest) -> dict[str, Any]:
        """Say what a Markdown link points at: read it, reveal it, or neither.

        The browser cannot answer this - it does not know the base directory,
        whether the target exists, or where the project ends. Returning one
        verdict keeps the frontend from probing with three separate requests.
        """
        root = _project_root(sid)
        base = (
            LinkBase(kind=req.base.kind, path=req.base.path)
            if req.base is not None
            else None
        )
        verdict = resolve_markdown_href(root, base, req.href)
        return {
            "verdict": verdict.verdict,
            "path": verdict.path,
            "relative_path": verdict.relative_path,
            "reason": verdict.reason,
        }

    @app.get("/sessions/{sid}/files/read", response_model=dict[str, Any])
    def read_session_markdown(sid: str, path: str) -> dict[str, Any]:
        """Return the text of a Markdown file inside the project root.

        This re-runs the whole verdict rather than trusting what the client
        learned from ``/files/resolve``. It has to: a client may call this
        endpoint directly, and even a well-behaved one races against a path
        being swapped for a symlink between the two calls. This is the only
        place where "may these bytes leave the machine" is decided, so the
        check has to be self-sufficient.
        """
        root = _project_root(sid)
        if Path(path).is_absolute():
            # The verdict below would refuse these anyway once they resolve
            # outside the root, but refusing here keeps the reason honest and
            # stops the endpoint being used to probe for existence.
            raise HTTPException(403, "path must be relative to the project root")
        verdict = resolve_markdown_href(root, LinkBase(kind="project-root"), path)
        if verdict.verdict == "missing":
            raise HTTPException(404, verdict.reason or "file not found")
        if verdict.verdict != "markdown" or verdict.path is None:
            raise HTTPException(403, "只能读取项目内的 Markdown 文件")
        try:
            # Read to the cap and one character past it, rather than reading
            # the file and slicing. A generated multi-gigabyte .md file would
            # otherwise be decoded whole into memory to produce half a
            # megabyte of response. TextIOWrapper.read(n) is bounded in
            # *characters* and its incremental decoder carries a partial
            # multi-byte sequence across reads, so the split never manufactures
            # a replacement character of its own.
            with open(verdict.path, encoding="utf-8", errors="replace") as handle:
                content = handle.read(MARKDOWN_READ_CAP)
                truncated = handle.read(1) != ""
        except OSError as exc:
            raise HTTPException(400, f"读取文件失败：{exc}") from exc
        return {
            "path": verdict.relative_path,
            "absolute_path": verdict.path,
            "text": content,
            "truncated": truncated,
        }

    # ── code reading ───────────────────────────────────────────────────

    def require_code_reading_project(sid: str) -> Path:
        """The bound root of a project the reading page may read.

        Not ``require_native``: that also demands a writable store, and a
        read-only store (say, a newer schema on disk) must still be readable.
        """
        project = registry.get_project(sid)
        if project is None:
            raise HTTPException(404, "session not found")
        if not _code_reading_available(registry, project):
            raise HTTPException(400, "代码阅读仅支持本机绑定的项目")
        return Path(project.root_path)

    def _code_error(exc: CodeFileError) -> HTTPException:
        return HTTPException(exc.status, exc.detail)

    @app.get("/sessions/{sid}/code/tree", response_model=dict[str, Any])
    async def get_code_tree(sid: str) -> dict[str, Any]:
        root = require_code_reading_project(sid)
        entries, is_git, truncated = await asyncio.to_thread(list_code_tree, root)
        return {
            "root_name": root.name,
            "is_git": is_git,
            "truncated": truncated,
            "files": [
                {"path": e.path, "size": e.size, **({"directory": True} if e.directory else {})}
                for e in entries
            ],
        }

    @app.get("/sessions/{sid}/code/file", response_model=dict[str, Any])
    async def get_code_file(sid: str, path: str) -> dict[str, Any]:
        root = require_code_reading_project(sid)
        try:
            return await asyncio.to_thread(read_code_file, root, path)
        except CodeFileError as exc:
            raise _code_error(exc) from exc

    @app.get("/sessions/{sid}/code/index", response_model=dict[str, Any])
    def get_code_index(sid: str) -> dict[str, Any]:
        require_code_reading_project(sid)
        return code_index.status(sid)

    @app.post("/sessions/{sid}/code/index", response_model=dict[str, Any])
    async def ensure_code_index(
        sid: str, req: CodeIndexRequest | None = None
    ) -> dict[str, Any]:
        root = require_code_reading_project(sid)
        return await code_index.ensure(sid, root, req.prioritize if req else [])

    @app.get("/sessions/{sid}/code/analysis")
    async def get_code_analysis(sid: str, path: str, request: Request) -> Response:
        """The pre-compressed analysis of one Python file.

        202 means "not analysed yet" — the client adds the path to its next
        ``POST /code/index`` priority list. The bytes are stored gzipped and
        sent as such; GZipMiddleware passes a response that already carries
        ``Content-Encoding`` through untouched.
        """
        root = require_code_reading_project(sid)
        try:
            resolved, relative = await asyncio.to_thread(resolve_visible_code_path, root, path)
        except CodeFileError as exc:
            raise _code_error(exc) from exc
        if not is_python_path(relative):
            raise HTTPException(404, "只有 Python 文件有分析结果")
        try:
            size = resolved.stat().st_size
        except OSError as exc:
            raise HTTPException(404, "文件不存在") from exc
        if size > CODE_ANALYSIS_CAP:
            return JSONResponse(status_code=404, content={"skipped": "too_large", "detail": "文件过大，未做分析"})
        data = await asyncio.to_thread(code_index.read_result, sid, relative)
        if data is None:
            return JSONResponse(status_code=202, content={"pending": True})
        # The whole result, not its source hash: phase 2 rewrites a file's
        # targets and hovers when only a module it imports changed.
        digest = (await asyncio.to_thread(hashlib.sha256, data)).hexdigest()
        etag = f'"{ANALYZER_VERSION}-{digest}"'
        headers = {"ETag": etag, "Cache-Control": "no-cache"}
        if request.headers.get("if-none-match") == etag:
            return Response(status_code=304, headers=headers)
        return Response(
            content=data,
            media_type="application/json",
            headers={**headers, "Content-Encoding": "gzip"},
        )

    @app.post("/sessions/{sid}/files/reveal", response_model=dict[str, Any])
    def reveal_session_path(sid: str, req: RevealPathRequest) -> dict[str, Any]:
        """Show any local path in the file manager, without opening it.

        Unlike the read endpoint this accepts paths outside the project. It
        can afford to: a file is only *selected* (``open -R`` and friends), so
        nothing is read, returned, or executed. The native-project guard stays
        because an unbound project has no local context to speak of.
        """
        _project_root(sid)
        try:
            resolved = reveal_path(req.path)
        except RevealUnsupportedError as exc:
            raise HTTPException(501, str(exc)) from exc
        except RevealError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"path": resolved}

    @app.post("/sessions/{sid}/context/init", response_model=dict[str, Any])
    async def init_project_context(sid: str) -> dict[str, Any]:
        project = registry.get_project(sid)
        if project is None:
            raise HTTPException(404, "session not found")
        require_execution_project(sid)
        if project.persistence_mode is ProjectPersistenceMode.REMOTE:
            raise HTTPException(400, "远端 CONTEXT 请通过 Codex 执行任务维护，不能改写本机投影")
        if registry.is_running(sid):
            raise HTTPException(409, "turn in progress")
        try:
            start_context_task(
                project,
                mode="init",
                on_status=lambda status: registry.broadcast_project(
                    project.id,
                    ContextRefreshUpdated(
                        project_id=project.id,
                        context_refresh=status,
                    ).model_dump(),
                ),
            )
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return describe_project_contextspace(project, store_root=registry.store.root)

    @app.post("/sessions/{sid}/context/refresh", response_model=dict[str, Any])
    async def refresh_project_context(sid: str) -> dict[str, Any]:
        project = registry.get_project(sid)
        if project is None:
            raise HTTPException(404, "session not found")
        require_execution_project(sid)
        if project.persistence_mode is ProjectPersistenceMode.REMOTE:
            raise HTTPException(400, "远端 CONTEXT 请通过 Codex 执行任务维护，不能改写本机投影")
        if registry.is_running(sid):
            raise HTTPException(409, "turn in progress")
        try:
            start_context_task(
                project,
                mode="refresh",
                on_status=lambda status: registry.broadcast_project(
                    project.id,
                    ContextRefreshUpdated(
                        project_id=project.id,
                        context_refresh=status,
                    ).model_dump(),
                ),
            )
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return describe_project_contextspace(project, store_root=registry.store.root)

    @app.post("/sessions/{sid}/planspaces/blank", response_model=dict[str, Any])
    async def create_blank_planspace(
        sid: str,
        req: CreateBlankPlanspaceRequest,
    ) -> dict[str, Any]:
        project = registry.get_project(sid)
        if project is None:
            raise HTTPException(404, "session not found")
        if _context_task_running(project.id):
            raise HTTPException(409, "context refresh in progress")
        if not req.seed.strip():
            raise HTTPException(400, "seed must be non-empty")
        try:
            result = registry.create_blank_planspace(
                sid,
                title=(req.title or "").strip(),
                seed=req.seed,
                mode=req.mode,
                model_preset_id=req.model_preset_id,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if result is None:
            raise HTTPException(409, "project runtime is unavailable")
        node = result.node
        contextspace = describe_project_contextspace(
            project, store_root=registry.store.root
        )
        contextspace["node_id"] = node.id
        contextspace["planspace_id"] = node.planspace_id
        contextspace["binding_id"] = contextspace.get("resolved_binding_id")
        return contextspace

    @app.patch("/sessions/{sid}/planspaces/{planspace_id}/mode", response_model=dict[str, Any])
    async def update_planspace_mode(
        sid: str,
        planspace_id: str,
        req: UpdatePlanspaceModeRequest,
    ) -> dict[str, Any]:
        project = registry.get_project(sid)
        if project is None:
            raise HTTPException(404, "session not found")
        try:
            mode = registry.update_planspace_mode(sid, planspace_id, req.mode)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if mode is None:
            raise HTTPException(404, "session not found")
        return describe_project_contextspace(project, store_root=registry.store.root)

    @app.patch(
        "/sessions/{sid}/planspaces/{planspace_id}/archive",
        response_model=dict[str, Any],
    )
    async def set_planspace_archive(
        sid: str,
        planspace_id: str,
        req: ArchiveRequest,
    ) -> dict[str, Any]:
        project = registry.get_project(sid)
        if project is None:
            raise HTTPException(404, "session not found")
        try:
            updated, busy = registry.set_planspace_archive(
                sid,
                planspace_id,
                archived=req.archived,
            )
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if busy:
            raise HTTPException(409, {"busy": busy})
        if not updated:
            raise HTTPException(404, "planspace not found")
        return describe_project_contextspace(project, store_root=registry.store.root)

    @app.delete("/sessions/{sid}/planspaces/{planspace_id}", response_model=dict[str, Any])
    async def delete_planspace(sid: str, planspace_id: str) -> dict[str, Any]:
        project = registry.get_project(sid)
        if project is None:
            raise HTTPException(404, "session not found")
        if _context_task_running(project.id):
            raise HTTPException(409, "context refresh in progress")
        try:
            deleted, busy = registry.delete_planspace(sid, planspace_id)
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if busy:
            raise HTTPException(409, {"busy": busy})
        if not deleted:
            raise HTTPException(404, "planspace not found")
        return describe_project_contextspace(project, store_root=registry.store.root)

    @app.get(
        "/sessions/{sid}/planspaces/{planspace_id}/template-instances",
        response_model=list[dict[str, Any]],
    )
    def list_template_instances_endpoint(
        sid: str,
        planspace_id: str,
    ) -> list[dict[str, Any]]:
        project = registry.get_project(sid)
        if project is None:
            raise HTTPException(404, "session not found")
        try:
            return read_template_instances(
                project,
                planspace_id,
                store_root=registry.store.root,
            )
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.delete(
        "/sessions/{sid}/planspaces/{planspace_id}/template-instances/{instance_id}",
        response_model=dict[str, Any],
    )
    async def delete_template_instance_endpoint(
        sid: str,
        planspace_id: str,
        instance_id: str,
    ) -> dict[str, Any]:
        project = registry.get_project(sid)
        if project is None:
            raise HTTPException(404, "session not found")
        if _context_task_running(project.id):
            raise HTTPException(409, "context refresh in progress")
        try:
            deleted, blockers, removed = registry.delete_template_instance(
                sid,
                planspace_id,
                instance_id,
            )
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if blockers:
            raise HTTPException(409, {"blockers": blockers})
        if not deleted:
            raise HTTPException(404, "template instance not found")
        return {"ok": True, "removed_node_ids": removed}

    @app.post("/sessions/{sid}/virtuals", response_model=dict[str, Any])
    async def create_virtual(
        sid: str,
        req: CreateVirtualRequest,
    ) -> dict[str, Any]:
        project = registry.get_project(sid)
        if project is None:
            raise HTTPException(404, "session not found")
        if _context_task_running(project.id):
            raise HTTPException(409, "context refresh in progress")
        try:
            node = registry.create_virtual(
                sid,
                prompt_draft=req.prompt_draft,
                category=req.category,
                subtype=req.subtype,
                brief=req.brief,
                review_target=req.review_target,
                motivation=req.motivation,
                scheduled_deps=req.scheduled_deps,
                pending_extra_principles=req.pending_extra_principles,
                pending_extra_skills=req.pending_extra_skills,
                qa_mode=bool(req.qa_mode),
                diff_review=bool(req.diff_review),
                artifact_mode=req.artifact_mode,
                artifact_spec=req.artifact_spec,
                agent_op_kind=req.agent_op_kind,
                model_preset_id=req.model_preset_id,
                planspace_id=req.planspace_id,
                parent_node_id=req.parent_node_id,
                resume_from_node_id=req.resume_from_node_id,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if node is None:
            raise HTTPException(409, "project is busy")
        return {"ok": True, "node_id": node.id, "node": node.model_dump()}

    @app.delete("/sessions/{sid}/virtuals/{vid}", status_code=204)
    async def delete_virtual(sid: str, vid: str) -> Response:
        project = registry.get_project(sid)
        if project is None:
            raise HTTPException(404, "session not found")
        if _context_task_running(project.id):
            raise HTTPException(409, "context refresh in progress")
        try:
            deleted, blockers = registry.delete_virtual(sid, vid)
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if blockers:
            raise HTTPException(409, {"blockers": blockers})
        if not deleted:
            raise HTTPException(404, "virtual not found")
        return Response(status_code=204)

    @app.post(
        "/sessions/{sid}/virtuals/{vid}/promote", response_model=dict[str, Any]
    )
    async def promote_virtual(sid: str, vid: str) -> dict[str, Any]:
        project = registry.get_project(sid)
        if project is None:
            raise HTTPException(404, "session not found")
        require_execution_project(sid)
        if _context_task_running(project.id):
            raise HTTPException(409, "context refresh in progress")
        result = registry.promote_virtual_result(sid, vid)
        node = result.node
        if node is None:
            detail: dict[str, Any] = {
                "code": result.code or "promotion_conflict",
                "message": result.message or "Virtual node cannot be promoted.",
            }
            if result.blockers:
                detail["blockers"] = list(result.blockers)
            raise HTTPException(409, detail)
        return {
            "ok": True,
            "node_id": node.id,
            "node": node.model_dump(),
            "already_promoted": result.code == "already_promoted",
        }

    @app.patch(
        "/sessions/{sid}/virtuals/{vid}", response_model=dict[str, Any]
    )
    async def update_virtual(
        sid: str,
        vid: str,
        req: UpdateVirtualRequest,
    ) -> dict[str, Any]:
        project = registry.get_project(sid)
        if project is None:
            raise HTTPException(404, "session not found")
        if _context_task_running(project.id):
            raise HTTPException(409, "context refresh in progress")
        kwargs: dict[str, Any] = {}
        for field in req.model_fields_set:
            kwargs[field] = getattr(req, field)
        try:
            node = registry.update_virtual(sid, vid, **kwargs)
        except PlanspaceModePreconditionError as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if node is None:
            if registry.get_node(sid, vid) is None:
                raise HTTPException(404, "virtual not found")
            raise HTTPException(409, "node is not an editable virtual or project is busy")
        return {"ok": True, "node_id": node.id, "node": node.model_dump()}

    @app.post("/sessions/{sid}/context/cancel", response_model=dict[str, Any])
    async def cancel_project_context(sid: str) -> dict[str, Any]:
        project = registry.get_project(sid)
        if project is None:
            raise HTTPException(404, "session not found")
        require_native_project(sid)
        await cancel_context_task(project.id)
        return describe_project_contextspace(project, store_root=registry.store.root)

    @app.get("/sessions/{sid}/nodes", response_model=list[dict[str, Any]])
    def list_nodes(sid: str) -> list[dict[str, Any]]:
        nodes = registry.list_nodes(sid)
        if nodes is None:
            raise HTTPException(404, "session not found")
        return [node_list_projection(node) for node in nodes]

    @app.get("/sessions/{sid}/search", response_model=dict[str, Any])
    def search_nodes(sid: str, q: str = "", limit: int = 200) -> dict[str, Any]:
        """Nodes whose preview or plain-text responses contain every term.

        Same visibility as ``GET /nodes``: archived lanes are left out, so a
        hit always names a node the canvas can select.
        """
        nodes = registry.list_nodes(sid)
        if nodes is None:
            raise HTTPException(404, "session not found")
        context_root = contextspace_root(registry.store.root)
        titles: dict[str, str | None] = {}
        for node in nodes:
            if node.planspace_id and node.planspace_id not in titles:
                try:
                    titles[node.planspace_id] = planspace_display_title(
                        context_root, node.planspace_id
                    )
                except Exception:  # noqa: BLE001
                    titles[node.planspace_id] = None
        return node_search_index.search(
            registry.store,
            sid,
            nodes,
            q,
            limit=max(1, min(limit, 500)),
            planspace_titles=titles,
        )

    @app.get("/sessions/{sid}/nodes/{nid}", response_model=dict[str, Any])
    def get_node(sid: str, nid: str) -> dict[str, Any]:
        if registry.get_project(sid) is None:
            raise HTTPException(404, "session not found")
        node = registry.get_node(sid, nid)
        if node is None:
            raise HTTPException(404, "node not found")
        return node.model_dump()

    @app.get("/sessions/{sid}/nodes/{nid}/events", response_model=list[EventRecord])
    def get_node_events(sid: str, nid: str, since_seq: int = 0) -> list[EventRecord]:
        records = registry.replay_node_events(sid, nid, since_seq)
        if records is None:
            if registry.get_project(sid) is None:
                raise HTTPException(404, "session not found")
            raise HTTPException(404, "node not found")
        return [EventRecord(**record) for record in records]

    @app.post("/sessions/{sid}/nodes/{nid}/rerun", response_model=dict[str, Any])
    async def rerun_node(sid: str, nid: str) -> dict[str, Any]:
        project = registry.get_project(sid)
        if project is None:
            raise HTTPException(404, "session not found")
        if _context_task_running(project.id):
            raise HTTPException(409, "context refresh in progress")
        try:
            node = registry.rerun_node(sid, nid)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if node is None:
            if registry.get_node(sid, nid) is None:
                raise HTTPException(404, "node not found")
            raise HTTPException(409, "cannot rerun this node")
        return {"ok": True, "node_id": node.id, "node": node.model_dump()}

    @app.post("/sessions/{sid}/nodes/{nid}/dequeue", response_model=dict[str, Any])
    async def dequeue_node(sid: str, nid: str) -> dict[str, Any]:
        project = registry.get_project(sid)
        if project is None:
            raise HTTPException(404, "session not found")
        if _context_task_running(project.id):
            raise HTTPException(409, "context refresh in progress")
        node = registry.dequeue_node(sid, nid)
        if node is None:
            if registry.get_node(sid, nid) is None:
                raise HTTPException(404, "node not found")
            raise HTTPException(
                409,
                "node must be unscheduled, queued, and in a manual planspace",
            )
        return {"ok": True, "node_id": node.id, "node": node.model_dump()}

    @app.get("/sessions/{sid}/nodes/{nid}/diff", response_model=NodeDiffResponse)
    def get_node_diff(sid: str, nid: str) -> NodeDiffResponse:
        project = registry.get_project(sid)
        if project is None:
            raise HTTPException(404, "session not found")
        if project.temporary:
            raise HTTPException(400, "临时项目不支持 Git 差异查看")
        require_native_project(sid)
        node = registry.get_node(sid, nid)
        if node is None:
            raise HTTPException(404, "node not found")
        diff = node_diff(project.root_path, node.commit_before, node.commit_after)
        return NodeDiffResponse(kind=diff.kind, text=diff.text, error=diff.error)

    @app.get(
        "/sessions/{sid}/nodes/{nid}/reviewed-diff",
        response_model=NodeDiffResponse,
    )
    def get_reviewed_diff(sid: str, nid: str) -> NodeDiffResponse:
        if registry.get_project(sid) is None:
            raise HTTPException(404, "session not found")
        node = registry.get_node(sid, nid)
        if node is None:
            raise HTTPException(404, "node not found")
        path = registry.store.node_dir(sid, nid) / "reviewed-diff.patch"
        if not path.exists():
            raise HTTPException(404, "review snapshot not yet written")
        return NodeDiffResponse(kind="patch", text=path.read_text(encoding="utf-8"))

    @app.get("/sessions/{sid}/nodes/{nid}/preview", response_model=dict[str, Any])
    def get_node_preview(sid: str, nid: str) -> dict[str, Any]:
        if registry.get_project(sid) is None:
            raise HTTPException(404, "session not found")
        if registry.get_node(sid, nid) is None:
            raise HTTPException(404, "node not found")
        text = registry.store.read_node_preview(sid, nid)
        if text is None:
            raise HTTPException(404, "preview not yet written")
        return {"text": text}

    @app.get(
        "/sessions/{sid}/nodes/{nid}/paths",
        response_model=NodePathsResponse,
    )
    def get_node_paths(sid: str, nid: str) -> NodePathsResponse:
        """Absolute paths for handing this node's output to another project.

        Unlike `/reveal`, this needs no local project binding: the store lives
        under `$MINICLAW_HOME` regardless of whether the workspace is bound on
        this device. It reports where the files would be, so a path stays
        copyable before the preview exists.
        """
        if registry.get_project(sid) is None:
            raise HTTPException(404, "session not found")
        node = registry.get_node(sid, nid)
        if node is None:
            raise HTTPException(404, "node not found")
        node_dir = registry.store.node_dir(sid, nid)
        artifacts_dir = stored_artifacts_dir(registry.store, sid, nid)
        return NodePathsResponse(
            node_dir=str(node_dir),
            preview_path=str(node_dir / "preview.json"),
            artifacts_dir=str(artifacts_dir),
            artifact_paths={
                ref.name: str(artifacts_dir / ref.name)
                for ref in node.artifacts
                if ref.status == "published"
            },
        )

    @app.get(
        "/sessions/{sid}/nodes/{nid}/artifacts/{name}",
        response_model=None,
    )
    def get_node_artifact(
        sid: str,
        nid: str,
        name: str,
        raw: bool = False,
    ) -> Response | dict[str, Any]:
        if registry.get_project(sid) is None:
            raise HTTPException(404, "session not found")
        node = registry.get_node(sid, nid)
        if node is None:
            raise HTTPException(404, "node not found")
        artifact = next(
            (
                ref
                for ref in node.artifacts
                if ref.status == "published" and ref.name == name
            ),
            None,
        )
        if artifact is None:
            raise HTTPException(404, "published artifact not found")
        path = stored_artifact_path(registry.store, sid, nid, artifact.name)
        try:
            content = path.read_bytes()
        except OSError as exc:
            raise HTTPException(404, "artifact content not found") from exc

        if not raw:
            inline = content[:INLINE_TEXT_CAP]
            return {
                "name": artifact.name,
                "text": inline.decode("utf-8", errors="replace"),
                "bytes": artifact.bytes,
                "mtime": artifact.mtime,
                "sha256": artifact.sha256,
                "truncated": len(content) > INLINE_TEXT_CAP,
            }

        suffix = Path(artifact.name).suffix
        content_type = {
            ".html": "text/html; charset=utf-8",
            ".md": "text/plain; charset=utf-8",
            ".json": "application/json",
            ".svg": "image/svg+xml",
        }.get(suffix)
        if content_type is None:
            raise HTTPException(404, "published artifact type is not supported")
        headers = {"X-Content-Type-Options": "nosniff"}
        if suffix == ".html":
            headers["Content-Security-Policy"] = (
                "sandbox allow-scripts; connect-src 'none'"
            )
        elif suffix == ".svg":
            headers["Content-Security-Policy"] = (
                "sandbox; default-src 'none'; style-src 'unsafe-inline'; "
                "img-src data:; font-src data:; base-uri 'none'; form-action 'none'"
            )
            headers["Content-Disposition"] = (
                f"attachment; filename*=UTF-8''{quote(artifact.name, safe='')}"
            )
            headers["Referrer-Policy"] = "no-referrer"
        headers["Content-Type"] = content_type
        return Response(content=content, headers=headers)

    @app.get("/sessions/{sid}/context-bundles", response_model=dict[str, dict[str, Any] | None])
    def get_context_bundles(
        sid: str, node_ids: list[str] | None = Query(default=None),
    ) -> dict[str, dict[str, Any] | None]:
        nodes = registry.list_nodes(sid)
        if nodes is None:
            raise HTTPException(404, "session not found")
        requested = set(node_ids) if node_ids is not None else None
        return {
            node.id: load_context_bundle_sources_for_node(node, store_root=registry.store.root)
            for node in nodes
            if node.kind != NodeKind.OP
            and node.state in TERMINAL_NODE_STATES
            and (node.context_bundle_id or node.context_bundle_path)
            and (requested is None or node.id in requested)
        }

    @app.get("/sessions/{sid}/nodes/{nid}/context-bundle", response_model=dict[str, Any])
    def get_node_context_bundle(sid: str, nid: str) -> dict[str, Any]:
        if registry.get_project(sid) is None:
            raise HTTPException(404, "session not found")
        node = registry.get_node(sid, nid)
        if node is None:
            raise HTTPException(404, "node not found")
        bundle = load_context_bundle_for_node(node, store_root=registry.store.root)
        if bundle is None:
            raise HTTPException(404, "context bundle not found")
        return bundle

    @app.get("/templates", response_model=list[TemplateSummary])
    def list_templates_endpoint() -> list[TemplateSummary]:
        return [
            TemplateSummary(**s.metadata())
            for s in list_templates(registry.store.root)
        ]

    @app.get("/templates/{name}", response_model=TemplateDetail)
    def get_template(name: str) -> TemplateDetail:
        try:
            template = load_template(name, store_root=registry.store.root)
        except TemplateError as exc:
            raise HTTPException(404, str(exc)) from exc
        return TemplateDetail(**_template_detail_payload(template))

    @app.post("/templates/{name}/run", response_model=SessionInfo)
    async def run_template(name: str, req: TemplateRunRequest) -> SessionInfo:
        try:
            project, _ = launch_template(name, req.model_preset_id, registry)
        except TemplateError as exc:
            raise HTTPException(400, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(500, str(exc)) from exc
        return _session_info(registry, project)

    @app.get("/user-templates", response_model=list[TemplateSummary])
    def list_user_templates_endpoint() -> list[TemplateSummary]:
        return [
            TemplateSummary(**tpl.metadata())
            for tpl in list_user_templates(registry.store.root)
        ]

    @app.get("/user-templates/{slug}", response_model=TemplateDetail)
    def get_user_template(slug: str) -> TemplateDetail:
        try:
            template = load_user_template(slug, registry.store.root)
        except TemplateError as exc:
            raise HTTPException(404, str(exc)) from exc
        return TemplateDetail(**_template_detail_payload(template))

    @app.put("/user-templates/{slug}", response_model=TemplateDetail)
    def rewrite_user_template_endpoint(
        slug: str,
        req: RewriteUserTemplateRequest,
    ) -> TemplateDetail:
        registry.store.assert_writable()
        try:
            template = rewrite_user_template(
                slug,
                name=req.name,
                brief=req.brief,
                nodes=[node.model_dump() for node in req.nodes],
                arguments=[argument.model_dump() for argument in req.arguments],
                inputs=[input_spec.model_dump() for input_spec in req.inputs],
                store_root=registry.store.root,
            )
        except (SerializerError, TemplateError) as exc:
            raise HTTPException(400, str(exc)) from exc
        registry.store.sync.schedule_commit(f"update template {slug}")
        return TemplateDetail(**_template_detail_payload(template))

    @app.delete("/user-templates/{slug}", status_code=204)
    def delete_user_template_endpoint(slug: str) -> Response:
        registry.store.assert_writable()
        if not delete_user_template(slug, registry.store.root):
            raise HTTPException(404, f"user template not found: {slug}")
        registry.store.sync.schedule_commit(f"delete template {slug}")
        return Response(status_code=204)

    @app.get("/principles", response_model=list[dict[str, Any]])
    def list_principles_endpoint() -> list[dict[str, Any]]:
        return list_principles(store_root=registry.store.root)

    @app.get("/principles/{slug}", response_model=dict[str, Any])
    def get_principle_endpoint(slug: str) -> dict[str, Any]:
        try:
            principle = get_principle(slug, store_root=registry.store.root)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if principle is None:
            raise HTTPException(404, f"未找到 principle: {slug}")
        return principle

    @app.delete("/principles/{slug}", status_code=204)
    def delete_principle_endpoint(slug: str) -> Response:
        registry.store.assert_writable()
        try:
            removed = delete_principle(slug, store_root=registry.store.root)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if not removed:
            raise HTTPException(404, f"principle not found: {slug}")
        registry.store.sync.schedule_commit(f"delete principle {slug}")
        return Response(status_code=204)

    @app.get(
        "/skills",
        response_model=list[SkillSummary],
        response_model_exclude_none=True,
    )
    def list_agent_skills_endpoint() -> list[dict[str, Any]]:
        return list_agent_skills(store_root=registry.store.root)

    @app.get(
        "/skills/{slug}",
        response_model=SkillDetail,
        response_model_exclude_none=True,
    )
    def get_agent_skill_endpoint(slug: str) -> dict[str, Any]:
        try:
            skill = get_agent_skill(slug, store_root=registry.store.root)
        except SkillError as exc:
            raise HTTPException(400, str(exc)) from exc
        if skill is None:
            raise HTTPException(404, f"未找到 skill: {slug}")
        return skill

    @app.post("/skills/import", response_model=dict[str, Any])
    def import_agent_skill_endpoint(req: ImportSkillRequest) -> dict[str, Any]:
        registry.store.assert_writable()
        try:
            imported = import_agent_skill(
                req.source,
                slug=req.slug,
                store_root=registry.store.root,
            )
        except SkillError as exc:
            raise HTTPException(400, str(exc)) from exc
        if imported.get("kind") == "skill-pack":
            registry.store.sync.schedule_commit(
                f'import skill pack {imported["package_id"]} ({imported["count"]} skills)'
            )
        else:
            registry.store.sync.schedule_commit(f'import skill {imported["slug"]}')
        return imported

    @app.delete("/skills/{slug}", status_code=204)
    def delete_agent_skill_endpoint(slug: str) -> Response:
        registry.store.assert_writable()
        try:
            removed = delete_agent_skill(slug, store_root=registry.store.root)
        except SkillError as exc:
            raise HTTPException(400, str(exc)) from exc
        if not removed:
            raise HTTPException(404, f"skill not found: {slug}")
        registry.store.sync.schedule_commit(f"delete skill {slug}")
        return Response(status_code=204)

    @app.post(
        "/sessions/{sid}/user-templates",
        response_model=SaveUserTemplateResponse,
    )
    async def save_user_template(
        sid: str,
        req: SaveUserTemplateRequest,
    ) -> SaveUserTemplateResponse:
        project = registry.get_project(sid)
        if project is None:
            raise HTTPException(404, "session not found")
        require_native_project(sid)
        try:
            template = serialize_selection(
                registry.store,
                sid,
                req.node_ids,
                name=req.name,
                brief=req.brief,
                store_root=registry.store.root,
            )
        except SerializerError as exc:
            raise HTTPException(400, str(exc)) from exc
        except TemplateError as exc:
            raise HTTPException(400, str(exc)) from exc
        # ``template.root`` is the on-disk directory; its basename is the slug.
        slug = template.root.name
        registry.store.sync.schedule_commit(f"save template {slug}")
        return SaveUserTemplateResponse(
            slug=slug,
            name=template.name,
            brief=template.brief,
            node_count=len(template.nodes),
        )

    @app.post(
        "/sessions/{sid}/user-templates/{slug}/apply",
        response_model=ApplyUserTemplateResponse,
    )
    async def apply_user_template_endpoint(
        sid: str,
        slug: str,
        req: ApplyUserTemplateRequest,
    ) -> ApplyUserTemplateResponse:
        project = registry.get_project(sid)
        if project is None:
            raise HTTPException(404, "session not found")
        require_native_project(sid)
        if _context_task_running(project.id):
            raise HTTPException(409, "context refresh in progress")
        try:
            template = load_user_template(slug, registry.store.root)
        except TemplateError as exc:
            raise HTTPException(404, str(exc)) from exc
        try:
            created = apply_user_template(
                template,
                project,
                registry,
                planspace_id=req.planspace_id,
                anchor_node_id=req.anchor_node_id,
                arguments=req.arguments,
                input_bindings=req.input_bindings,
            )
        except TemplateError as exc:
            raise HTTPException(400, str(exc)) from exc
        registry.promote_next_virtual(sid)
        instance_id = created[0].template_instance_id if created else None
        if instance_id is None:
            raise HTTPException(500, "stamped template has no instance id")
        return ApplyUserTemplateResponse(
            node_ids=[n.id for n in created],
            instance_id=instance_id,
        )

    @app.websocket("/ws/{sid}")
    async def ws(websocket: WebSocket, sid: str) -> None:
        meeting_token_view = False
        authorized = passcode_guard is None or passcode_guard.has_session(
            websocket.cookies.get(SESSION_COOKIE)
        )
        if not authorized:
            raw_token = websocket.query_params.get("meeting_token")
            if raw_token:
                from .meeting.local_config import load_meeting_local
                from .meeting.token import TokenError, verify_token

                secret = load_meeting_local(registry.store.root).join_secret
                try:
                    verify_token(secret, raw_token, project_id=sid)
                except TokenError:
                    pass
                else:
                    authorized = True
                    meeting_token_view = True
        if not authorized:
            await websocket.close(code=4401, reason="需要登录")
            return
        if app.state.storage_error is not None or app.state.storage_syncing:
            await websocket.close(code=1013, reason="存储处于维护模式")
            return
        initialize_registry()
        _record_hook_port_from_scope(websocket.scope)
        if sid == "-":
            await websocket.accept()
            send_lock = asyncio.Lock()

            async def send_workspace_event(event: dict[str, Any]) -> None:
                async with send_lock:
                    await websocket.send_json(event)

            observer_token = registry.attach_workspace_observer(send_workspace_event)
            try:
                while True:
                    message = await websocket.receive()
                    if message["type"] == "websocket.disconnect":
                        break
            except WebSocketDisconnect:
                pass
            finally:
                registry.detach_workspace_observer(observer_token)
            return

        project = registry.get_project(sid)
        if project is None:
            await websocket.close(code=4404, reason="session not found")
            return
        if project.archived_at is not None:
            await websocket.close(code=4403, reason="项目已归档；取消归档后可继续操作")
            return

        await websocket.accept()
        send_lock = asyncio.Lock()
        replay_buffer = LiveReplayBuffer()

        async def send_now(event: dict[str, Any]) -> None:
            async with send_lock:
                await websocket.send_json(event)

        async def on_event(event: dict[str, Any]) -> None:
            ready_event = replay_buffer.push_live(event)
            if ready_event is not None:
                await send_now(ready_event)

        async def mark_live_ready(
            *,
            replay_node_id: str | None = None,
            replayed_through_seq: int | None = None,
        ) -> None:
            for event in replay_buffer.mark_live_ready(
                replay_node_id=replay_node_id,
                replayed_through_seq=replayed_through_seq,
            ):
                await send_now(event)

        observer_token = registry.attach_observer(sid, on_event)
        if observer_token is None:
            await websocket.close(code=4404, reason="session not found")
            return

        try:
            async def handle_message(raw: dict[str, Any]) -> None:
                msg_type = raw.get("type")
                if meeting_token_view and msg_type != "replay_request":
                    await _send(send_now, {
                        "type": "error",
                        "message": "meeting token is read-only",
                    })
                    return

                if (
                    msg_type in {"user_message", "interaction_response", "interrupt"}
                    and project.archived_at is not None
                ):
                    await mark_live_ready()
                    await _send(send_now, {
                        "type": "error",
                        "message": str(ProjectArchivedError(project)),
                    })
                    return

                if msg_type in {"user_message", "interaction_response", "interrupt"} and not project_is_native(sid):
                    await mark_live_ready()
                    await _send(send_now, {
                        "type": "error",
                        "message": str(NonNativeProjectError(project)),
                    })
                    return

                if msg_type == "user_message":
                    await mark_live_ready()
                    try:
                        msg = UserMessage(**raw)
                    except ValidationError as exc:
                        await _send(send_now, {
                            "type": "error",
                            "message": str(exc),
                        })
                        return
                    if _context_task_running(project.id):
                        await _send(send_now, {
                            "type": "error",
                            "message": "context refresh in progress",
                        })
                        return
                    try:
                        runner = registry.start_node(
                            sid,
                            msg.text,
                            resume_from_node_id=msg.resume_from_node_id,
                            extra_principles=msg.extra_principles,
                            extra_skills=msg.extra_skills,
                            agent_op_kind=msg.agent_op_kind,
                            model_preset_id=msg.model_preset_id,
                        )
                    except ValueError as exc:
                        await _send(send_now, {
                            "type": "error",
                            "message": str(exc),
                        })
                        return
                    if runner is None:
                        await _send(send_now, {
                            "type": "error",
                            "message": "invalid resume source or project",
                        })
                        return

                elif msg_type == "interaction_response":
                    await mark_live_ready()
                    resp = InteractionResponse(**raw)
                    ok = registry.resolve_gate(
                        sid,
                        resp.id,
                        node_id=resp.node_id,
                        allow=resp.allow,
                        message=resp.message,
                        updated_input=resp.updated_input,
                        response=resp.response,
                        scope=resp.scope,
                        interrupt=resp.interrupt,
                        permission_mode=resp.permission_mode,
                        clear_context=resp.clear_context,
                    )
                    if not ok:
                        await _send(send_now, {
                            "type": "error",
                            "message": f"no pending interaction with id {resp.id}",
                        })

                elif msg_type == "interrupt":
                    await mark_live_ready()
                    interrupt = Interrupt(**raw)
                    registry.interrupt(sid, interrupt.node_id)

                elif msg_type == "replay_request":
                    req = ReplayRequest(**raw)
                    replay_node_id = req.node_id
                    if not replay_node_id:
                        latest = registry.store.latest_node(sid)
                        replay_node_id = latest.id if latest is not None else ""
                    records = registry.replay_node_events(
                        sid, replay_node_id, req.since_seq
                    )
                    if records is None:
                        records = []
                    replayed_through_seq = req.since_seq
                    for rec in records:
                        replayed_through_seq = max(replayed_through_seq, rec["seq"])
                        await _send(send_now, rec["event"])
                    await mark_live_ready(
                        replay_node_id=replay_node_id or None,
                        replayed_through_seq=replayed_through_seq,
                    )

                else:
                    await mark_live_ready()
                    await _send(send_now, {
                        "type": "error",
                        "message": f"unknown type: {msg_type}",
                    })

            while True:
                raw = await websocket.receive_json()
                if app.state.storage_syncing:
                    await _send(send_now, {"type": "error", "message": "元数据正在同步，请稍后重试"})
                    continue
                app.state.storage_requests += 1
                try:
                    await handle_message(raw)
                finally:
                    app.state.storage_requests -= 1

        except WebSocketDisconnect:
            pass
        finally:
            registry.detach_observer(sid, observer_token)

    # Keep last — the /* mount below shadows any unmatched paths.
    dist_env = os.environ.get("MINICLAW_FRONTEND_DIST")
    if dist_env:
        dist_path = Path(dist_env)
        if not (dist_path / "index.html").is_file():
            raise RuntimeError(
                f"frontend dist not built at {dist_path}; "
                "run `npm run build` in frontend/"
            )
        app.mount(
            "/",
            StaticFiles(directory=str(dist_path), html=True),
            name="frontend",
        )

    return app


def _home_response(layout: HomeLayout) -> HomeLayoutResponse:
    return HomeLayoutResponse(
        version=layout.version,
        revision=layout.revision(),
        items=layout.items,
    )


def _model_preset_delete_blocker(
    registry: ProjectRegistry,
    config: GlobalConfig,
    preset_id: str,
) -> str | None:
    if config.defaults.default_model_preset_id == preset_id:
        return "cannot delete the default model preset"
    if config.code_review.model_preset_id == preset_id:
        return "cannot delete the code review model preset"
    for project in registry.list_projects():
        nodes = registry.list_nodes(project.id) or []
        if project.model_preset_id == preset_id or any(
            node.model_preset_id == preset_id for node in nodes
        ):
            return "cannot delete a model preset used by a project"
    bundled_templates = list_templates(registry.store.root)
    user_templates = list_user_templates(registry.store.root)
    # Only bundled templates use the template-level list as a live run
    # matrix. User templates may still carry a legacy list, but apply-time
    # model resolution deliberately ignores it in favor of per-node data.
    matrix_reference = any(
        preset_id in template.allowed_model_preset_ids
        for template in bundled_templates
    )
    node_reference = any(
        node.model_preset_id == preset_id
        for template in [*bundled_templates, *user_templates]
        for node in template.nodes
    )
    if matrix_reference or node_reference:
        return "cannot delete a model preset used by a template"
    return None


def _copy_model_preset(
    source: ModelPreset,
    existing_ids: set[str],
    existing_labels: set[str],
) -> ModelPreset:
    base_id = f"{source.id}-copy"
    candidate_id = base_id
    suffix = 2
    while candidate_id in existing_ids:
        candidate_id = f"{base_id}-{suffix}"
        suffix += 1
    base_label = f"{source.label} (copy)"
    candidate_label = base_label
    label_suffix = 2
    while candidate_label in existing_labels:
        candidate_label = f"{base_label} {label_suffix}"
        label_suffix += 1
    return source.model_copy(
        update={
            "id": candidate_id,
            "label": candidate_label,
            "is_default": False,
        }
    )


def _global_state_payload(store_root: Path) -> dict[str, Any]:
    config = load_global_config(store_root)
    # The manager is keyed by the same store root and performs no network IO.
    from .sync import get_sync_manager

    sync_status = get_sync_manager(store_root).status()
    default_id = config.defaults.default_model_preset_id
    return {
        "config_path": str(global_config_path(store_root)),
        "defaults": config.defaults.model_dump(),
        "code_review": config.code_review.model_dump(),
        "tool_requests": config.tool_requests.model_dump(),
        "model_presets": [
            preset.model_copy(
                update={"is_default": preset.id == default_id}
            ).metadata()
            for preset in config.model_presets
        ],
        "sync": {
            **sync_status,
            "remote_url": sync_status["remote_url"] or config.sync.remote_url,
            "privacy_notice": (
                "The remote contains full agent transcripts, prompts, tool output, and code. "
                "Use a private remote."
            ),
        },
    }


def _session_info(
    registry: ProjectRegistry, project: Any, *, include_positions: bool = True
) -> SessionInfo:
    bound_here = registry.is_native_project(project)
    remote_binding = (
        registry.store.read_remote_binding(project.id)
        if bound_here
        and project.persistence_mode is ProjectPersistenceMode.REMOTE
        else None
    )
    include_positions = include_positions and project.archived_at is None
    nodes = registry.store.list_nodes(project.id) if include_positions else None
    node_summary = registry.node_summary(project, nodes=nodes)
    return SessionInfo(
        id=project.id,
        created_at=project.created_at,
        turns=node_summary.turns,
        model_preset_id=project.model_preset_id,
        provider=project.provider,
        concurrency=project.concurrency,
        active_count=registry.active_count(project.id),
        queued_count=node_summary.queued_count,
        preferred_language=project_preferred_language(project),
        temporary=project.temporary,
        template_id=project.template_id,
        tag_ids=project.tag_ids,
        icon=project.icon,
        last_activity_at=node_summary.last_activity_at,
        archived_at=project.archived_at,
        name=project.name,
        machine_id=project.machine_id,
        local_machine_id=registry.store.machine.id,
        created_on_machine_label=project.machine_label or project.machine_id,
        bound_here=bound_here,
        read_only=not bound_here or registry.store.read_only_reason is not None,
        can_delete=(
            registry.store.read_only_reason is None
            and bound_here
        ),
        can_bind_here=(
            not bound_here
            and not project.temporary
            and registry.store.read_only_reason is None
        ),
        can_archive=(
            project.archived_at is None
            and registry.store.read_only_reason is None
        ),
        can_unarchive=(
            project.archived_at is not None
            and registry.store.read_only_reason is None
        ),
        root_path=project.root_path if bound_here else "",
        hosts=registry.store.list_hosts(project.id),
        last_sync_at=registry.store.sync.identity.last_sync_at,
        project_context_binding_id=project.project_context_binding_id,
        node_positions=(
            registry.store.read_node_positions(project.id, nodes=nodes)
            if include_positions else {}
        ),
        git_positions=registry.store.read_git_positions(project.id) if include_positions else {},
        lane_positions=registry.store.read_lane_positions(project.id) if include_positions else {},
        context_positions=registry.store.read_context_positions(project.id) if include_positions else {},
        context_pins=registry.store.read_context_pins(project.id) if include_positions else [],
        persistence_mode=project.persistence_mode,
        capabilities=(
            {
                "workspace": False,
                "git_review": False,
                "diff_review": False,
                "execution": True,
                "code_reading": False,
            }
            if project.persistence_mode is ProjectPersistenceMode.EPHEMERAL
            else {
                "workspace": False,
                "git_review": True,
                "diff_review": False,
                "execution": remote_binding is not None,
                "code_reading": False,
            }
            if project.persistence_mode is ProjectPersistenceMode.REMOTE
            else {
                "workspace": True,
                "git_review": True,
                "diff_review": is_git_repo(project.root_path),
                "execution": True,
                "code_reading": _code_reading_available(registry, project),
            }
        ),
        remote=project.remote,
        remote_access=remote_binding.remote if remote_binding is not None else None,
        projection_ready=(
            remote_binding is not None
            and remote_binding.projection_synced_at is not None
            and Path(remote_binding.projection_path).is_dir()
        ),
        projection_synced_at=(
            remote_binding.projection_synced_at
            if remote_binding is not None
            else None
        ),
    )


def _code_reading_available(registry: ProjectRegistry, project: Any) -> bool:
    """Only a durable project bound on this host has a tree to read here."""
    return (
        project.persistence_mode is ProjectPersistenceMode.DURABLE
        and not project.temporary
        and project.archived_at is None
        and registry.is_native_project(project)
    )


async def _send(
    on_event: Callable[[dict[str, Any]], Awaitable[None]],
    payload: dict[str, Any],
) -> None:
    try:
        await on_event(payload)
    except Exception:  # noqa: BLE001
        pass


def _context_task_running(project_id: str) -> bool:
    return bool(context_refresh_status(project_id).get("running"))


def _pending_subagent_reason(pending: list[str]) -> str:
    """The instruction Claude receives when its turn is held open.

    It is the only thing the agent sees about why it could not stop, so it
    has to name the outstanding work, the reason waiting matters, and the
    way out — otherwise a subagent that never returns turns into a node
    that cannot finish.
    """
    listed = "、".join(pending) if pending else "未知"
    return (
        f"本轮还有 {len(pending)} 个子代理在运行（{listed}），现在不能结束轮次。"
        "子代理的结果通过通知异步返回；如果轮次在此结束，节点会被回收，"
        "它们的工作会全部丢失，且其完成通知可能污染后续轮次的会话分支。\n\n"
        "请等待它们的完成通知到达，收下结果后再写 preview 收场。"
        "如果确认某个子代理不会返回，用 TaskStop 终止它，"
        "然后在 preview 里说明哪部分工作没有覆盖。"
        "不要重新派发子代理——在本环境下 Agent 工具恒为异步，"
        "需要并行调查时请自己直接调用 Read/Grep/Bash。"
    )


def _set_hook_port_from_env() -> None:
    raw = os.environ.get("MINICLAW2_HOOK_PORT") or os.environ.get("MINICLAW2_PORT")
    if not raw:
        return
    try:
        hook_runtime.set_port(int(raw))
    except ValueError:
        logger.debug("ignoring invalid hook port value %r", raw)


def _record_hook_port_from_scope(scope: dict[str, Any]) -> None:
    if os.environ.get("MINICLAW2_HOOK_PORT") or os.environ.get("MINICLAW2_PORT"):
        return
    server = scope.get("server")
    if (
        isinstance(server, (tuple, list))
        and len(server) >= 2
        and isinstance(server[1], int)
        and server[1] > 0
    ):
        hook_runtime.set_port(server[1])


app = create_app()
