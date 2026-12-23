// Mirror of backend WebSocket events (backend/miniclaw2/events.py).

export type TextDelta = { type: "text_delta"; text: string; node_id: string; seq?: number };

export type Thinking = { type: "thinking"; text: string; node_id: string; seq?: number };

export type ResultKind = "stdout" | "diff" | "text" | "json";

export type Activity = {
  type: "activity";
  kind: "tool" | "agent";
  status: "start" | "finish" | "failed" | "progress";
  id: string;
  name: string;
  summary: string;
  parameters?: string | null;
  command?: string | null;
  result?: string | null;
  result_kind?: ResultKind | null;
  node_id: string;
  seq?: number;
};

export type InteractionRequest = {
  type: "interaction_request";
  id: string;
  interaction_type:
    | "permission"
    | "ask_user"
    | "human_review_prose";
  tool_name: string;
  tool_input: Record<string, unknown>;
  suggestions: unknown[];
  response_hint?: Record<string, unknown>;
  node_id: string;
  seq?: number;
};

export type Usage = {
  type: "usage";
  input_tokens: number;
  output_tokens: number;
  cache_read_tokens: number;
  cache_creation_tokens: number;
  cumulative_output_tokens?: number | null;
  cumulative_cache_creation_tokens?: number | null;
  final: boolean;
  node_id: string;
  seq?: number;
};

export type TokenUsage = {
  input_tokens: number;
  output_tokens: number;
  cache_read_tokens: number;
  cache_creation_tokens: number;
  cumulative_output_tokens?: number | null;
  cumulative_cache_creation_tokens?: number | null;
};

export type TurnDone = {
  type: "turn_done";
  node_id: string;
  node: NodeInfo;
  seq?: number;
};
export type ErrorEvent = { type: "error"; message: string; node_id: string; seq?: number };
export type NodeStarted = {
  type: "node_started";
  node_id: string;
  parent_node_id?: string | null;
  kind?: string;
  provider?: AgentProvider | null;
  model_preset_id?: string | null;
  category?: NodeCategory | null;
  subtype?: ReviewSubtype | null;
  prompt?: string;
  node: NodeInfo;
  seq?: number;
};
export type NodeUpdated = {
  type: "node_updated";
  node_id: string;
  node: NodeInfo;
  seq?: number;
};
export type NodeRemoved = {
  type: "node_removed";
  id: string;
  seq?: number;
};

export type GitStatus = {
  is_repo: boolean;
  head?: string | null;
  branch?: string | null;
  detached: boolean;
  upstream?: string | null;
  ahead?: number | null;
  behind?: number | null;
  dirty_count: number;
  files: GitFileStatus[];
};

export type GitFileStatus = {
  path: string;
  old_path?: string | null;
  index_status: string;
  worktree_status: string;
  additions: number;
  deletions: number;
  binary: boolean;
};

export type CommitDescriptor = {
  sha: string;
  live: boolean;
  message: string;
  ts?: number | null;
  external_count_before: number;
  aliases: string[];
  availability?: "live" | "peer" | "unfetched" | "stale" | "unverified";
  column?: number;
  host_ids?: string[];
  parent_shas?: string[] | null;
};

export type GitState = { status: GitStatus; commits: CommitDescriptor[] };
export type GitStatusEvent = Omit<GitStatus, "files"> & {
  type: "git_status";
  files?: GitFileStatus[];
  seq?: number;
};

export type ContextRefreshUpdated = {
  type: "context_refresh_updated";
  project_id: string;
  context_refresh: {
    running: boolean;
    mode?: "init" | "refresh" | string;
    started_at?: number;
  };
  seq: 0;
};

/* Ephemeral (seq 0): the remote-answer bridge's progress on one ask_user
 * gate. Never persisted or replayed; a page that reloads reads the current
 * state from GET /sessions/{id}/gate-relays. */
export type GateRelayUpdated = {
  type: "gate_relay_updated";
  channel?: "feishu" | "wecom";
  node_id: string;
  gate_id: string;
  state: "scheduled" | "sent" | "failed" | "cancelled";
  at: number;
  send_at?: number;
  detail?: string;
  seq: 0;
};

