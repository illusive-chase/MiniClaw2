import type {
  ActiveNodesResponse,
  ContextBundle,
  ContextBundleSources,
  EventRecord,
  NodeDiff,
  NodeInfo,
  NodeDetail,
  NodeSearchResponse,
  NodePaths,
  ModelPreset,
  GlobalDefaults,
  CodeReviewSettings,
  GlobalState,
  ToolRequestSettings,
  SelfUpdateApplyResult,
  SelfUpdateState,
  DaemonUpdateRun,
  HostProfile,
  HostsResponse,
  SyncLocalSettings,
  EnvWrapperProvider,
  EnvWrapperSettings,
  SyncOverview,
  ReviewBrief,
  NodeCategory,
  ReviewSubtype,
  PlanspaceMode,
  TemplateSummary,
  TemplateDetail,
  TemplateInstanceRecord,
  SessionFile,
  SessionFileRole,
  NodePosition,
  SessionInfo,
  RemoteAccessConfig,
  SessionContextSpaceInfo,
  ArtifactFile,
  ArtifactMode,
  GitState,
  GitStatus,
  SkillSelection,
  SkillSummary,
  SkillDetail,
  HomeItem,
  HomeLayout,
  ProjectIcon,
  MarkdownLinkBase,
  MarkdownLinkVerdict,
  MarkdownFile,
  FeishuRegistration,
  FeishuSettingsPatch,
  FeishuStatus,
  RemoteAnswerChannel,
  RemoteAnswersStatus,
  WecomRegistration,
  WecomSettingsPatch,
  WecomStatus,
  MeetingRelayStatus,
  GateRelayUpdated,
  CodeAnalysis,
  CodeFile,
  CodeIndexStatus,
  CodeTree,
} from "./types";
import type { TemplateRewritePayload } from "./templateEditor";
import type { DiffArtifact } from "./components/DiffViewer";
import {
  parseMeetingHistoryDetail,
  parseMeetingHistoryList,
  type MeetingGateInfo,
  type MeetingHistoryDetail,
  type MeetingHistorySummary,
  type MeetingModelCatalog,
  type MeetingSpeechModel,
  type MeetingTokenResponse,
} from "./meeting";
import { toNodeInfo } from "./nodeProjection";

export const AUTH_REQUIRED_EVENT = "miniclaw2:auth-required";

function notifyAuthRequired(state: string | null): void {
  if (state === "auth_required" && typeof window !== "undefined") {
    window.dispatchEvent(new Event(AUTH_REQUIRED_EVENT));
  }
}

/** The backend's `state` alongside `detail`; see `MigrationError.payload()`. */
export type ErrorBody = { detail: string | null; state: string | null };

export class ApiError extends Error {
  readonly status: number;
  readonly detail: string | null;
  readonly state: string | null;

  constructor(operation: string, status: number, body: string | ErrorBody | null) {
    const { detail, state } = typeof body === "string" || body === null
      ? { detail: body, state: null }
      : body;
    super(`${operation} failed: ${status}${detail ? `: ${detail}` : ""}`);
    this.name = "ApiError";
    this.status = status;
    this.detail = detail;
    this.state = state;
    notifyAuthRequired(state);
  }
}

export async function readErrorDetail(res: Response): Promise<ErrorBody> {
  const contentType = res.headers.get("content-type") ?? "";
  if (contentType.includes("application/json")) {
    try {
      const body: unknown = await res.json();
      if (body && typeof body === "object") {
        const raw = (body as { state?: unknown }).state;
        const state = typeof raw === "string" ? raw : null;
        notifyAuthRequired(state);
        if (!("detail" in body)) return { detail: null, state };
        const detail = (body as { detail?: unknown }).detail;
        if (typeof detail === "string") return { detail, state };
        if (detail && typeof detail === "object" && "message" in detail) {
          const message = (detail as { message?: unknown }).message;
          if (typeof message === "string") return { detail: message, state };
        }
        return { detail: JSON.stringify(detail), state };
      }
    } catch {
      return { detail: null, state: null };
    }
    return { detail: null, state: null };
  }
  const text = await res.text();
  return { detail: text || null, state: null };
}

export type AuthState = {
  required: boolean;
  authenticated: boolean;
  locked: boolean;
};

export async function getAuthState(): Promise<AuthState> {
  const res = await fetch("/auth/state");
  if (!res.ok) {
    throw new ApiError("getAuthState", res.status, await readErrorDetail(res));
  }
  return res.json();
}

export async function loginWithPasscode(passcode: string): Promise<void> {
  const res = await fetch("/auth/login", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ passcode }),
  });
  if (!res.ok) {
    throw new ApiError("loginWithPasscode", res.status, await readErrorDetail(res));
  }
}

export async function logoutWebSession(): Promise<void> {
  const res = await fetch("/auth/logout", { method: "POST" });
  if (!res.ok) {
    throw new ApiError("logoutWebSession", res.status, await readErrorDetail(res));
  }
}

export async function createSession(
  body: {
    cwd?: string;
    model_preset_id?: string;
    auto_commit?: boolean;
    preferred_language?: string | null;
    concurrency?: number;
    temporary?: boolean;
    persistence_mode?: "durable" | "ephemeral" | "remote";
    remote?: {
      target_id: string;
      root_path: string;
    };
    remote_access?: RemoteAccessConfig;
    remote_initialization?: "existing" | "cloned" | "init";
    remote_clone_url?: string;
    name: string;
    icon: ProjectIcon;
    create_missing_cwd?: boolean;
  },
): Promise<SessionInfo> {
  const res = await fetch("/sessions", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!res.ok) {
    throw new ApiError("createSession", res.status, await readErrorDetail(res));
  }
  return res.json();
}

export async function syncRemoteProjection(id: string): Promise<{
  ok: boolean;
  file_count: number;
  distorted_paths: string[];
  projection_synced_at: number;
}> {
  const res = await fetch(`/sessions/${encodeURIComponent(id)}/projection/sync`, {
    method: "POST",
  });
  if (!res.ok) {
    throw new ApiError(
      "syncRemoteProjection",
      res.status,
      await readErrorDetail(res),
    );
  }
  return res.json();
}

export async function listModelPresets(): Promise<ModelPreset[]> {
  const res = await fetch("/model-presets");
  if (!res.ok) throw new Error(`listModelPresets failed: ${res.status}`);
  return res.json();
}

export async function getGlobalState(): Promise<GlobalState> {
  const res = await fetch("/global-state");
  if (!res.ok) throw new ApiError("getGlobalState", res.status, await readErrorDetail(res));
  return res.json();
}

export type SyncProgress = {
  phase: string;
  detail: string;
  started_at: number | null;
  phase_started_at: number | null;
};

export async function getMigrationStatus(signal?: AbortSignal): Promise<{
  state: string; detail: string; target: number; minimum: number; sync_progress?: SyncProgress;
}> {
  const res = await fetch("/migrations/status", { signal });
  if (!res.ok) throw new ApiError("getMigrationStatus", res.status, await readErrorDetail(res));
  return res.json();
}

export type MigrationStep = {
  source: number; target: number; summary: string; contract: string; destructive: boolean;
};

/** Read-only; it never records a confirmation. Reachable while storage is blocked. */
export type MigrationPlan = {
  source: number;
  target: number;
  minimum: number;
  steps: MigrationStep[];
  local_destructive_steps: MigrationStep[];
  sync_confirmation: string[];
  sync_confirmation_contracts: MigrationStep[];
  sync_confirmation_note: string;
  confirmation_hosts: { host_id: string; label: string; local: boolean }[];
  confirmation_hosts_note: string;
  layout_impact: unknown[];
  layout_recovery: unknown[];
  layout_note: string;
  note: string;
};

