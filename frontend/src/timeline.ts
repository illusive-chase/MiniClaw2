/* Multi-project timeline: wire types, API calls, and pure date helpers.
 *
 * Dates are local calendar days ("YYYY-MM-DD") with no time zone, matching
 * the backend's `Plan.date_start` / `date_end`. Every helper here works on
 * those strings or on local `Date`s; nothing converts through UTC, so a day
 * never slides for a viewer east or west of Greenwich.
 */
import { ApiError, readErrorDetail } from "./api";
import type { ProjectIcon } from "./types";

/* ---- wire types ---- */

export type TimelineNodeState =
  | "done" | "running" | "queued" | "waiting" | "awaiting_human_input";

export type TimelineNode = {
  id: string;
  state: TimelineNodeState | string;
  category: string | null;
  kind: string;
  planspace_id: string | null;
  lane_color: string | null;
  day: string;
  /** What the timeline shows: the user's override, or the agent's preview. */
  preview: string;
  default_preview: string;
  user_preview: string;
  motivation: string;
  summary: string;
  next_implications: string;
  /** Visible upstream nodes after hidden nodes are contracted away. */
  deps: string[];
  resumes: string[];
  created_at: number | null;
  started_at: number | null;
  finished_at: number | null;
};

export type LaneInfo = {
  planspace_id: string;
  title: string;
  color: string | null;
};

export type ProjectRow = {
  project_id: string;
  name: string;
  icon: ProjectIcon;
  bound_here: boolean;
  lanes: LaneInfo[];
  hidden_lanes: LaneInfo[];
  nodes: TimelineNode[];
};

export type Plan = {
  id: string;
  /** `null` puts the plan in the virtual row, where it never binds nodes. */
  project_id: string | null;
  title: string;
  body: string;
  date_start: string;
  date_end: string;
  depends_on: string[];
  node_ids: string[];
  created_at: number;
  updated_at: number;
  origin_machine_id: string;
};

export type PlanFields = {
  project_id?: string | null;
  title?: string;
  body?: string;
  date_start?: string;
  date_end?: string;
  depends_on?: string[];
  node_ids?: string[];
};

export type UserPreviewEntry = { text: string; updated_at: number };
export type OrderEntry = { ids: string[]; updated_at: number };

export type TimelineMeta = {
  user_previews: Record<string, UserPreviewEntry>;
  node_order: Record<string, OrderEntry>;
  plan_order: OrderEntry;
};

export type TimelineWatch = {
  version: number;
  revision: string;
  projects: string[];
  auto_ordered: boolean;
  hidden_lanes: string[];
};

export type TimelineSnapshot = {
  watch: TimelineWatch;
  range: { start: string | null; end: string | null };
  today: string;
  rows: ProjectRow[];
  plans: Plan[];
  meta: Record<string, TimelineMeta>;
  generated_at: number;
};

async function json<T>(operation: string, res: Response): Promise<T> {
  if (!res.ok) throw new ApiError(operation, res.status, await readErrorDetail(res));
  return res.json() as Promise<T>;
}

export async function getTimeline(): Promise<TimelineSnapshot> {
  const params = new URLSearchParams({
    tz_offset: String(new Date().getTimezoneOffset()),
  });
  return json("getTimeline", await fetch(`/timeline?${params}`));
}

export async function putTimelineWatch(
  projects: string[],
  autoOrdered: boolean,
  baseRevision: string,
  hiddenLanes: string[] = [],
): Promise<TimelineWatch> {
  return json("putTimelineWatch", await fetch("/timeline/watch", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      projects,
      auto_ordered: autoOrdered,
      base_revision: baseRevision,
      hidden_lanes: hiddenLanes,
    }),
  }));
}

export async function updateTimelineMeta(
  key: string,
  fields: {
    user_previews?: Record<string, string>;
    node_order?: Record<string, string[]>;
    plan_order?: string[];
  },
): Promise<TimelineMeta> {
  return json("updateTimelineMeta", await fetch(`/timeline/meta/${encodeURIComponent(key)}`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(fields),
  }));
}

export async function createPlan(fields: PlanFields & { title: string; date_start: string }): Promise<Plan> {
  return json("createPlan", await fetch("/plans", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(fields),
  }));
}