export type ServerEvent =
  | TextDelta
  | Thinking
  | Activity
  | InteractionRequest
  | Usage
  | TurnDone
  | ErrorEvent
  | NodeStarted
  | NodeUpdated
  | NodeRemoved
  | ContextRefreshUpdated
  | GateRelayUpdated
  | GitStatusEvent;

export type ClientMessage =
    | {
      type: "user_message";
      text: string;
      resume_from_node_id?: string | null;
      extra_principles?: string[] | null;
      extra_skills?: SkillSelection[] | null;
      agent_op_kind?: string | null;
      model_preset_id?: string | null;
    }
  | {
      type: "interaction_response";
      id: string;
      node_id?: string | null;
      allow: boolean;
      message?: string;
      updated_input?: Record<string, unknown> | null;
      response?: Record<string, unknown> | null;
      scope?: string | null;
      interrupt?: boolean;
      permission_mode?: string | null;
      clear_context?: boolean;
    }
  | { type: "interrupt"; node_id: string }
  | { type: "replay_request"; node_id: string; since_seq: number };

export type CanvasViewport = {
  x: number;
  y: number;
  zoom: number;
};

export type SkillSelection = {
  id: string;
  suggest: boolean;
  auto_attached?: boolean;
  required_by?: string;
  attachment_reason?: "dependency" | "package";
};

export type SessionInfo = {
  id: string;
  created_at: number;
  turns: number;
  model_preset_id: string;
  provider?: AgentProvider;
  concurrency: number;
  active_count: number;
  queued_count: number;
  preferred_language?: string | null;
  temporary?: boolean;
  template_id?: string | null;
  /** Always present on the wire; keys this build does not know render as the default look. */
  icon: ProjectIcon;
  /** Newest node start/finish across every host, derived server-side rather
   * than persisted — it can change after a backend restart or a sync. */
  last_activity_at?: number | null;
  archived_at?: number | null;
  name?: string;
  machine_id: string;
  local_machine_id: string;
  created_on_machine_label: string;
  bound_here: boolean;
  read_only: boolean;
  can_delete: boolean;
  can_bind_here: boolean;
  can_archive: boolean;
  can_unarchive: boolean;
  /** Absolute project directory on this device, or "" when unbound here. */
  root_path?: string;
  hosts: SessionHost[];
  last_sync_at?: number | null;
  project_context_binding_id?: string | null;
  node_positions?: Record<string, NodePosition>;
  git_positions?: Record<string, NodePosition>;
  lane_positions?: Record<string, NodePosition>;
  context_positions?: Record<string, NodePosition>;
  /** Library entries parked on the canvas as cards, in drop order. */
  context_pins?: string[];
  persistence_mode?: "durable" | "ephemeral" | "remote";
  capabilities?: Record<string, boolean>;
  remote?: {
    target_id: string;
    root_path: string;
    root_commit?: string | null;
  } | null;
  projection_ready?: boolean;
  remote_access?: RemoteAccessConfig | null;
  projection_synced_at?: number | null;
};

export type RemoteAccessConfig = {
  ssh_target: string;
  connect_via?: string | null;
  codex_remote_experimental?: boolean;
  codex_path?: string;
  sandbox?: "workspaceWrite" | "externalSandbox";
};

/** A project's look: keys from `projectIcons.ts`, validated server-side on write. */
export type ProjectIcon = {
  glyph: string;
  hue: string;
};

export type HomeFolder = {
  id: string;
  name: string;
  projects: string[];
};

/** One home-screen slot: a project, or a folder of projects (never nested). */
export type HomeItem = { project: string } | { folder: HomeFolder };

/** `GET /home`. `revision` is echoed back on `PUT` to detect a concurrent edit. */
export type HomeLayout = {
  version: number;
  revision: string;
  items: HomeItem[];
};