export async function getMigrationPlan(signal?: AbortSignal): Promise<MigrationPlan> {
  const res = await fetch("/migrations/plan", { signal });
  if (!res.ok) throw new ApiError("getMigrationPlan", res.status, await readErrorDetail(res));
  return res.json();
}

export async function setupSync(remoteUrl: string): Promise<GlobalState> {
  const res = await fetch("/global-state/sync/setup", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      remote_url: remoteUrl,
      privacy_acknowledged: true,
    }),
  });
  if (!res.ok) {
    throw new ApiError("setupSync", res.status, await readErrorDetail(res));
  }
  return res.json();
}

export async function syncNow(): Promise<GlobalState> {
  const res = await fetch("/global-state/sync", { method: "POST" });
  if (!res.ok) {
    throw new ApiError("syncNow", res.status, await readErrorDetail(res));
  }
  return res.json();
}

export async function checkSyncRemote(): Promise<GlobalState> {
  const res = await fetch("/global-state/sync/check", { method: "POST" });
  if (!res.ok) {
    throw new ApiError("checkSyncRemote", res.status, await readErrorDetail(res));
  }
  return res.json();
}

export async function updateGlobalDefaults(
  body: Partial<GlobalDefaults>,
): Promise<GlobalState> {
  const res = await fetch("/global-state/defaults", {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!res.ok) {
    throw new ApiError("updateGlobalDefaults", res.status, await readErrorDetail(res));
  }
  return res.json();
}

export async function updateCodeReviewSettings(
  body: CodeReviewSettings,
): Promise<GlobalState> {
  const res = await fetch("/global-state/code-review", {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!res.ok) {
    throw new ApiError(
      "updateCodeReviewSettings",
      res.status,
      await readErrorDetail(res),
    );
  }
  return res.json();
}

export async function updateToolRequestSettings(
  body: Partial<ToolRequestSettings>,
): Promise<GlobalState> {
  const res = await fetch("/global-state/tool-requests", {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!res.ok) {
    throw new ApiError(
      "updateToolRequestSettings",
      res.status,
      await readErrorDetail(res),
    );
  }
  return res.json();
}

export async function getFeishuStatus(refresh = false): Promise<FeishuStatus> {
  const res = await fetch(`/feishu/status${refresh ? "?refresh=true" : ""}`);
  if (!res.ok) throw new ApiError("getFeishuStatus", res.status, await readErrorDetail(res));
  return res.json();
}

export async function updateFeishuSettings(body: FeishuSettingsPatch): Promise<FeishuStatus> {
  const res = await fetch("/feishu/settings", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!res.ok) throw new ApiError("updateFeishuSettings", res.status, await readErrorDetail(res));
  return res.json();
}

export async function beginFeishuRegistration(
  mode: "create" | "join",
  appId?: string,
): Promise<FeishuRegistration> {
  const res = await fetch("/feishu/register", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ mode, app_id: appId ?? null }),
  });
  if (!res.ok) throw new ApiError("beginFeishuRegistration", res.status, await readErrorDetail(res));
  return res.json();
}

export async function getFeishuRegistration(): Promise<FeishuRegistration | null> {
  const res = await fetch("/feishu/register");
  if (!res.ok) throw new ApiError("getFeishuRegistration", res.status, await readErrorDetail(res));
  return res.json();
}

export async function cancelFeishuRegistration(): Promise<FeishuRegistration | null> {
  const res = await fetch("/feishu/register", { method: "DELETE" });
  if (!res.ok) throw new ApiError("cancelFeishuRegistration", res.status, await readErrorDetail(res));
  return res.json();
}

export async function startFeishuPairing(): Promise<{ code: string; expires_at: number }> {
  const res = await fetch("/feishu/pairing", { method: "POST" });
  if (!res.ok) throw new ApiError("startFeishuPairing", res.status, await readErrorDetail(res));
  return res.json();
}

/** `state` of the 409 when some cards could not be retired before unbinding. */
export const FEISHU_CARDS_UNRETIRED = "feishu_cards_unretired";

export async function unbindFeishu(force = false): Promise<FeishuStatus> {
  const res = await fetch(`/feishu/binding${force ? "?force=true" : ""}`, { method: "DELETE" });
  if (!res.ok) throw new ApiError("unbindFeishu", res.status, await readErrorDetail(res));
  return res.json();
}

export async function sendFeishuTest(): Promise<void> {
  const res = await fetch("/feishu/test", { method: "POST" });
  if (!res.ok) throw new ApiError("sendFeishuTest", res.status, await readErrorDetail(res));
}

/** The active remote-answer channel's view of a project's open gates. */
export async function listGateRelays(
  sessionId: string,
): Promise<Record<string, GateRelayUpdated>> {
  const res = await fetch(`/sessions/${encodeURIComponent(sessionId)}/gate-relays`);
  if (!res.ok) throw new ApiError("listGateRelays", res.status, await readErrorDetail(res));
  return res.json();
}

export async function getRemoteAnswers(): Promise<RemoteAnswersStatus> {
  const res = await fetch("/remote-answers");
  if (!res.ok) throw new ApiError("getRemoteAnswers", res.status, await readErrorDetail(res));
  return res.json();
}

export async function setRemoteAnswerChannel(channel: RemoteAnswerChannel): Promise<RemoteAnswersStatus> {
  const res = await fetch("/remote-answers", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ channel }),
  });
  if (!res.ok) throw new ApiError("setRemoteAnswerChannel", res.status, await readErrorDetail(res));
  return res.json();
}

export async function getWecomStatus(): Promise<WecomStatus> {
  const res = await fetch("/wecom/status");
  if (!res.ok) throw new ApiError("getWecomStatus", res.status, await readErrorDetail(res));
  return res.json();
}

export async function updateWecomSettings(body: WecomSettingsPatch): Promise<WecomStatus> {
  const res = await fetch("/wecom/settings", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!res.ok) throw new ApiError("updateWecomSettings", res.status, await readErrorDetail(res));
  return res.json();
}

export async function beginWecomRegistration(): Promise<WecomRegistration> {
  const res = await fetch("/wecom/register", { method: "POST" });
  if (!res.ok) throw new ApiError("beginWecomRegistration", res.status, await readErrorDetail(res));
  return res.json();
}

export async function getWecomRegistration(): Promise<WecomRegistration | null> {
  const res = await fetch("/wecom/register");
  if (!res.ok) throw new ApiError("getWecomRegistration", res.status, await readErrorDetail(res));
  return res.json();
}

export async function cancelWecomRegistration(): Promise<WecomRegistration | null> {
  const res = await fetch("/wecom/register", { method: "DELETE" });
  if (!res.ok) throw new ApiError("cancelWecomRegistration", res.status, await readErrorDetail(res));
  return res.json();
}

export async function startWecomPairing(): Promise<{ code: string; expires_at: number }> {
  const res = await fetch("/wecom/pairing", { method: "POST" });
  if (!res.ok) throw new ApiError("startWecomPairing", res.status, await readErrorDetail(res));
  return res.json();
}

export async function reconnectWecom(): Promise<WecomStatus> {
  const res = await fetch("/wecom/reconnect", { method: "POST" });
  if (!res.ok) throw new ApiError("reconnectWecom", res.status, await readErrorDetail(res));
  return res.json();
}

export async function unbindWecom(): Promise<WecomStatus> {
  const res = await fetch("/wecom/binding", { method: "DELETE" });
  if (!res.ok) throw new ApiError("unbindWecom", res.status, await readErrorDetail(res));
  return res.json();
}

