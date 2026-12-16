/* Multi-project timeline: wire types, API calls, and pure date helpers.
 *
 * Dates are local calendar days ("YYYY-MM-DD") with no time zone, matching
 * the backend's `ScheduleEntry.date`. Every helper here works on those
 * strings or on local `Date`s; nothing converts through UTC, so a deadline
 * never slides a day for a viewer east or west of Greenwich.
 */
import { ApiError, readErrorDetail } from "./api";
import type { NodeDetail, ProjectIcon } from "./types";

export type EntryType = "note" | "summary" | "todo" | "milestone";
export type TodoState = "open" | "done" | "cancelled";
export type DispatchState =
  | "missing" | "error" | "waiting" | "running" | "queued" | "pending" | "cancelled" | "done";

export type ScheduleEntry = {
  id: string;
  type: EntryType;
  title: string;
  body: string;
  project_id: string | null;
  planspace_id: string | null;
  date: string | null;
  date_end: string | null;
  todo_state: TodoState | null;
  dispatched_node_ids: string[];
  linked_node_ids: string[];
  drafted_by_assistant: boolean;
  created_at: number;
  updated_at: number;
  origin_machine_id: string;
  /** Derived by the server on read; absent on write responses. */
  dispatch_state?: DispatchState | null;
  dispatch_node_states?: Record<string, string>;
};

export type DaySample = {
  node_id: string;
  label: string;
  state: string;
  planspace_id: string | null;
};

export type DayCell = {
  done: number;
  errors: number;
  artifacts: number;
  samples: DaySample[];
  artifact_names: string[];
  error_node_ids: string[];
};

export type WaitingStep = {
  node_id: string;
  label: string;
  planspace_id: string | null;
  state: string;
};

export type RowActivity = {
  days: Record<string, DayCell>;
  waiting: WaitingStep[];
  running: number;
  last_activity_at: number | null;
};

export type LaneRow = RowActivity & { planspace_id: string; title: string };

export type ProjectRow = RowActivity & {
  project_id: string;
  name: string;
  icon: ProjectIcon;
  bound_here: boolean;
  lanes: LaneRow[];
};

export type TimelineWatch = {
  version: number;
  revision: string;
  projects: string[];
  auto_ordered: boolean;
};

export type TimelineSnapshot = {
  watch: TimelineWatch;
  range: { start: string; end: string };
  rows: ProjectRow[];
  entries: ScheduleEntry[];
  generated_at: number;
};

export type EntryFields = {
  type: EntryType;
  title: string;
  body?: string;
  project_id?: string | null;
  planspace_id?: string | null;
  date?: string | null;
  date_end?: string | null;
  todo_state?: TodoState | null;
  linked_node_ids?: string[];
};

async function json<T>(operation: string, res: Response): Promise<T> {
  if (!res.ok) throw new ApiError(operation, res.status, await readErrorDetail(res));
  return res.json() as Promise<T>;
}

export async function getTimeline(start: string, end: string): Promise<TimelineSnapshot> {
  const params = new URLSearchParams({
    start,
    end,
    tz_offset: String(new Date().getTimezoneOffset()),
  });
  return json("getTimeline", await fetch(`/timeline?${params}`));
}

export async function putTimelineWatch(
  projects: string[],
  autoOrdered: boolean,
  baseRevision: string,
): Promise<TimelineWatch> {
  return json("putTimelineWatch", await fetch("/timeline/watch", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ projects, auto_ordered: autoOrdered, base_revision: baseRevision }),
  }));
}

export async function createScheduleEntry(fields: EntryFields): Promise<ScheduleEntry> {
  return json("createScheduleEntry", await fetch("/schedule", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(fields),
  }));
}