export type SessionHost = {
  mid: string;
  label?: string;
  icon?: string;
  color?: string;
  bound_at?: number;
  head?: string;
  branch?: string;
  recorded_at?: number;
  dirty?: boolean;
  is_repo?: boolean;
};

export type TemplateArgumentMeta = {
  name: string;
  description: string;
  /** null means required; "" is an optional empty value. Never infer
   * requiredness from this field — read `required` instead. */
  default: string | null;
  required: boolean;
  /** false when the loader scanned the placeholder out of a prompt but
   * template.yaml never declared it. */
  declared: boolean;
};

export type TemplateInputMeta = {
  name: string;
  description: string;
};

export type TemplateWarningMeta = {
  code: string;
  name: string;
  message: string;
};

export type TemplateSummary = {
  slug: string;
  name: string;
  brief: string;
  /** Bundled templates only: the run matrix the Tests panel turns into one
   * button per model. User templates carry their model per node and leave
   * this empty — it is not an apply-time restriction. */
  allowed_model_preset_ids: string[];
  auto_commit: boolean;
  node_count: number;
  nodes?: TemplateNodeSpec[];
  schema_version: number;
  arguments: TemplateArgumentMeta[];
  inputs: TemplateInputMeta[];
  warnings: TemplateWarningMeta[];
};

/** Same payload as {@link TemplateSummary} plus per-node prompt source. */
export type TemplateDetail = TemplateSummary;

/** One stamped template instance, stored on the planspace manifest alongside
 * its nodes. Nodes carry only `template_instance_id`; the source template and
 * the values it was stamped with live here. */
export type TemplateInstanceRecord = {
  instance_id: string;
  template_slug: string;
  template_name: string;
  /** Argument values as resolved at stamp time — replacement is final, so
   * these describe the prompts that were actually written. */
  arguments: Record<string, string>;
  /** Input port name → the node id it was bound to. */
  input_bindings: Record<string, string>;
  created_at: number;
  /** Reserved for v2 template nesting; always null today. */
  parent_instance_id?: string | null;
};

export type TemplateNodeSpec = {
  id: string;
  kind: NodeKind;
  category: NodeCategory;
  subtype?: ReviewSubtype | null;
  scheduled_deps?: string[];
  resume_from?: string | null;
  prompt_preview: string;
  brief?: ReviewBrief | null;
  /** Full prompt source, with placeholders intact. Detail responses only —
   * list responses omit it to keep library refreshes small. */
  prompt?: string;
  /** Stable node label/motivation. Detail responses only. */
  motivation?: string;
  /** Model this node runs on, captured when the template was authored. null
   * means the node has no opinion and inherits the target project's preset
   * when the template is applied. */
  model_preset_id?: string | null;
  /** Deliverable shape captured with the template. Absent/null = default. */
  artifact_mode?: ArtifactMode | null;
  artifact_spec?: string | null;
};

export type NodeKind = "agent" | "op" | "verifier";
export type AgentProvider = "claude" | "tclaude" | "codex" | "agy";
export type ModelPreset = {
  id: string;
  label: string;
  provider: AgentProvider;
  model: string;
  model_provider?: string | null;
  service_tier?: string | null;
  reasoning_effort?: string | null;
  description?: string;
  is_default?: boolean;
  status: "active" | "compatibility";
};
export type GlobalDefaults = {
  default_model_preset_id: string;
  auto_commit: boolean;
  preferred_language?: string | null;
  concurrency: number;
  codex_rate_limit_auto_retry: boolean;
};
export type ToolRequestSettings = {
  timeout_seconds: number;
  timeout_action: "accept" | "reject";
};
export type CodeReviewSettings = {
  model_preset_id: string;
};
export type SyncRemoteState = {
  ahead: number;
  behind: number;
  ref_at?: number | null;
  error?: string | null;
};
export type GlobalState = {
  config_path: string;
  defaults: GlobalDefaults;
  code_review: CodeReviewSettings;
  tool_requests: ToolRequestSettings;
  model_presets: ModelPreset[];
  sync: {
    configured: boolean;
    remote_url?: string | null;
    status: "up-to-date" | "changed";
    changed: boolean;
    dirty?: boolean;
    unpushed_commits?: number;
    unpushed_since?: number | null;
    debt_since?: number | null;
    last_sync_failed?: boolean;
    last_synced_commit?: string | null;
    last_sync_at?: number | null;
    machine_id: string;
    machine_label: string;
    hostname_mismatch: boolean;
    privacy_notice: string;
    remote?: SyncRemoteState;
    beacon_error?: string | null;
  };
};