export async function getMeetingRelayStatus(): Promise<MeetingRelayStatus> {
  const res = await fetch("/meeting/relay/status");
  if (!res.ok) throw new ApiError("getMeetingRelayStatus", res.status, await readErrorDetail(res));
  return res.json();
}

export async function attachMeetingRelay(meetingId: string): Promise<MeetingRelayStatus> {
  const res = await fetch("/meeting/relay/attach", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ meeting_id: meetingId }),
  });
  if (!res.ok) throw new ApiError("attachMeetingRelay", res.status, await readErrorDetail(res));
  return res.json();
}

export async function detachMeetingRelay(meetingId?: string): Promise<MeetingRelayStatus> {
  const res = await fetch("/meeting/relay/detach", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(meetingId ? { meeting_id: meetingId } : {}),
  });
  if (!res.ok) throw new ApiError("detachMeetingRelay", res.status, await readErrorDetail(res));
  return res.json();
}

export async function sendWecomTest(): Promise<void> {
  const res = await fetch("/wecom/test", { method: "POST" });
  if (!res.ok) throw new ApiError("sendWecomTest", res.status, await readErrorDetail(res));
}

export async function getSelfUpdate(): Promise<SelfUpdateState> {
  const res = await fetch("/self-update");
  if (!res.ok) throw new ApiError("getSelfUpdate", res.status, await readErrorDetail(res));
  return res.json();
}

export async function checkSelfUpdate(): Promise<SelfUpdateState> {
  const res = await fetch("/self-update/check", { method: "POST" });
  if (!res.ok) throw new ApiError("checkSelfUpdate", res.status, await readErrorDetail(res));
  return res.json();
}

export async function applySelfUpdate(): Promise<SelfUpdateApplyResult> {
  const res = await fetch("/self-update/apply", { method: "POST" });
  if (!res.ok) throw new ApiError("applySelfUpdate", res.status, await readErrorDetail(res));
  return res.json();
}

export type HealthState = {
  status: "ok" | "maintenance";
  head: string | null;
  boot_id: string;
  daemon: boolean;
};

/** Reachable without a passcode session; also polled while the backend restarts. */
export async function getHealth(signal?: AbortSignal): Promise<HealthState> {
  const res = await fetch("/health", { signal, cache: "no-store" });
  if (!res.ok) throw new ApiError("getHealth", res.status, await readErrorDetail(res));
  return res.json();
}

export async function getSelfUpdateProgress(): Promise<{
  daemon: boolean; phase?: string; update: DaemonUpdateRun | null;
}> {
  const res = await fetch("/self-update/progress", { cache: "no-store" });
  if (!res.ok) throw new ApiError("getSelfUpdateProgress", res.status, await readErrorDetail(res));
  return res.json();
}

export async function getSelfUpdateLastRun(): Promise<DaemonUpdateRun | null> {
  const res = await fetch("/self-update/last-run");
  if (!res.ok) throw new ApiError("getSelfUpdateLastRun", res.status, await readErrorDetail(res));
  return res.json();
}

/** Local refs and cached scans only; never contacts a remote. */
export async function getSyncOverview(): Promise<SyncOverview> {
  const res = await fetch("/sync-overview");
  if (!res.ok) throw new ApiError("getSyncOverview", res.status, await readErrorDetail(res));
  return res.json();
}

export async function refreshSyncOverview(): Promise<SyncOverview> {
  const res = await fetch("/sync-overview/refresh", { method: "POST" });
  if (!res.ok) throw new ApiError("refreshSyncOverview", res.status, await readErrorDetail(res));
  return res.json();
}

export async function updateSyncLocalSettings(
  body: Partial<SyncLocalSettings>,
): Promise<SyncLocalSettings> {
  const res = await fetch("/global-state/sync-local", {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!res.ok) throw new ApiError("updateSyncLocalSettings", res.status, await readErrorDetail(res));
  return res.json();
}

export async function getEnvWrapper(provider: EnvWrapperProvider): Promise<EnvWrapperSettings> {
  const res = await fetch(`/global-state/${provider}-env`);
  if (!res.ok) throw new ApiError("getEnvWrapper", res.status, await readErrorDetail(res));
  return res.json();
}

export async function updateEnvWrapper(
  provider: EnvWrapperProvider,
  body: Partial<Pick<EnvWrapperSettings, "enabled" | "script_path">>,
): Promise<EnvWrapperSettings> {
  const res = await fetch(`/global-state/${provider}-env`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!res.ok) throw new ApiError("updateEnvWrapper", res.status, await readErrorDetail(res));
  return res.json();
}

export async function listHosts(): Promise<HostsResponse> {
  const res = await fetch("/hosts");
  if (!res.ok) throw new ApiError("listHosts", res.status, await readErrorDetail(res));
  return res.json();
}

export async function updateOwnHost(
  body: Partial<Pick<HostProfile, "label" | "icon" | "color">>,
): Promise<HostProfile> {
  const res = await fetch("/hosts/self", {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!res.ok) throw new ApiError("updateOwnHost", res.status, await readErrorDetail(res));
  return res.json();
}

export async function createModelPreset(preset: ModelPreset): Promise<GlobalState> {
  const res = await fetch("/global-state/model-presets", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(preset),
  });
  if (!res.ok) {
    throw new ApiError("createModelPreset", res.status, await readErrorDetail(res));
  }
  return res.json();
}

export async function replaceModelPreset(preset: ModelPreset): Promise<GlobalState> {
  const res = await fetch(`/global-state/model-presets/${encodeURIComponent(preset.id)}`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(preset),
  });
  if (!res.ok) {
    throw new ApiError("replaceModelPreset", res.status, await readErrorDetail(res));
  }
  return res.json();
}

export async function deleteModelPreset(presetId: string): Promise<void> {
  const res = await fetch(
    `/global-state/model-presets/${encodeURIComponent(presetId)}`,
    { method: "DELETE" },
  );
  if (!res.ok) {
    throw new ApiError("deleteModelPreset", res.status, await readErrorDetail(res));
  }
}

export async function reorderModelPresets(ids: string[]): Promise<GlobalState> {
  const res = await fetch("/global-state/model-presets/order", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ ids }),
  });
  if (!res.ok) {
    throw new ApiError("reorderModelPresets", res.status, await readErrorDetail(res));
  }
  return res.json();
}

export async function duplicateModelPreset(
  presetId: string,
): Promise<{ state: GlobalState; preset: ModelPreset }> {
  const res = await fetch(
    `/global-state/model-presets/${encodeURIComponent(presetId)}/duplicate`,
    { method: "POST" },
  );
  if (!res.ok) {
    throw new ApiError("duplicateModelPreset", res.status, await readErrorDetail(res));
  }
  return res.json();
}

export type BatchModelPresetResult = {
  state: GlobalState;
  deleted: string[];
  updated: string[];
  created: { source_id: string; id: string }[];
  skipped: { id: string; reason: string }[];
};

export async function batchModelPresets(body: {
  action: "delete" | "set_status" | "duplicate";
  ids: string[];
  status?: "active" | "compatibility";
}): Promise<BatchModelPresetResult> {
  const res = await fetch("/global-state/model-presets/batch", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!res.ok) {
    throw new ApiError("batchModelPresets", res.status, await readErrorDetail(res));
  }
  return res.json();
}

export async function getHome(): Promise<HomeLayout> {
  const res = await fetch("/home");
  if (!res.ok) throw new ApiError("getHome", res.status, await readErrorDetail(res));
  return res.json();
}

/* Compare-and-swap: a 409 means another edit landed since `baseRevision` was
 * read, and the caller should refetch and replay its edit on top. */