export async function updatePlan(
  plan: Pick<Plan, "id" | "updated_at">,
  fields: PlanFields,
): Promise<Plan> {
  return json("updatePlan", await fetch(`/plans/${encodeURIComponent(plan.id)}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ ...fields, base_updated_at: plan.updated_at }),
  }));
}

export async function deletePlan(id: string): Promise<void> {
  const res = await fetch(`/plans/${encodeURIComponent(id)}`, { method: "DELETE" });
  if (!res.ok && res.status !== 404) {
    throw new ApiError("deletePlan", res.status, await readErrorDetail(res));
  }
}

export async function bindPlanNodes(
  plan: Pick<Plan, "id" | "updated_at">,
  nodeIds: string[],
): Promise<Plan> {
  return json("bindPlanNodes", await fetch(`/plans/${encodeURIComponent(plan.id)}/nodes`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ node_ids: nodeIds, base_updated_at: plan.updated_at }),
  }));
}

export async function unbindPlanNodes(
  plan: Pick<Plan, "id" | "updated_at">,
  nodeIds: string[],
): Promise<Plan> {
  return json("unbindPlanNodes", await fetch(`/plans/${encodeURIComponent(plan.id)}/nodes`, {
    method: "DELETE",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ node_ids: nodeIds, base_updated_at: plan.updated_at }),
  }));
}

/* ---- dates ---- */

export function toDayKey(date: Date): string {
  const y = date.getFullYear();
  const m = String(date.getMonth() + 1).padStart(2, "0");
  const d = String(date.getDate()).padStart(2, "0");
  return `${y}-${m}-${d}`;
}

export function fromDayKey(key: string): Date {
  const [y, m, d] = key.split("-").map(Number);
  return new Date(y, m - 1, d);
}

export function addDays(key: string, days: number): string {
  const date = fromDayKey(key);
  date.setDate(date.getDate() + days);
  return toDayKey(date);
}

/** Whole days from `a` to `b` (positive when `b` is later). */
export function dayDiff(a: string, b: string): number {
  return Math.round((fromDayKey(b).getTime() - fromDayKey(a).getTime()) / 86_400_000);
}

export function todayKey(): string {
  return toDayKey(new Date());
}

const WEEKDAYS = ["日", "一", "二", "三", "四", "五", "六"];

export function weekdayIndex(key: string): number {
  return fromDayKey(key).getDay();
}

export function weekdayLabel(key: string): string {
  return `周${WEEKDAYS[fromDayKey(key).getDay()]}`;
}

export function formatDay(key: string, withWeekday = false): string {
  const date = fromDayKey(key);
  const base = `${date.getMonth() + 1}月${date.getDate()}日`;
  return withWeekday ? `${base} 周${WEEKDAYS[date.getDay()]}` : base;
}

export function shortDay(key: string): string {
  const date = fromDayKey(key);
  return `${date.getMonth() + 1}/${date.getDate()}`;
}

export function dayInRange(day: string, start: string, end: string): boolean {
  return start <= day && day <= end;
}

/* ---- labels ---- */

export const NODE_STATE_LABEL: Record<string, string> = {
  queued: "排队中",
  running: "运行中",
  waiting: "等你处理",
  awaiting_human_input: "等你处理",
  done: "已完成",
};

export const NODE_KIND_LABEL: Record<string, string> = {
  agent: "执行步骤",
  op: "Git 操作",
  verifier: "校验步骤",
};

export const CATEGORY_LABEL: Record<string, string> = {
  planning: "规划",
  regular: "常规",
  review: "评审",
};

/** Whether a node's state carries a breathing ring (live work). */
export function isLiveState(state: string): boolean {
  return state === "running" || state === "queued" || state === "waiting" || state === "awaiting_human_input";
}

export function isWaitingState(state: string): boolean {
  return state === "waiting" || state === "awaiting_human_input";
}

export function nodeStateLabel(state: string): string {
  return NODE_STATE_LABEL[state] ?? state;
}

/* ---- per-device view state ---- */

export type HomeView = "grid" | "timeline";

/** The named stops of the overview zoom slider. `days` is the whole visible
 * window; the split is always past-heavy (see `windowShape`). */
export type TimelineScale = "week" | "biweek" | "month" | "quarter";

export const SCALE_WINDOW: Record<TimelineScale, number> = {
  week: 9,
  biweek: 21,
  month: 32,
  quarter: 91,
};

export const SCALE_LABEL: Record<TimelineScale, string> = {
  week: "周",
  biweek: "双周",
  month: "月",
  quarter: "季",
};

export const SCALE_ORDER: TimelineScale[] = ["week", "biweek", "month", "quarter"];

export const MIN_WINDOW = 7;
export const MAX_WINDOW = 140;
/** A dragged window this close to a named stop settles onto it. */
export const SNAP_WINDOW = 2;

const VIEW_KEY = "miniclaw2.home-view.v1";
const WINDOW_KEY = "miniclaw2.timeline-window.v1";

/** Visible days split past/future. Two thirds of the window is history: the
 * question the timeline answers is mostly "what happened". */
export function windowShape(days: number): { past: number; future: number } {
  const total = Math.max(MIN_WINDOW, Math.min(MAX_WINDOW, Math.round(days)));
  const past = Math.round(total * 0.65);
  return { past, future: total - past };
}

/** The named stop a free-dragged window has settled on, if any. */
export function scaleOf(days: number): TimelineScale | null {
  for (const scale of SCALE_ORDER) {
    if (Math.abs(SCALE_WINDOW[scale] - days) <= SNAP_WINDOW) return scale;
  }
  return null;
}

/** On release, a free-dragged window settles onto the nearest named stop when
 * it is within `SNAP_WINDOW` days; otherwise it keeps its free value. */
export function snapWindow(days: number): number {
  let best = Math.max(MIN_WINDOW, Math.min(MAX_WINDOW, Math.round(days)));
  let distance = SNAP_WINDOW + 1;
  for (const scale of SCALE_ORDER) {
    const gap = Math.abs(SCALE_WINDOW[scale] - days);
    if (gap <= SNAP_WINDOW && gap < distance) {
      distance = gap;
      best = SCALE_WINDOW[scale];
    }
  }
  return best;
}

function readLocal(key: string): string | null {
  try {
    return window.localStorage.getItem(key);
  } catch {
    return null;
  }
}

function writeLocal(key: string, value: string): void {
  try {
    window.localStorage.setItem(key, value);
  } catch {
    /* private mode or quota: the view simply is not remembered */
  }
}

export function readHomeView(): HomeView {
  return readLocal(VIEW_KEY) === "timeline" ? "timeline" : "grid";
}

export function writeHomeView(view: HomeView): void {
  writeLocal(VIEW_KEY, view);
}

/** The saved window in days, clamped into the slider's range. */
export function readWindow(): number {
  const raw = Number(readLocal(WINDOW_KEY));
  if (!Number.isFinite(raw) || raw <= 0) return SCALE_WINDOW.biweek;
  return Math.max(MIN_WINDOW, Math.min(MAX_WINDOW, Math.round(raw)));
}

export function writeWindow(days: number): void {
  writeLocal(WINDOW_KEY, String(days));
}

/** Follow the panel's detail layers back to the day they came from so a
 * highlight stays put while the user reads a step inside the panel. */
export type PanelSubject =
  | { kind: "project"; projectId: string }
  | { kind: "plan"; planId: string; from?: PanelSubject }
  | { kind: "node"; projectId: string; nodeId: string; from?: PanelSubject }
  | null;

export function nodeFrom(subject: PanelSubject): { projectId: string; nodeId: string } | null {
  let current: PanelSubject = subject;
  while (current) {
    if (current.kind === "node") return current;
    return null;
  }
  return null;
}

/* ---- lane colors ---- */

const LANE_PALETTE = [
  { name: "indigo", accent: "rgb(95 111 149)" },
  { name: "teal", accent: "rgb(67 132 122)" },
  { name: "rose", accent: "rgb(166 92 110)" },
  { name: "olive", accent: "rgb(116 128 76)" },
  { name: "steel", accent: "rgb(82 125 154)" },
  { name: "mauve", accent: "rgb(135 99 143)" },
];

/** Project-level nodes with no lane use a deep charcoal. */
export const DEFAULT_NODE_COLOR = "rgb(60 58 54)";

/** The dot / card bar color for a node: its lane's named color, otherwise a
 * stable palette pick from the lane id; no lane is charcoal. */
export function laneColorValue(
  color: string | null | undefined,
  laneId: string | null | undefined,
): string {
  if (color) {
    const hit = LANE_PALETTE.find((entry) => entry.name === color);
    if (hit) return hit.accent;
  }
  if (!laneId) return DEFAULT_NODE_COLOR;
  let hash = 0;
  for (let index = 0; index < laneId.length; index += 1) {
    hash = (hash * 31 + laneId.charCodeAt(index)) >>> 0;
  }
  return LANE_PALETTE[hash % LANE_PALETTE.length].accent;
}

/** Slider position (0…1) ↔ window days, geometric so each drag step changes
 * the scale by a constant ratio rather than a constant day count. */
export function windowToSlider(days: number): number {
  const clamped = Math.max(MIN_WINDOW, Math.min(MAX_WINDOW, days));
  return Math.log(clamped / MIN_WINDOW) / Math.log(MAX_WINDOW / MIN_WINDOW);
}

export function sliderToWindow(position: number): number {
  const t = Math.max(0, Math.min(1, position));
  return Math.round(MIN_WINDOW * Math.pow(MAX_WINDOW / MIN_WINDOW, t));
}