export type OutboundState = "clean" | "pending" | "overdue" | "failed" | "unconfigured";
export type SourceState = "current" | "available" | "blocked" | "error" | "disabled";

export type ProbeStatus = {
  enabled: boolean;
  last_checked_at?: number | null;
  last_ok_at?: number | null;
  ok?: boolean | null;
  error?: string | null;
  failures: number;
};

/** Host-local CLI launch wrapper (Codex, agy); never syncs across devices. */
export type EnvWrapperSettings = {
  enabled: boolean;
  script_path: string;
  script_exists: boolean;
  shell: string;
};

export type CodexEnvSettings = EnvWrapperSettings;

/** Providers whose CLI launch can be wrapped by a host-local env script. */
export type EnvWrapperProvider = "codex" | "agy";

export type SyncLocalSettings = {
  metadata_overdue_hours: number;
  project_overdue_hours: number;
  metadata_probe_enabled: boolean;
  metadata_probe_minutes: number;
  source_probe_enabled: boolean;
  source_probe_minutes: number;
};

export type ProjectSyncEntry = {
  id: string;
  name: string;
  state: "clean" | "pending" | "overdue";
  dirty_count: number;
  ahead: number;
  behind: number;
  branch: string | null;
  upstream: string | null;
  no_upstream: boolean;
  since: number | null;
  reasons: ("dirty" | "ahead")[];
  scanned_at: number;
  error: string | null;
};

export type SyncOverview = {
  generated_at: number;
  metadata: {
    state: OutboundState;
    unpushed_commits: number;
    unpushed_since: number | null;
    since: number | null;
    dirty: boolean;
    last_sync_at: number | null;
    last_sync_failed: boolean;
    remote_ahead: number;
    remote_probe: ProbeStatus;
    overdue_after_seconds: number;
  };
  projects: ProjectSyncEntry[];
  projects_overdue: number;
  projects_pending: number;
  project_overdue_after_seconds: number;
  source: {
    state: SourceState;
    restart_required?: boolean;
    behind: number;
    ahead: number;
    dirty: boolean;
    head: string | null;
    upstream: string | null;
    commits: { sha: string; title: string }[];
    error: string | null;
    probe: ProbeStatus;
    daemon: { active: boolean };
  };
  settings: SyncLocalSettings;
};

export type HostProfile = {
  machine_id: string;
  label: string;
  icon: string;
  color: string;
  hostname: string;
  created_at: number;
  updated_at: number;
};

export type HostBeacon = {
  sha: string;
  integrated: string | null;
  synced_at: number | null;
  contributed: number;
  store_schema: number | null;
  miniclaw: { head?: string | null; upstream_behind?: number | null; daemon?: boolean };
};

export type HostEntry = {
  machine_id: string;
  is_self: boolean;
  label: string;
  icon: string | null;
  color: string | null;
  hostname: string | null;
  has_profile: boolean;
  beacon: (HostBeacon & { first_seen_at: number; clock_skew: boolean }) | null;
  history: HostBeacon[];
  status: "self" | "current" | "behind" | "unknown" | "no_beacon";
  behind: number | null;
  missing_by: { machine_id: string; count: number; label: string; is_self: boolean }[];
  includes_my_push: boolean | null;
  source: { head: string | null; behind_upstream: number | null } | null;
  last_push_at: number | null;
  stale: boolean;
};

export type HostsResponse = {
  generated_at: number;
  remote_tip: string | null;
  self_id: string;
  last_synced_commit: string | null;
  hosts: HostEntry[];
};