export async function putHome(items: HomeItem[], baseRevision: string): Promise<HomeLayout> {
  const res = await fetch("/home", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ items, base_revision: baseRevision }),
  });
  if (!res.ok) throw new ApiError("putHome", res.status, await readErrorDetail(res));
  return res.json();
}

export async function updateSessionIcon(id: string, icon: ProjectIcon): Promise<SessionInfo> {
  const res = await fetch(`/sessions/${id}/icon`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(icon),
  });
  if (!res.ok) {
    throw new ApiError("updateSessionIcon", res.status, await readErrorDetail(res));
  }
  return res.json();
}

let listSessionsInFlight: Promise<SessionInfo[]> | null = null;

export function listSessions(): Promise<SessionInfo[]> {
  if (listSessionsInFlight) return listSessionsInFlight;

  const request = (async () => {
    const res = await fetch("/sessions");
    if (!res.ok) throw new Error(`listSessions failed: ${res.status}`);
    return res.json() as Promise<SessionInfo[]>;
  })();
  listSessionsInFlight = request;
  const clear = () => {
    if (listSessionsInFlight === request) listSessionsInFlight = null;
  };
  void request.then(clear, clear);
  return request;
}

export async function listActiveNodes(): Promise<ActiveNodesResponse> {
  const res = await fetch("/active-nodes");
  if (!res.ok) {
    throw new ApiError("listActiveNodes", res.status, await readErrorDetail(res));
  }
  return res.json();
}

export async function getSession(id: string): Promise<SessionInfo> {
  const res = await fetch(`/sessions/${id}`);
  if (!res.ok) throw new Error(`getSession failed: ${res.status}`);
  return res.json();
}

export async function getGitState(sessionId: string): Promise<GitState> {
  const res = await fetch(`/sessions/${sessionId}/git`);
  if (!res.ok) throw new ApiError("getGitState", res.status, await readErrorDetail(res));
  return res.json();
}

export async function getWorkingTreeDiff(sessionId: string): Promise<DiffArtifact> {
  const res = await fetch(`/sessions/${sessionId}/git/diff`);
  if (!res.ok) {
    throw new ApiError("getWorkingTreeDiff", res.status, await readErrorDetail(res));
  }
  return res.json();
}

export async function gitCommit(
  sessionId: string,
  message: string,
): Promise<{ node: NodeDetail }> {
  const res = await fetch(`/sessions/${sessionId}/git/commit`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ message }),
  });
  if (!res.ok) throw new ApiError("gitCommit", res.status, await readErrorDetail(res));
  return res.json();
}

/** Spawn a code-review node.
 *
 * `planspaceId` is the lane to file the review in. Passing `null` is
 * meaningful, not a fallback: with no lane in focus the review is created
 * unlaned rather than guessed into an arbitrary direction.
 */
export async function gitReview(
  sessionId: string,
  planspaceId: string | null,
): Promise<{ node: NodeDetail }> {
  const res = await fetch(`/sessions/${sessionId}/git/review`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ planspace_id: planspaceId }),
  });
  if (!res.ok) throw new ApiError("gitReview", res.status, await readErrorDetail(res));
  return res.json();
}

export async function gitPull(sessionId: string): Promise<{ node: NodeDetail }> {
  const res = await fetch(`/sessions/${sessionId}/git/pull`, { method: "POST" });
  if (!res.ok) throw new ApiError("gitPull", res.status, await readErrorDetail(res));
  return res.json();
}

export async function gitPush(sessionId: string): Promise<{ status: GitStatus }> {
  const res = await fetch(`/sessions/${sessionId}/git/push`, { method: "POST" });
  if (!res.ok) throw new ApiError("gitPush", res.status, await readErrorDetail(res));
  return res.json();
}

export async function deleteSession(id: string): Promise<void> {
  const res = await fetch(`/sessions/${id}`, { method: "DELETE" });
  if (!res.ok) throw new Error(`deleteSession failed: ${res.status}`);
}

export class ArchiveBusyError extends Error {
  busy: string[];

  constructor(busy: string[]) {
    super(`archive blocked by: ${busy.join(", ")}`);
    this.name = "ArchiveBusyError";
    this.busy = busy;
  }
}

async function throwArchiveError(operation: string, res: Response): Promise<never> {
  const body: unknown = await res.json().catch(() => null);
  const detail = (body as { detail?: unknown } | null)?.detail;
  const busy = (detail as { busy?: unknown } | undefined)?.busy;
  if (Array.isArray(busy)) {
    throw new ArchiveBusyError(
      busy.filter((value): value is string => typeof value === "string"),
    );
  }
  throw new ApiError(
    operation,
    res.status,
    typeof detail === "string" ? detail : detail ? JSON.stringify(detail) : null,
  );
}

export async function setSessionArchived(
  id: string,
  archived: boolean,
): Promise<SessionInfo> {
  const res = await fetch(`/sessions/${id}/archive`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ archived }),
  });
  if (!res.ok) {
    await throwArchiveError("setSessionArchived", res);
  }
  return res.json();
}

export async function getSessionContextSpace(
  sessionId: string,
): Promise<SessionContextSpaceInfo> {
  const res = await fetch(`/sessions/${sessionId}/contextspace`);
  if (!res.ok) throw new Error(`getSessionContextSpace failed: ${res.status}`);
  return res.json();
}

export type CreateBlankPlanspacePayload = {
  title?: string;
  seed: string;
  mode: PlanspaceMode;
  model_preset_id?: string;
};

export async function createBlankPlanspace(
  sessionId: string,
  body: CreateBlankPlanspacePayload,
): Promise<{
  planspace_id: string;
  binding_id: string;
  node_id: string;
}> {
  const res = await fetch(`/sessions/${sessionId}/planspaces/blank`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!res.ok) throw new Error(`createBlankPlanspace failed: ${res.status}`);
  return res.json();
}

export async function updatePlanspaceMode(
  sessionId: string,
  planspaceId: string,
  mode: PlanspaceMode,
): Promise<SessionContextSpaceInfo> {
  const res = await fetch(
    `/sessions/${sessionId}/planspaces/${encodeURIComponent(planspaceId)}/mode`,
    {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ mode }),
    },
  );
  if (!res.ok) throw new Error(`updatePlanspaceMode failed: ${res.status}`);
  return res.json();
}

export async function setPlanspaceArchived(
  sessionId: string,
  planspaceId: string,
  archived: boolean,
): Promise<SessionContextSpaceInfo> {
  const res = await fetch(
    `/sessions/${sessionId}/planspaces/${encodeURIComponent(planspaceId)}/archive`,
    {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ archived }),
    },
  );
  if (!res.ok) {
    await throwArchiveError("setPlanspaceArchived", res);
  }
  return res.json();
}

/** Raised when the lane still holds queued or running nodes. */
export class DeletePlanspaceBusyError extends Error {
  busy: string[];

  constructor(busy: string[]) {
    super(`deletePlanspace blocked by: ${busy.join(", ")}`);
    this.name = "DeletePlanspaceBusyError";
    this.busy = busy;
  }
}

export async function deletePlanspace(
  sessionId: string,
  planspaceId: string,
): Promise<SessionContextSpaceInfo> {
  const res = await fetch(
    `/sessions/${sessionId}/planspaces/${encodeURIComponent(planspaceId)}`,
    { method: "DELETE" },
  );
  if (res.ok) return res.json();
  let detail: string | null = null;
  try {
    const body: unknown = await res.json();
    const raw = (body as { detail?: unknown } | null)?.detail;
    const busy = (raw as { busy?: unknown } | undefined)?.busy;
    if (Array.isArray(busy)) {
      throw new DeletePlanspaceBusyError(
        busy.filter((value): value is string => typeof value === "string"),
      );
    }
    detail = typeof raw === "string" ? raw : raw ? JSON.stringify(raw) : null;
  } catch (err) {
    if (err instanceof DeletePlanspaceBusyError) throw err;
  }
  throw new ApiError("deletePlanspace", res.status, detail);
}