export async function updateScheduleEntry(
  entry: Pick<ScheduleEntry, "id" | "updated_at">,
  fields: Partial<EntryFields>,
): Promise<ScheduleEntry> {
  return json("updateScheduleEntry", await fetch(`/schedule/${encodeURIComponent(entry.id)}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ ...fields, base_updated_at: entry.updated_at }),
  }));
}

export async function deleteScheduleEntry(id: string): Promise<void> {
  const res = await fetch(`/schedule/${encodeURIComponent(id)}`, { method: "DELETE" });
  if (!res.ok && res.status !== 404) {
    throw new ApiError("deleteScheduleEntry", res.status, await readErrorDetail(res));
  }
}

export async function dispatchScheduleEntry(
  entry: Pick<ScheduleEntry, "id" | "updated_at">,
  target: { planspace_id: string } | { new_direction_title: string },
): Promise<{ entry: ScheduleEntry; node: NodeDetail }> {
  const body = "planspace_id" in target
    ? { planspace_id: target.planspace_id }
    : { planspace_id: null, new_direction_title: target.new_direction_title };
  return json("dispatchScheduleEntry", await fetch(
    `/schedule/${encodeURIComponent(entry.id)}/dispatch`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ...body, base_updated_at: entry.updated_at }),
    },
  ));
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

export function nextMonday(from: string): string {
  const date = fromDayKey(from);
  const step = ((8 - date.getDay()) % 7) || 7;
  date.setDate(date.getDate() + step);
  return toDayKey(date);
}

const WEEKDAYS = ["日", "一", "二", "三", "四", "五", "六"];

export function formatDay(key: string, withWeekday = false): string {
  const date = fromDayKey(key);
  const base = `${date.getMonth() + 1}月${date.getDate()}日`;
  return withWeekday ? `${base} 周${WEEKDAYS[date.getDay()]}` : base;
}

export function shortDay(key: string): string {
  const date = fromDayKey(key);
  return `${date.getMonth() + 1}/${date.getDate()}`;
}

export function weekdayOf(key: string): number {
  return fromDayKey(key).getDay();
}

/* ---- deadlines ---- */

export type Urgency = "overdue" | "soon" | "normal" | "done";

export const SOON_DAYS = 2;

/** How a todo's deadline reads today. Undated todos are `normal`. */
export function todoUrgency(entry: ScheduleEntry, today: string): Urgency {
  if (entry.type !== "todo") return "normal";
  if (isTodoDone(entry) || entry.todo_state === "cancelled") return "done";
  if (!entry.date) return "normal";
  const left = dayDiff(today, entry.date);
  if (left < 0) return "overdue";
  if (left <= SOON_DAYS) return "soon";
  return "normal";
}

/** Done by hand, or every dispatched step finished. */
export function isTodoDone(entry: ScheduleEntry): boolean {
  return entry.todo_state === "done" || entry.dispatch_state === "done";
}

export const DISPATCH_LABEL: Record<DispatchState, string> = {
  missing: "步骤缺失",
  error: "出错",
  waiting: "等你处理",
  running: "运行中",
  queued: "排队中",
  pending: "待执行",
  cancelled: "已取消",
  done: "已完成",
};

export const ENTRY_LABEL: Record<EntryType, string> = {
  note: "批注",
  summary: "总结",
  todo: "待办",
  milestone: "里程碑",
};

/* ---- per-device view state ---- */

export type HomeView = "grid" | "timeline";
export type TimelineSpan = "2w" | "month" | "quarter";

const VIEW_KEY = "miniclaw2.home-view.v1";
const SPAN_KEY = "miniclaw2.timeline-span.v1";
const EXPANDED_KEY = "miniclaw2.timeline-expanded.v1";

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

export function readSpan(): TimelineSpan {
  const value = readLocal(SPAN_KEY);
  return value === "month" || value === "quarter" ? value : "2w";
}

export function writeSpan(span: TimelineSpan): void {
  writeLocal(SPAN_KEY, span);
}

export function readExpanded(): string[] {
  try {
    const value = JSON.parse(readLocal(EXPANDED_KEY) ?? "[]");
    return Array.isArray(value) ? value.filter((item): item is string => typeof item === "string") : [];
  } catch {
    return [];
  }
}

export function writeExpanded(ids: string[]): void {
  writeLocal(EXPANDED_KEY, JSON.stringify(ids));
}

/** Visible days for a span: past share ≈ 65%, the rest is future. */
export const SPAN_DAYS: Record<TimelineSpan, { past: number; future: number; label: string }> = {
  "2w": { past: 13, future: 7, label: "2 周" },
  month: { past: 20, future: 11, label: "月" },
  quarter: { past: 59, future: 31, label: "季" },
};