export type DaemonUpdateRun = {
  id: string;
  target: string;
  old_head: string | null;
  new_head: string | null;
  status: "running" | "succeeded" | "rolled_back" | "failed" | "rejected";
  phase: string;
  started_at: number;
  finished_at: number | null;
  error: string | null;
};
export type IncomingCommit = {
  sha: string;
  title: string;
  author: string;
  authored_at: number;
};
export type SelfUpdateBlocker = {
  project_id: string;
  project_name: string;
  node_id: string;
  state: NodeState | "finalizing";
};
export type SelfUpdateState = {
  is_repo: boolean;
  available: boolean;
  restart_required?: boolean;
  fast_forward: boolean;
  dirty: boolean;
  head: string | null;
  branch: string | null;
  upstream: string | null;
  ahead: number;
  behind: number;
  commits: IncomingCommit[];
  ref_at: number | null;
  error: string | null;
  blockers: SelfUpdateBlocker[];
  daemon?: boolean;
  running_head?: string | null;
};
export type SelfUpdateApplyResult = {
  ok: boolean;
  mode?: "daemon" | "exit";
  update_id?: string | null;
  old_head: string;
  new_head: string;
  changed_paths: string[];
  restart_commands: string[];
  message: string;
};
export type NodeCategory = "planning" | "regular" | "review";
export type ArtifactExtension = "md" | "json" | "html" | "svg";
/** Deliverable shape a node must publish. `default` = no artifact expected. */
export type ArtifactMode = "default" | "markdown" | "html" | "svg" | "custom";
export type ReviewSubtype =
  | "agentic_review"
  | "human_interact_review"
  | "programmatic_review"
  | "code_review";
export type ReviewTarget = { type: "uncommitted" };
export type PlanspaceMode = "auto" | "manual";
export type ReviewBrief = {
  check_what: string;
  expected: string;
  abnormal: string;
};
export type NodeState =
  | "virtual"
  | "queued"
  | "running"
  | "waiting"
  | "awaiting_human_input"
  | "done"
  | "error"
  | "cancelled";

export type ActiveNodeGate = {
  id: string;
  subtype: string;
  tool_name: string;
  summary: string;
};

/* One row of the cross-project active-node view (GET /active-nodes). */
export type ActiveNodeEntry = {
  project_id: string;
  project_name: string;
  node_id: string;
  state: NodeState;
  category?: NodeCategory | null;
  kind?: NodeKind | null;
  op_kind?: string | null;
  planspace_id?: string | null;
  planspace_title?: string | null;
  label: string;
  started_at?: number | null;
  /* Terminal timestamp; used by every terminal row instead of a still-growing
   * duration measured from node start. */
  finished_at?: number | null;
  gate?: ActiveNodeGate | null;
};

export type ActiveNodesResponse = {
  generated_at: number;
  entries: ActiveNodeEntry[];
};

/* GET /sessions/{sid}/search — nodes whose preview or plain-text responses
 * contain every query term. */
export type NodeSearchField =
  | "motivation"
  | "summary"
  | "next_implications"
  | "prompt_draft"
  | "text";

export type NodeSearchMatch = {
  field: NodeSearchField;
  snippet: string;
};

export type NodeSearchResult = {
  node_id: string;
  kind: NodeKind;
  state: NodeState;
  category?: NodeCategory | null;
  planspace_id?: string | null;
  planspace_title?: string | null;
  label: string;
  /** Preview fields first, then up to three response blocks. */
  matches: NodeSearchMatch[];
  /** Every response block that matched, including the ones not snippeted. */
  text_match_count: number;
};

export type NodeSearchResponse = {
  terms: string[];
  results: NodeSearchResult[];
  total: number;
  truncated: boolean;
};

export type WorkspaceNodeUpdated = {
  type: "workspace_node_updated";
  project_id: string;
  node_id: string;
  entry: ActiveNodeEntry;
  previous_state?: NodeState | null;
  created?: boolean;
  seq: 0;
};

export type WorkspaceNodeRemoved = {
  type: "workspace_node_removed";
  project_id: string;
  node_id: string;
  previous_state?: NodeState | null;
  deleted?: boolean;
  seq: 0;
};