export async function promoteVirtual(
  sessionId: string,
  nodeId: string,
): Promise<{
  ok: boolean;
  node_id: string;
  node: NodeDetail;
  already_promoted?: boolean;
}> {
  const res = await fetch(
    `/sessions/${sessionId}/virtuals/${encodeURIComponent(nodeId)}/promote`,
    { method: "POST" },
  );
  if (!res.ok) {
    throw new ApiError("promoteVirtual", res.status, await readErrorDetail(res));
  }
  return res.json();
}

export async function dequeueNode(
  sessionId: string,
  nodeId: string,
): Promise<{ ok: boolean; node_id: string; node: NodeDetail }> {
  const res = await fetch(
    `/sessions/${sessionId}/nodes/${encodeURIComponent(nodeId)}/dequeue`,
    { method: "POST" },
  );
  if (!res.ok) {
    throw new ApiError("dequeueNode", res.status, await readErrorDetail(res));
  }
  return res.json();
}

export async function rerunNode(
  sessionId: string,
  nodeId: string,
): Promise<{ ok: boolean; node_id: string; node: NodeDetail }> {
  const res = await fetch(
    `/sessions/${sessionId}/nodes/${encodeURIComponent(nodeId)}/rerun`,
    { method: "POST" },
  );
  if (!res.ok) {
    let detail = `${res.status}`;
    try {
      const body = await res.json();
      if (typeof body?.detail === "string") detail = `${res.status}: ${body.detail}`;
    } catch {
      /* keep status-only detail */
    }
    throw new Error(`rerunNode failed: ${detail}`);
  }
  return res.json();
}

export type UpdateVirtualPayload = {
  expected_planspace_mode?: PlanspaceMode;
  prompt_draft?: string;
  category?: NodeCategory;
  subtype?: ReviewSubtype | null;
  brief?: ReviewBrief | null;
  review_target?: { type: "uncommitted" } | null;
  motivation?: string | null;
  scheduled_deps?: string[];
  pending_extra_principles?: string[];
  pending_extra_skills?: SkillSelection[];
  qa_mode?: boolean;
  diff_review?: boolean;
  artifact_mode?: ArtifactMode;
  artifact_spec?: string;
  agent_op_kind?: string | null;
  model_preset_id?: string;
  obsolete_reason?: string | null;
};

export type CreateVirtualPayload = {
  prompt_draft: string;
  category?: NodeCategory;
  subtype?: ReviewSubtype | null;
  brief?: ReviewBrief | null;
  review_target?: { type: "uncommitted" } | null;
  motivation?: string | null;
  scheduled_deps?: string[];
  pending_extra_principles?: string[];
  pending_extra_skills?: SkillSelection[];
  qa_mode?: boolean;
  diff_review?: boolean;
  artifact_mode?: ArtifactMode;
  artifact_spec?: string;
  agent_op_kind?: string | null;
  model_preset_id?: string;
  planspace_id?: string | null;
  parent_node_id?: string | null;
  resume_from_node_id?: string | null;
};

export async function createVirtual(
  sessionId: string,
  body: CreateVirtualPayload,
): Promise<{ ok: boolean; node_id: string; node: NodeDetail }> {
  const res = await fetch(`/sessions/${sessionId}/virtuals`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!res.ok) {
    let detail = `${res.status}`;
    try {
      const body = await res.json();
      if (typeof body?.detail === "string") detail = `${res.status}: ${body.detail}`;
    } catch {
      /* keep status-only detail */
    }
    throw new Error(`createVirtual failed: ${detail}`);
  }
  return res.json();
}

export class DeleteVirtualConflictError extends Error {
  blockers: string[];

  constructor(blockers: string[]) {
    super(`deleteVirtual blocked by: ${blockers.join(", ")}`);
    this.name = "DeleteVirtualConflictError";
    this.blockers = blockers;
  }
}

export async function deleteVirtual(
  sessionId: string,
  nodeId: string,
): Promise<void> {
  const res = await fetch(
    `/sessions/${sessionId}/virtuals/${encodeURIComponent(nodeId)}`,
    { method: "DELETE" },
  );
  if (res.status === 204) return;
  let detail: unknown = res.status;
  try {
    const body = await res.json();
    detail = body?.detail ?? detail;
    const blockers = (body?.detail as { blockers?: unknown } | undefined)?.blockers;
    if (Array.isArray(blockers)) {
      throw new DeleteVirtualConflictError(
        blockers.filter((value): value is string => typeof value === "string"),
      );
    }
  } catch (err) {
    if (err instanceof DeleteVirtualConflictError) throw err;
  }
  throw new Error(
    `deleteVirtual failed: ${
      typeof detail === "string" ? detail : JSON.stringify(detail)
    }`,
  );
}

export async function updateVirtual(
  sessionId: string,
  nodeId: string,
  body: UpdateVirtualPayload,
): Promise<{ ok: boolean; node_id: string; node: NodeDetail }> {
  const res = await fetch(
    `/sessions/${sessionId}/virtuals/${encodeURIComponent(nodeId)}`,
    {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    },
  );
  if (!res.ok) {
    let detail = `${res.status}`;
    try {
      const body = await res.json();
      if (typeof body?.detail === "string") detail = `${res.status}: ${body.detail}`;
    } catch {
      /* keep status-only detail */
    }
    throw new Error(`updateVirtual failed: ${detail}`);
  }
  return res.json();
}

export async function updatePlanspaceView(
  sessionId: string,
  planspaces: Record<string, { hidden: boolean }>,
): Promise<SessionContextSpaceInfo> {
  const res = await fetch(`/sessions/${sessionId}/planspace-view`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ planspaces }),
  });
  if (!res.ok) throw new Error(`updatePlanspaceView failed: ${res.status}`);
  return res.json();
}

export async function initProjectContext(
  sessionId: string,
): Promise<SessionContextSpaceInfo> {
  const res = await fetch(`/sessions/${sessionId}/context/init`, { method: "POST" });
  if (!res.ok) throw new Error(`initProjectContext failed: ${res.status}`);
  return res.json();
}

export async function refreshProjectContext(
  sessionId: string,
): Promise<SessionContextSpaceInfo> {
  const res = await fetch(`/sessions/${sessionId}/context/refresh`, { method: "POST" });
  if (!res.ok) throw new Error(`refreshProjectContext failed: ${res.status}`);
  return res.json();
}

export async function cancelProjectContext(
  sessionId: string,
): Promise<SessionContextSpaceInfo> {
  const res = await fetch(`/sessions/${sessionId}/context/cancel`, { method: "POST" });
  if (!res.ok) throw new Error(`cancelProjectContext failed: ${res.status}`);
  return res.json();
}