export type WorkspaceEvent = WorkspaceNodeUpdated | WorkspaceNodeRemoved;

/** Workspace-socket events that are not about a node; they carry no entry. */
export type WorkspaceSignal =
  | { type: "sync_overview_changed"; seq: 0 }
  | { type: "hosts_changed"; seq: 0 }
  | { type: "source_update_available"; seq: 0; behind: number; target: string; title: string };

export function isWorkspaceSignal(event: { type: string }): event is WorkspaceSignal {
  return event.type === "sync_overview_changed"
    || event.type === "hosts_changed"
    || event.type === "source_update_available";
}

export type ArtifactRef = {
  name: string;
  bytes: number;
  mtime: number;
  sha256: string;
  status: "published" | "dropped";
  reason?: string | null;
};

export type NodeInfo = {
  id: string;
  project_id: string;
  kind: NodeKind;
  op_kind?: string | null;
  agent_op_kind?: string | null;
  state: NodeState;
  rev?: number;
  parent_node_id?: string | null;
  planspace_id?: string | null;
  context_bundle_id?: string | null;
  context_bundle_path?: string | null;
  model_preset_id?: string | null;
  provider: AgentProvider | null;
  provider_session_id?: string | null;
  provider_turn_id?: string | null;
  origin_machine_id?: string;
  owner_host_id?: string;
  /** Shared by every node one template stamp created. Absent on nodes that
   * predate templating and on hand-made virtuals. */
  template_instance_id?: string | null;
  commit_before?: string | null;
  commit_after?: string | null;
  prompt: string;
  prompt_truncated?: boolean;
  prompt_argument_names?: string[];
  category?: NodeCategory | null;
  subtype?: ReviewSubtype | null;
  brief?: ReviewBrief | null;
  review_target?: ReviewTarget | null;
  prompt_draft?: string | null;
  scheduled_deps?: string[];
  pending_extra_principles?: string[];
  pending_extra_skills?: SkillSelection[];
  qa_mode?: boolean;
  diff_review?: boolean;
  artifact_mode?: ArtifactMode | null;
  artifact_spec?: string | null;
  resume_from_node_id?: string | null;
  verify_script_ref?: string | null;
  proposed_by?: string | null;
  obsolete_reason?: string | null;
  summary?: string | null;
  error?: string | null;
  usage?: TokenUsage | null;
  artifacts?: ArtifactRef[];
  settings_snapshot?: Record<string, unknown>;
  created_at: number;
  started_at?: number | null;
  finished_at?: number | null;
};

export type NodeDetail = Omit<NodeInfo, "prompt_truncated"> & {
  system_context_snapshot: string;
  launch_instructions_snapshot: string;
  prompt_truncated?: false;
};

export type ContextBundleSource = {
  scope: string;
  kind: string;
  path: string;
  sha256: string;
  chars: number;
  raw_chars?: number;
  injection: string;
  plug_id?: string;
  truncated?: boolean;
};

export type ContextBundlePlugRef = {
  id: string;
  role?: string;
  injection?: string | null;
  enabled?: boolean;
  auto_update?: boolean;
  source?: string;
  color?: string;
  title?: string;
};

export type ContextBundleSources = {
  sources: ContextBundleSource[];
  active_planspace?: ContextBundlePlugRef | null;
};

export type ContextBundle = ContextBundleSources & {
  bundle_id: string;
  created_at: number;
  project_id?: string;
  node_id?: string;
  project_binding_id?: string | null;
  /** The lane the node belonged to at launch. A frozen key name that outlived
   * the project cursor it was named for; the backend writes the node's lane. */
  active_planspace_id?: string | null;
  system_text?: string;
  turn_text?: string;
};

export type ContextSpacePlugSummary = {
  id: string;
  kind: string;
  slug: string;
  role?: string;
  injection?: string | null;
  enabled: boolean;
  auto_update: boolean;
  source: string;
  hidden?: boolean;
  archived_at?: number | null;
  exists: boolean;
  path?: string | null;
  title: string;
  description?: string | null;
  color?: string | null;
  mode?: PlanspaceMode;
};

export type ContextSpaceBindingSummary = {
  id: string;
  path: string;
  title: string;
  project_name?: string | null;
  plugs: ContextSpacePlugSummary[];
};

export type SessionContextSpaceInfo = {
  root: string;
  exists: boolean;
  project_context_binding_id?: string | null;
  resolved_binding_id?: string | null;
  planspace_view?: Record<string, { hidden?: boolean }>;
  context_file?: {
    exists: boolean;
  };
  context_refresh?: {
    running: boolean;
    mode?: "init" | "refresh" | string;
    started_at?: number;
  };
  bindings: ContextSpaceBindingSummary[];
  bootstrap?: {
    context_root: string;
    binding_id: string;
    planspace_id: string;
    created: string[];
  };
};

export type EventRecord = {
  seq: number;
  event: ServerEvent;
};

export type NodeDiff = {
  kind: "commit_diff" | "working_tree" | string;
  text: string;
  error?: string | null;
};

export type SessionFileRole = "context";

export type SessionFile = {
  role: SessionFileRole;
  path: string;
  text: string;
  mtime: number;
  last_writer: {
    kind: "node" | "context-refresh" | "hand" | string;
    node_id?: string;
    updated_at?: number;
    source?: string;
    previous?: string;
  };
};

export type ArtifactFile = {
  name: string;
  text: string;
  bytes: number;
  mtime: number;
  sha256: string;
  truncated: boolean;
};

export type SkillSummary = {
  id: string;
  kind: "skill";
  slug: string;
  name: string;
  title: string;
  description: string;
  path: string;
  files: string[];
  body?: string;
  content_hash: string;
  version?: string | null;
  dependencies?: string[];
  import_source?: string;
  import_kind?: string;
  imported_at?: number;
  package_id?: string;
  package_members?: string[];
  auto_attach_package?: boolean;
};

export type SkillDetail = SkillSummary & {
  body: string;
};

/** Where a relative Markdown href resolves from; mirrors the backend model. */
export type MarkdownLinkBase =
  | { kind: "project-root" }
  | { kind: "project-file"; path: string }
  | { kind: "artifact"; path: string };

/** The backend's ruling on one Markdown link. */
export type MarkdownLinkVerdict = {
  verdict: "markdown" | "reveal" | "missing";
  path: string | null;
  relative_path: string | null;
  reason: string | null;
};

export type MarkdownFile = {
  path: string;
  absolute_path: string;
  text: string;
  truncated: boolean;
};

/** Absolute store paths for one node (`GET /sessions/{id}/nodes/{nid}/paths`).
 * The store copy, not the workspace one: it survives reruns and keeps the
 * preview beside the published artifacts. Reported even before the files
 * exist, so a path is copyable while the node is still running. */
export type NodePaths = {
  node_dir: string;
  preview_path: string;
  artifacts_dir: string;
  /** Published artifact name to its absolute path. */
  artifact_paths: Record<string, string>;
};

export type NodePosition = { x: number; y: number; space: string };

export type FeishuRegistration = {
  mode: "create" | "join";
  state: "starting" | "polling" | "succeeded" | "failed" | "cancelled";
  /* Present only while polling. It carries the device code, so it is
   * rendered locally and never sent to a third-party QR service. */
  url: string | null;
  expires_at: number | null;
  error: string | null;
  detail: string | null;
  started_at: number;
  app_id: string | null;
};