export async function renameSession(id: string, name: string): Promise<SessionInfo> {
  const res = await fetch(`/sessions/${id}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ name }),
  });
  if (!res.ok) throw new ApiError("renameSession", res.status, await readErrorDetail(res));
  return res.json();
}

export type ProjectHostBinding =
  | {
      rootPath: string;
      unverifiedAcknowledged?: boolean;
    }
  | {
      remote: RemoteAccessConfig;
    };

export async function configureRemoteAccess(id: string, access: RemoteAccessConfig): Promise<SessionInfo> {
  const res = await fetch(`/sessions/${id}/remote-access`, {
    method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(access),
  });
  if (!res.ok) {
    const detail = await res.json().catch(() => null) as { detail?: string } | null;
    throw new Error(detail?.detail || `远端配置保存失败：${res.status}`);
  }
  return res.json();
}

export async function bindProjectHere(
  id: string,
  binding: ProjectHostBinding,
): Promise<SessionInfo> {
  const body = "remote" in binding
    ? { remote: binding.remote }
    : {
        root_path: binding.rootPath,
        unverified_acknowledged: binding.unverifiedAcknowledged ?? false,
      };
  const res = await fetch(`/sessions/${id}/hosts`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!res.ok) {
    const detail = await res.json().catch(() => null) as { detail?: string } | null;
    throw new Error(detail?.detail || `bindProjectHere failed: ${res.status}`);
  }
  return res.json();
}

export async function unbindProjectHere(
  id: string,
  machineId: string,
): Promise<SessionInfo> {
  const res = await fetch(
    `/sessions/${id}/hosts/${encodeURIComponent(machineId)}`,
    { method: "DELETE" },
  );
  if (!res.ok) {
    const detail = await res.json().catch(() => null) as { detail?: string } | null;
    throw new Error(detail?.detail || `unbindProjectHere failed: ${res.status}`);
  }
  return res.json();
}

/** Ask the backend to open the project directory in the host file manager.
 * Only the backend can do this — the browser cannot reveal a local path. */
export async function revealProjectRoot(id: string): Promise<{ root_path: string }> {
  const res = await fetch(`/sessions/${id}/reveal`, { method: "POST" });
  if (!res.ok) {
    throw new ApiError("revealProjectRoot", res.status, await readErrorDetail(res));
  }
  return res.json();
}

export async function updateSessionPreferences(
  id: string,
  body: {
    preferred_language?: string | null;
    concurrency?: number;
  },
): Promise<SessionInfo> {
  const res = await fetch(`/sessions/${id}/preferences`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!res.ok) throw new Error(`updateSessionPreferences failed: ${res.status}`);
  return res.json();
}

export async function updateNodeLayout(
  sessionId: string,
  updates: Record<string, NodePosition> = {},
  remove: string[] = [],
): Promise<SessionInfo> {
  const res = await fetch(`/sessions/${sessionId}/node-layout`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ updates, remove }),
    keepalive: true,
  });
  if (!res.ok) throw new Error(`updateNodeLayout failed: ${res.status}`);
  return res.json();
}

export async function updateGitLayout(
  sessionId: string,
  updates: Record<string, NodePosition> = {},
  remove: string[] = [],
): Promise<SessionInfo> {
  const res = await fetch(`/sessions/${sessionId}/git-layout`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ updates, remove }),
    keepalive: true,
  });
  if (!res.ok) throw new Error(`保存 Git 位置失败：${res.status}`);
  return res.json();
}

export async function updateLaneLayout(
  sessionId: string,
  updates: Record<string, NodePosition> = {},
  remove: string[] = [],
): Promise<SessionInfo> {
  const res = await fetch(`/sessions/${sessionId}/lane-layout`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ updates, remove }),
    keepalive: true,
  });
  if (!res.ok) throw new Error(`保存方向位置失败：${res.status}`);
  return res.json();
}

export async function updateContextLayout(
  sessionId: string,
  updates: Record<string, NodePosition> = {},
  remove: string[] = [],
  pin: string[] = [],
  unpin: string[] = [],
): Promise<SessionInfo> {
  const res = await fetch(`/sessions/${sessionId}/context-layout`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ updates, remove, pin, unpin }),
    keepalive: true,
  });
  if (!res.ok) throw new Error(`保存上下文位置失败：${res.status}`);
  return res.json();
}

export async function listNodes(sessionId: string): Promise<NodeInfo[]> {
  const res = await fetch(`/sessions/${sessionId}/nodes`);
  if (!res.ok) throw new Error(`listNodes failed: ${res.status}`);
  const nodes: NodeInfo[] = await res.json();
  return nodes.map(toNodeInfo);
}

export async function getNodeDetail(
  sessionId: string,
  nodeId: string,
): Promise<NodeDetail> {
  const res = await fetch(`/sessions/${sessionId}/nodes/${nodeId}`);
  if (!res.ok) throw new ApiError("读取节点详情", res.status, await readErrorDetail(res));
  return res.json();
}

export async function listNodeEvents(
  sessionId: string,
  nodeId: string,
): Promise<EventRecord[]> {
  const res = await fetch(`/sessions/${sessionId}/nodes/${nodeId}/events`);
  if (!res.ok) throw new Error(`listNodeEvents failed: ${res.status}`);
  return res.json();
}

export async function getNodeDiff(
  sessionId: string,
  nodeId: string,
): Promise<NodeDiff> {
  const res = await fetch(`/sessions/${sessionId}/nodes/${nodeId}/diff`);
  if (!res.ok) throw new Error(`getNodeDiff failed: ${res.status}`);
  return res.json();
}

export async function getReviewedDiff(
  sessionId: string,
  nodeId: string,
): Promise<NodeDiff> {
  const res = await fetch(`/sessions/${sessionId}/nodes/${nodeId}/reviewed-diff`);
  if (!res.ok) throw new Error(`getReviewedDiff failed: ${res.status}`);
  return res.json();
}

export async function getContextBundleSources(
  sessionId: string,
  nodeIds?: string[],
  signal?: AbortSignal,
): Promise<Record<string, ContextBundleSources | null>> {
  const query = new URLSearchParams();
  for (const nodeId of nodeIds ?? []) query.append("node_ids", nodeId);
  const suffix = query.size ? `?${query}` : "";
  const res = await fetch(`/sessions/${sessionId}/context-bundles${suffix}`, { signal });
  if (!res.ok) throw new Error(`读取上下文来源失败：${res.status}`);
  return res.json();
}

export async function getNodeContextBundle(
  sessionId: string,
  nodeId: string,
  signal?: AbortSignal,
): Promise<ContextBundle | null> {
  const res = await fetch(`/sessions/${sessionId}/nodes/${nodeId}/context-bundle`, { signal });
  if (res.status === 404) return null;
  if (!res.ok) throw new Error(`getNodeContextBundle failed: ${res.status}`);
  return res.json();
}

export async function getNodePreview(
  sessionId: string,
  nodeId: string,
): Promise<{ text: string } | null> {
  const res = await fetch(
    `/sessions/${sessionId}/nodes/${encodeURIComponent(nodeId)}/preview`,
  );
  if (res.status === 404) return null;
  if (!res.ok) throw new Error(`getNodePreview failed: ${res.status}`);
  return res.json();
}

export async function searchNodes(
  sessionId: string,
  query: string,
  signal?: AbortSignal,
): Promise<NodeSearchResponse> {
  const params = new URLSearchParams({ q: query });
  const res = await fetch(`/sessions/${sessionId}/search?${params}`, { signal });
  if (!res.ok) throw new ApiError("searchNodes", res.status, await readErrorDetail(res));
  return res.json();
}

export function artifactRawUrl(
  sessionId: string,
  nodeId: string,
  name: string,
): string {
  return `/sessions/${encodeURIComponent(sessionId)}/nodes/${encodeURIComponent(nodeId)}/artifacts/${encodeURIComponent(name)}?raw=1`;
}

/** Durable store paths for this node, for handing to an agent elsewhere. */
export async function getNodePaths(
  sessionId: string,
  nodeId: string,
): Promise<NodePaths> {
  const res = await fetch(
    `/sessions/${encodeURIComponent(sessionId)}/nodes/${encodeURIComponent(nodeId)}/paths`,
  );
  if (!res.ok) {
    throw new ApiError("getNodePaths", res.status, await readErrorDetail(res));
  }
  return res.json();
}

export async function getNodeArtifact(
  sessionId: string,
  nodeId: string,
  name: string,
): Promise<ArtifactFile> {
  const res = await fetch(
    `/sessions/${encodeURIComponent(sessionId)}/nodes/${encodeURIComponent(nodeId)}/artifacts/${encodeURIComponent(name)}`,
  );
  if (!res.ok) {
    throw new ApiError("getNodeArtifact", res.status, await readErrorDetail(res));
  }
  return res.json();
}

export async function getSessionFile(
  sessionId: string,
  role: SessionFileRole,
  planspaceId?: string | null,
): Promise<SessionFile> {
  const params = new URLSearchParams({ role });
  if (planspaceId) params.set("planspace_id", planspaceId);
  const res = await fetch(`/sessions/${sessionId}/files?${params.toString()}`);
  if (!res.ok) throw new Error(`getSessionFile failed: ${res.status}`);
  return res.json();
}

export async function listTemplates(): Promise<TemplateSummary[]> {
  const res = await fetch("/templates");
  if (!res.ok) throw new Error(`listTemplates failed: ${res.status}`);
  return res.json();
}

export async function runTemplate(
  name: string,
  modelPresetId: string,
): Promise<SessionInfo> {
  const res = await fetch(`/templates/${encodeURIComponent(name)}/run`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ model_preset_id: modelPresetId }),
  });
  if (!res.ok) throw new Error(`runTemplate failed: ${res.status}`);
  return res.json();
}

export async function listUserTemplates(): Promise<TemplateSummary[]> {
  const res = await fetch("/user-templates");
  if (!res.ok) throw new Error(`listUserTemplates failed: ${res.status}`);
  return res.json();
}

/** Read one template with full prompt source for each node.
 *
 * The list endpoints carry only `prompt_preview`, a 160-character truncation.
 * The editor must load through here — editing a preview would silently discard
 * the tail of every long prompt on the next save.
 */
export async function getUserTemplate(slug: string): Promise<TemplateDetail> {
  const res = await fetch(`/user-templates/${encodeURIComponent(slug)}`);
  if (!res.ok) {
    throw new ApiError("getUserTemplate", res.status, await readErrorDetail(res));
  }
  return res.json();
}

/** Replace a template from the editor's complete state.
 *
 * The backend writes a candidate directory, loads it back through the same
 * loader path the runtime uses, and only then swaps it in — so a 400 here means
 * the old template is still intact on disk and the editor may keep its state.
 */
export async function rewriteUserTemplate(
  slug: string,
  payload: TemplateRewritePayload,
): Promise<TemplateDetail> {
  const res = await fetch(`/user-templates/${encodeURIComponent(slug)}`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!res.ok) {
    throw new ApiError(
      "rewriteUserTemplate",
      res.status,
      await readErrorDetail(res),
    );
  }
  return res.json();
}

export type SaveUserTemplatePayload = {
  name: string;
  brief: string;
  node_ids: string[];
};

export type SaveUserTemplateResponse = {
  slug: string;
  name: string;
  brief: string;
  node_count: number;
};

export async function saveUserTemplate(
  sessionId: string,
  payload: SaveUserTemplatePayload,
): Promise<SaveUserTemplateResponse> {
  const res = await fetch(
    `/sessions/${encodeURIComponent(sessionId)}/user-templates`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    },
  );
  if (!res.ok) {
    let detail = `${res.status}`;
    try {
      const body = await res.json();
      if (body && typeof body.detail === "string") detail = body.detail;
    } catch {
      /* ignore */
    }
    throw new Error(detail);
  }
  return res.json();
}

export type ApplyUserTemplatePayload = {
  /** The lane to stamp into. Explicit rather than inferred from a backend
   * cursor: the user's drop target or focused lane is the only thing that
   * knows which direction they meant. */
  planspace_id: string;
  anchor_node_id: string | null;
  arguments: Record<string, string>;
  input_bindings: Record<string, string>;
};

export type ApplyUserTemplateResponse = {
  node_ids: string[];
  /** Groups the stamped nodes; the collapse state is keyed by it. */
  instance_id: string;
};

export async function applyUserTemplate(
  sessionId: string,
  slug: string,
  payload: ApplyUserTemplatePayload,
): Promise<ApplyUserTemplateResponse> {
  const res = await fetch(
    `/sessions/${encodeURIComponent(sessionId)}/user-templates/${encodeURIComponent(slug)}/apply`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    },
  );
  if (!res.ok) {
    throw new ApiError("applyUserTemplate", res.status, await readErrorDetail(res));
  }
  return res.json();
}

export async function deleteUserTemplate(slug: string): Promise<void> {
  const res = await fetch(`/user-templates/${encodeURIComponent(slug)}`, {
    method: "DELETE",
  });
  if (!res.ok && res.status !== 204) {
    throw new Error(`deleteUserTemplate failed: ${res.status}`);
  }
}

/** Instance records for one planspace, newest last. Nodes carry only the
 * instance id, so the group header reads its template and arguments here. */
export async function listTemplateInstances(
  sessionId: string,
  planspaceId: string,
): Promise<TemplateInstanceRecord[]> {
  const res = await fetch(
    `/sessions/${encodeURIComponent(sessionId)}/planspaces/${encodeURIComponent(planspaceId)}/template-instances`,
  );
  if (!res.ok) {
    throw new ApiError("listTemplateInstances", res.status, await readErrorDetail(res));
  }
  return res.json();
}

export async function deleteTemplateInstance(
  sessionId: string,
  planspaceId: string,
  instanceId: string,
): Promise<{ ok: boolean; removed_node_ids: string[] }> {
  const res = await fetch(
    `/sessions/${encodeURIComponent(sessionId)}/planspaces/${encodeURIComponent(planspaceId)}/template-instances/${encodeURIComponent(instanceId)}`,
    { method: "DELETE" },
  );
  if (!res.ok) {
    throw new ApiError(
      "deleteTemplateInstance",
      res.status,
      await readErrorDetail(res),
    );
  }
  return res.json();
}

export type PrincipleSummary = {
  id: string;
  kind: "principle";
  slug: string;
  title: string;
  description: string | null;
  injection: string | Record<string, string> | null;
  max_chars: number | Record<string, number> | null;
  path: string;
  exists: boolean;
};

/** A principle plus its CONTEXT.md text. `body` is null when the plug exists
 * but has no CONTEXT.md yet — an authoring state, not a failure. */
export type PrincipleDetail = PrincipleSummary & {
  body: string | null;
  body_path: string;
};

export async function listPrinciples(): Promise<PrincipleSummary[]> {
  const res = await fetch("/principles");
  if (!res.ok) throw new Error(`listPrinciples failed: ${res.status}`);
  return res.json();
}

const principleDetailRequests = new Map<string, Promise<PrincipleDetail>>();

/** Read one principle with its CONTEXT.md body. Concurrent calls for the same
 * slug share a request, so StrictMode's double effect fetches once. */
export function getPrinciple(slug: string): Promise<PrincipleDetail> {
  const pending = principleDetailRequests.get(slug);
  if (pending) return pending;
  const request = (async () => {
    const res = await fetch(`/principles/${encodeURIComponent(slug)}`);
    if (!res.ok) {
      throw new ApiError("getPrinciple", res.status, await readErrorDetail(res));
    }
    return res.json() as Promise<PrincipleDetail>;
  })();
  principleDetailRequests.set(slug, request);
  void request.then(
    () => principleDetailRequests.delete(slug),
    () => principleDetailRequests.delete(slug),
  );
  return request;
}

export async function deletePrinciple(slug: string): Promise<void> {
  const res = await fetch(`/principles/${encodeURIComponent(slug)}`, {
    method: "DELETE",
  });
  if (!res.ok && res.status !== 204) {
    throw new Error(`deletePrinciple failed: ${res.status}`);
  }
}

export type { SkillDetail, SkillSummary } from "./types";

export type SkillPackImport = {
  kind: "skill-pack";
  package_id: string;
  source: string;
  count: number;
  skills: SkillSummary[];
};

export async function listSkills(): Promise<SkillSummary[]> {
  const res = await fetch("/skills");
  if (!res.ok) throw new Error(`listSkills failed: ${res.status}`);
  return res.json();
}

const skillDetailRequests = new Map<string, Promise<SkillDetail>>();

/** Read one skill with its complete SKILL.md body. */
export function getSkill(slug: string): Promise<SkillDetail> {
  const pending = skillDetailRequests.get(slug);
  if (pending) return pending;
  const request = (async () => {
    const res = await fetch(`/skills/${encodeURIComponent(slug)}`);
    if (!res.ok) {
      throw new ApiError("getSkill", res.status, await readErrorDetail(res));
    }
    return res.json() as Promise<SkillDetail>;
  })();
  skillDetailRequests.set(slug, request);
  void request.then(
    () => skillDetailRequests.delete(slug),
    () => skillDetailRequests.delete(slug),
  );
  return request;
}

export async function importSkill(
  source: string,
  slug?: string,
): Promise<SkillSummary | SkillPackImport> {
  const res = await fetch("/skills/import", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ source, slug: slug || null }),
  });
  if (!res.ok) {
    const payload = await res.json().catch(() => null);
    throw new Error(payload?.detail || `importSkill failed: ${res.status}`);
  }
  return res.json();
}

export async function deleteSkill(slug: string): Promise<void> {
  const res = await fetch(`/skills/${encodeURIComponent(slug)}`, {
    method: "DELETE",
  });
  if (!res.ok && res.status !== 204) {
    throw new Error(`deleteSkill failed: ${res.status}`);
  }
}

export async function resolveMarkdownLink(
  sessionId: string,
  href: string,
  base?: MarkdownLinkBase | null,
): Promise<MarkdownLinkVerdict> {
  const res = await fetch(
    `/sessions/${encodeURIComponent(sessionId)}/files/resolve`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ href, base: base ?? null }),
    },
  );
  if (!res.ok) {
    throw new ApiError("resolveMarkdownLink", res.status, await readErrorDetail(res));
  }
  return res.json();
}

export async function readMarkdownFile(
  sessionId: string,
  path: string,
): Promise<MarkdownFile> {
  const params = new URLSearchParams({ path });
  const res = await fetch(
    `/sessions/${encodeURIComponent(sessionId)}/files/read?${params.toString()}`,
  );
  if (!res.ok) {
    throw new ApiError("readMarkdownFile", res.status, await readErrorDetail(res));
  }
  return res.json();
}

/** Ask the host file manager to show `path`. Files are selected, not opened. */
export async function revealPath(
  sessionId: string,
  path: string,
): Promise<{ path: string }> {
  const res = await fetch(
    `/sessions/${encodeURIComponent(sessionId)}/files/reveal`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ path }),
    },
  );
  if (!res.ok) {
    throw new ApiError("revealPath", res.status, await readErrorDetail(res));
  }
  return res.json();
}

/* ── code reading ─────────────────────────────────────────────────────── */

export async function getCodeTree(sessionId: string): Promise<CodeTree> {
  const res = await fetch(`/sessions/${sessionId}/code/tree`);
  if (!res.ok) throw new ApiError("getCodeTree", res.status, await readErrorDetail(res));
  return res.json();
}

export async function getCodeFile(sessionId: string, path: string): Promise<CodeFile> {
  const res = await fetch(`/sessions/${sessionId}/code/file?path=${encodeURIComponent(path)}`);
  if (!res.ok) throw new ApiError("getCodeFile", res.status, await readErrorDetail(res));
  return res.json();
}

export async function getCodeIndex(sessionId: string): Promise<CodeIndexStatus> {
  const res = await fetch(`/sessions/${sessionId}/code/index`);
  if (!res.ok) throw new ApiError("getCodeIndex", res.status, await readErrorDetail(res));
  return res.json();
}

export async function ensureCodeIndex(
  sessionId: string,
  prioritize: string[] = [],
): Promise<CodeIndexStatus> {
  const res = await fetch(`/sessions/${sessionId}/code/index`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ prioritize }),
  });
  if (!res.ok) throw new ApiError("ensureCodeIndex", res.status, await readErrorDetail(res));
  return res.json();
}

/** `pending`: not analysed yet (202). `none`: never will be (404).
 * `etag` names the whole result, so a re-ask can tell "unchanged" cheaply. */
export type CodeAnalysisResult =
  | { kind: "ready"; analysis: CodeAnalysis; etag: string | null }
  | { kind: "pending" }
  | { kind: "none" };

export async function getCodeAnalysis(sessionId: string, path: string): Promise<CodeAnalysisResult> {
  const res = await fetch(`/sessions/${sessionId}/code/analysis?path=${encodeURIComponent(path)}`);
  if (res.status === 202) return { kind: "pending" };
  if (res.status === 404) return { kind: "none" };
  if (!res.ok) throw new ApiError("getCodeAnalysis", res.status, await readErrorDetail(res));
  return { kind: "ready", analysis: await res.json(), etag: res.headers.get("ETag") };
}

/* ── meeting mode ─────────────────────────────────────────────────────── */

export async function createMeetingToken(): Promise<MeetingTokenResponse> {
  const res = await fetch("/meeting/token", { method: "POST" });
  if (!res.ok) {
    throw new ApiError("createMeetingToken", res.status, await readErrorDetail(res));
  }
  return res.json();
}

export async function listMeetingSpeechModels(): Promise<{
  default_stt: string;
  models: MeetingSpeechModel[];
}> {
  const res = await fetch("/meeting/speech-models");
  if (!res.ok) {
    throw new ApiError("listMeetingSpeechModels", res.status, await readErrorDetail(res));
  }
  return res.json();
}

export async function listMeetingModels(): Promise<MeetingModelCatalog> {
  const res = await fetch("/meeting/models");
  if (!res.ok) {
    throw new ApiError("listMeetingModels", res.status, await readErrorDetail(res));
  }
  return res.json();
}

export async function listMeetingGates(
  sessionId: string,
): Promise<MeetingGateInfo[]> {
  const res = await fetch(`/sessions/${encodeURIComponent(sessionId)}/meeting/gates`);
  if (!res.ok) throw new ApiError("listMeetingGates", res.status, await readErrorDetail(res));
  return res.json();
}

export async function listMeetingHistory(): Promise<MeetingHistorySummary[]> {
  const res = await fetch("/meeting/history");
  if (!res.ok) {
    throw new ApiError("listMeetingHistory", res.status, await readErrorDetail(res));
  }
  return parseMeetingHistoryList(await res.json());
}

export async function getMeetingHistory(meetingId: string): Promise<MeetingHistoryDetail> {
  const res = await fetch(`/meeting/history/${encodeURIComponent(meetingId)}`);
  if (!res.ok) {
    throw new ApiError("getMeetingHistory", res.status, await readErrorDetail(res));
  }
  const detail = parseMeetingHistoryDetail(await res.json());
  if (!detail) throw new ApiError("getMeetingHistory", 500, "invalid meeting history");
  return detail;
}

export async function deleteMeetingHistory(meetingId: string): Promise<void> {
  const res = await fetch(`/meeting/history/${encodeURIComponent(meetingId)}`, {
    method: "DELETE",
  });
  if (!res.ok && res.status !== 404) {
    throw new ApiError("deleteMeetingHistory", res.status, await readErrorDetail(res));
  }
}