export type FeishuStatus = {
  installed: boolean;
  sdk: string;
  runtime_owner: boolean;
  configured: boolean;
  enabled: boolean;
  brand: "feishu" | "lark";
  app_id: string | null;
  binding_source: "created" | "joined" | "manual" | null;
  bound: { open_id: string; at: number | null } | null;
  host: { id: string; label: string; color: string };
  connection: {
    state: "off" | "connecting" | "connected" | "error";
    detail: string | null;
    since: number | null;
  };
  online_connections: { count: number | null; checked_at: number; error: string | null } | null;
  scopes: {
    granted?: string[];
    unexpected?: string[];
    missing?: string[];
    error?: string;
    checked_at: number;
  } | null;
  relay: { pending: number; last_poll_at: number | null; last_poll_error: string | null };
  usage_this_month: { month: string; calls: number; by_kind: Record<string, number> };
  quota_exhausted: boolean;
  last_error: string | null;
  delay_seconds: number;
  poll_seconds: number;
  pairing: { code: string; expires_at: number } | null;
  registration: FeishuRegistration | null;
};

export type FeishuSettingsPatch = Partial<{
  enabled: boolean;
  brand: "feishu" | "lark";
  app_id: string;
  app_secret: string;
  delay_seconds: number;
  poll_seconds: number;
}>;

export type RemoteAnswerChannel = "none" | "feishu" | "wecom";

export type RemoteAnswersStatus = {
  channel: RemoteAnswerChannel;
  runtime_owner: boolean;
};

export type WecomRegistration = {
  state: "starting" | "polling" | "succeeded" | "failed" | "cancelled";
  /* Present only while polling: the QR payload, rendered locally. */
  url: string | null;
  /* The scan page, to open on this computer instead of scanning. */
  page_url: string | null;
  expires_at: number | null;
  error: string | null;
  detail: string | null;
  started_at: number;
  bot_id: string | null;
};

export type WecomStatus = {
  installed: boolean;
  package: string;
  runtime_owner: boolean;
  configured: boolean;
  enabled: boolean;
  bot_id: string | null;
  binding_source: "created" | "manual" | null;
  bound: { userid: string; at: number | null } | null;
  /* source.desc_color on the cards: 0 grey, 1 black, 2 red, 3 green. */
  host: { id: string; label: string; color: number };
  connection: {
    state: "off" | "connecting" | "connected" | "error" | "kicked";
    detail: string | null;
    since: number | null;
  };
  pending: number;
  last_error: string | null;
  delay_seconds: number;
  pairing: { code: string; expires_at: number } | null;
  registration: WecomRegistration | null;
};

/** Meeting × WeCom relay state, from ``GET /meeting/relay/status``. */
export type MeetingRelayStatus = {
  attached: boolean;
  meeting_id: string | null;
  bound_userid: string | null;
  connection: string;
  available: boolean;
  reason: string;
};

export type WecomSettingsPatch = Partial<{
  enabled: boolean;
  bot_id: string;
  secret: string;
  delay_seconds: number;
}>;

/* ── code reading (`/sessions/{sid}/code/*`) ───────────────────────────── */

export type CodeTreeEntry = { path: string; size: number; directory?: boolean };

export type CodeTree = {
  root_name: string;
  is_git: boolean;
  truncated: boolean;
  files: CodeTreeEntry[];
};

export type CodeFile = {
  path: string;
  text: string;
  sha256: string;
  size: number;
  language: "python" | "other";
  binary: boolean;
  too_large: boolean;
};

export type CodeIndexStatus = {
  state: "idle" | "running" | "ready" | "error";
  phase: "parse" | "resolve" | null;
  done: number;
  total: number;
  failed: number;
  updated_at: number | null;
  error: string | null;
};

export type CodeTarget = { path: string; line: number; col: number; end_col: number };

export type CodeSymbol = {
  kind: string;
  name: string;
  qualname: string;
  signature: string;
  type: string | null;
  doc: string | null;
  /** `null`: hover only (builtins and anything outside the project). */
  target: CodeTarget | null;
  external: boolean;
  origin?: "builtin" | "external";
  /** Builtins: the analysing interpreter's version, e.g. "3.13". */
  python?: string;
};

export type CodeAnalysis = {
  v: number;
  path: string;
  sha256: string;
  syntax_error: { line: number; col: number; msg: string } | null;
  /** Groups of five: Δline, Δcol, length, type, modifiers (LSP-style). */
  tokens: number[];
  /** Pairs: token index, symbol index. */
  refs: number[];
  symbols: CodeSymbol[];
};
