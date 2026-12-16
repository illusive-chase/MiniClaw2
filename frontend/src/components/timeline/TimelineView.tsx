import {
  Fragment,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type KeyboardEvent as ReactKeyboardEvent,
  type PointerEvent as ReactPointerEvent,
} from "react";
import { ChevronDown, ChevronRight, Link2, Plus, Star, X } from "lucide-react";

import { ApiError } from "../../api";
import { hueSwatchClass } from "../../projectIcons";
import {
  ENTRY_LABEL,
  SPAN_DAYS,
  addDays,
  createScheduleEntry,
  dayDiff,
  deleteScheduleEntry,
  dispatchScheduleEntry,
  formatDay,
  getTimeline,
  isTodoDone,
  putTimelineWatch,
  readExpanded,
  readSpan,
  shortDay,
  todayKey,
  todoUrgency,
  updateScheduleEntry,
  weekdayOf,
  writeExpanded,
  writeSpan,
  type DayCell,
  type EntryFields,
  type EntryType,
  type ProjectRow,
  type RowActivity,
  type ScheduleEntry,
  type TimelineSnapshot,
  type TimelineSpan,
} from "../../timeline";
import type { ActiveNodeEntry, SessionInfo } from "../../types";
import { ProjectGlyph } from "../ProjectGlyph";
import { SegmentedControl } from "../SegmentedControl";
import { TimelinePanel, todoStatusLine, type PanelSubject } from "./TimelinePanel";

const HEAD_WIDTH = 216;
const ROW_HEIGHT = 48;
const LANE_HEIGHT = 32;
/** Undated drawer and global strip sit in the same column grid. */
const GLOBAL_HEIGHT = 28;
const REFRESH_MS = 30_000;

type Props = {
  sessions: SessionInfo[];
  /** Live feed; a change here triggers a quiet refetch of derived activity. */
  activeEntries: ActiveNodeEntry[];
  onOpenNode: (projectId: string, nodeId: string) => void;
  onOpenProject: (session: SessionInfo) => void;
  onError: (message: string) => void;
  onToast: (message: string) => void;
};

type Composer = {
  projectId: string | null;
  planspaceId: string | null;
  day: string | null;
  type: EntryType;
};

/* Four-step ramp on the project's own hue: 0 / 1–2 / 3–5 / 6+. */
function intensity(done: number): number {
  if (done <= 0) return 0;
  if (done <= 2) return 1;
  if (done <= 5) return 2;
  return 3;
}
const RAMP_OPACITY = [0, 0.28, 0.55, 0.9];

function errorText(err: unknown): string {
  if (err instanceof ApiError) return err.detail ?? err.message;
  return String(err);
}

export function TimelineView({ sessions, activeEntries, onOpenNode, onOpenProject, onError, onToast }: Props) {
  const [span, setSpan] = useState<TimelineSpan>(() => readSpan());
  /* The visible window is anchored on `focus` (the today line by default). */
  const [focus, setFocus] = useState<string>(() => todayKey());
  const [snapshot, setSnapshot] = useState<TimelineSnapshot | null>(null);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [expanded, setExpanded] = useState<Set<string>>(() => new Set(readExpanded()));
  const [subject, setSubject] = useState<PanelSubject>(null);
  const [composer, setComposer] = useState<Composer | null>(null);
  const [adding, setAdding] = useState(false);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [hover, setHover] = useState<{ x: number; y: number; row: RowActivity; name: string; day: string } | null>(null);
  const [dragOrder, setDragOrder] = useState<string[] | null>(null);
  const [onlyFlagged, setOnlyFlagged] = useState(false);
  const bodyRef = useRef<HTMLDivElement | null>(null);
  const [bodyWidth, setBodyWidth] = useState(960);
  const hoverRef = useRef<{ projectId: string | null; planspaceId: string | null; day: string } | null>(null);
  const requestRef = useRef(0);

  const today = todayKey();
  const shape = SPAN_DAYS[span];
  const start = addDays(focus, -shape.past);
  const end = addDays(focus, shape.future);
  const dayCount = dayDiff(start, end) + 1;
  const days = useMemo(() => Array.from({ length: dayCount }, (_, index) => addDays(start, index)), [start, dayCount]);
  const plotWidth = Math.max(bodyWidth - HEAD_WIDTH, 240);
  const dayWidth = plotWidth / dayCount;
  const xOf = (day: string) => dayDiff(start, day) * dayWidth;

  /* ---- data ---- */

  const load = useCallback(async (quiet = false) => {
    const id = ++requestRef.current;
    if (!quiet) setLoading(true);
    try {
      const next = await getTimeline(start, end);
      if (id === requestRef.current) setSnapshot(next);
    } catch (err) {
      if (id === requestRef.current && !quiet) onError(`时间线加载失败：${errorText(err)}`);
    } finally {
      if (id === requestRef.current) setLoading(false);
    }
  }, [start, end, onError]);

  useEffect(() => {
    void load();
  }, [load]);

  /* Node transitions arrive on the workspace feed; derived activity follows
   * them with a short debounce, plus a slow heartbeat for anything else. */
  const feedKey = useMemo(
    () => activeEntries.map((entry) => `${entry.node_id}:${entry.state}`).sort().join("|"),
    [activeEntries],
  );
  useEffect(() => {
    const timer = window.setTimeout(() => void load(true), 800);
    return () => window.clearTimeout(timer);
  }, [feedKey]); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => {
    const timer = window.setInterval(() => void load(true), REFRESH_MS);
    return () => window.clearInterval(timer);
  }, [load]);

  useEffect(() => {
    const element = bodyRef.current;
    if (!element) return;
    const observer = new ResizeObserver(() => setBodyWidth(element.clientWidth));
    observer.observe(element);
    setBodyWidth(element.clientWidth);
    return () => observer.disconnect();
  }, []);

  useEffect(() => writeSpan(span), [span]);
  useEffect(() => writeExpanded([...expanded]), [expanded]);

  const rows = snapshot?.rows ?? [];
  const entries = snapshot?.entries ?? [];
  const watch = snapshot?.watch ?? null;
  const byProject = useMemo(() => new Map(sessions.map((session) => [session.id, session])), [sessions]);

  const orderedRows = useMemo(() => {
    const order = dragOrder ?? watch?.projects ?? [];
    const index = new Map(order.map((id, position) => [id, position]));
    const list = [...rows].sort((a, b) => (index.get(a.project_id) ?? 0) - (index.get(b.project_id) ?? 0));
    if (watch?.auto_ordered && !dragOrder) {
      /* Default order until the user drags: waiting > deadline soon > recent. */
      const urgentProjects = new Set(
        entries
          .filter((entry) => ["overdue", "soon"].includes(todoUrgency(entry, today)) && entry.project_id)
          .map((entry) => entry.project_id!),
      );
      list.sort((a, b) => {
        const rank = (row: ProjectRow) => (row.waiting.length ? 0 : urgentProjects.has(row.project_id) ? 1 : 2);
        return rank(a) - rank(b) || (b.last_activity_at ?? 0) - (a.last_activity_at ?? 0);
      });
    }
    if (!onlyFlagged) return list;
    return list.filter((row) =>
      row.waiting.length > 0
      || Object.values(row.days).some((cell) => cell.errors > 0)
      || entries.some((entry) => entry.project_id === row.project_id && entry.type === "todo" && todoUrgency(entry, today) !== "done"),
    );
  }, [dragOrder, entries, onlyFlagged, rows, today, watch]);

  /* ---- watch list edits ---- */

  const saveWatch = useCallback(async (projects: string[], autoOrdered: boolean) => {
    if (!watch) return;
    setBusy(true);
    try {
      await putTimelineWatch(projects, autoOrdered, watch.revision);
      await load(true);
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
        await load(true);
        onError("关注列表在别处被修改过，已刷新，请重试。");
      } else {
        onError(`保存关注列表失败：${errorText(err)}`);
      }
    } finally {
      setBusy(false);
    }
  }, [load, onError, watch]);

  const unwatch = (projectId: string) => {
    if (!watch) return;
    void saveWatch(watch.projects.filter((id) => id !== projectId), watch.auto_ordered);
  };
  const addWatch = (projectId: string) => {
    if (!watch || watch.projects.includes(projectId)) return;
    setAdding(false);
    void saveWatch([...orderedRows.map((row) => row.project_id), projectId], watch.auto_ordered);
  };
  const autoPick = () => {
    const recent = sessions
      .filter((session) => !session.archived_at)
      .sort((a, b) => (b.last_activity_at ?? b.created_at) - (a.last_activity_at ?? a.created_at))
      .slice(0, 5)
      .map((session) => session.id);
    void saveWatch(recent, true);
  };

  /* Row reorder: pointer drag on the row head, committed on release. */
  const dragRef = useRef<{ id: string; startY: number; order: string[]; moved: boolean } | null>(null);
  const onHeadPointerDown = (event: ReactPointerEvent<HTMLDivElement>, projectId: string) => {
    if (event.button !== 0 || (event.target as HTMLElement).closest("button")) return;
    const order = orderedRows.map((row) => row.project_id);
    dragRef.current = { id: projectId, startY: event.clientY, order, moved: false };
    const move = (moveEvent: PointerEvent) => {
      const drag = dragRef.current;
      if (!drag) return;
      const delta = moveEvent.clientY - drag.startY;
      if (!drag.moved && Math.abs(delta) < 6) return;
      drag.moved = true;
      const from = drag.order.indexOf(drag.id);
      const to = Math.max(0, Math.min(drag.order.length - 1, from + Math.round(delta / ROW_HEIGHT)));
      const next = [...drag.order];
      next.splice(from, 1);
      next.splice(to, 0, drag.id);
      setDragOrder(next);
    };
    const up = () => {
      window.removeEventListener("pointermove", move);
      window.removeEventListener("pointerup", up);
      const drag = dragRef.current;
      dragRef.current = null;
      setDragOrder((current) => {
        if (drag?.moved && current && watch) {
          const hidden = watch.projects.filter((id) => !current.includes(id));
          void saveWatch([...current, ...hidden], false).then(() => setDragOrder(null));
          return current;
        }
        return null;
      });
    };
    window.addEventListener("pointermove", move);
    window.addEventListener("pointerup", up);
  };

  /* ---- entry edits ---- */

  const mutate = useCallback(async (work: () => Promise<unknown>, failure: string) => {
    setBusy(true);
    try {
      await work();
      await load(true);
      return true;
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
        await load(true);
        onError("这条日程在别处被修改过，已刷新到最新版本。");
      } else {
        onError(`${failure}：${errorText(err)}`);
      }
      return false;
    } finally {
      setBusy(false);
    }
  }, [load, onError]);

  const createEntry = async (fields: EntryFields) => {
    let created: ScheduleEntry | null = null;
    const ok = await mutate(async () => {
      created = await createScheduleEntry(fields);
    }, "保存失败");
    if (ok) setComposer(null);
    return created as ScheduleEntry | null;
  };
  const saveEntry = (entry: ScheduleEntry, fields: Partial<EntryFields>) =>
    mutate(() => updateScheduleEntry(entry, fields), "保存失败").then(() => undefined);
  const removeEntry = (entry: ScheduleEntry) =>
    mutate(() => deleteScheduleEntry(entry.id), "删除失败").then((ok) => {
      if (ok) setSubject(null);
    });
  const dispatchEntry = (
    entry: ScheduleEntry,
    target: { planspace_id: string } | { new_direction_title: string },
  ) =>
    mutate(() => dispatchScheduleEntry(entry, target), "下发失败").then((ok) => {
      if (ok) onToast(`已下发「${entry.title}」为待执行步骤`);
    });

  /* ---- keyboard ---- */

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      const target = event.target as HTMLElement | null;
      if (target && (target.closest("input, textarea, select, [contenteditable='true']"))) return;
      if (event.key === "Escape") {
        if (composer) setComposer(null);
        else if (adding) setAdding(false);
        else setSubject(null);
      } else if ((event.key === "n" || event.key === "N") && !event.metaKey && !event.ctrlKey && hoverRef.current) {
        event.preventDefault();
        const spot = hoverRef.current;
        setComposer({
          projectId: spot.projectId,
          planspaceId: spot.planspaceId,
          day: spot.day,
          type: spot.day < today ? "note" : "todo",
        });
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [adding, composer, today]);

  /* ---- derived per-row entry sets ---- */

  const entriesFor = (projectId: string | null, planspaceId: string | null, lanesShown: boolean) =>
    entries.filter((entry) => {
      if (entry.project_id !== projectId) return false;
      if (planspaceId) return entry.planspace_id === planspaceId;
      /* The project row carries project-wide entries, plus lane entries while
       * the lanes are collapsed (so nothing disappears from view). */
      return !lanesShown || !entry.planspace_id || entry.type === "milestone";
    });

  const undated = entries.filter((entry) => entry.type === "todo" && !entry.date && entry.todo_state === "open");
  const overdue = entries.filter((entry) => todoUrgency(entry, today) === "overdue");
  const globalEntries = entries.filter((entry) => entry.project_id === null);
  const todayX = xOf(today) + dayWidth / 2;
  const todayVisible = today >= start && today <= end;
  const unwatched = sessions.filter(
    (session) => !session.archived_at && !(watch?.projects ?? []).includes(session.id),
  );
  const sidebarOpen = subject !== null;

  /* ---- rendering helpers ---- */

  const cellTitle = (cell: DayCell | undefined) =>
    cell ? `完成 ${cell.done} 步${cell.errors ? ` · ${cell.errors} 个出错` : ""}${cell.artifacts ? ` · ${cell.artifacts} 个产出` : ""}` : "";

  const renderTrack = (
    key: string,
    activity: RowActivity,
    hue: string,
    height: number,
    projectId: string,
    planspaceId: string | null,
    rowEntries: ScheduleEntry[],
    label: string,
  ) => {
    const iconHue = hueSwatchClass(hue);
    return (
      <div
        key={key}
        className="relative"
        style={{ height, width: plotWidth }}
        onPointerLeave={() => {
          setHover(null);
          hoverRef.current = null;
        }}
      >
        {/* activity band */}
        {days.map((day, index) => {
          const cell = activity.days[day];
          const level = intensity(cell?.done ?? 0);
          const past = day <= today;
          return (
            <button
              key={day}
              type="button"
              tabIndex={-1}
              aria-label={`${label} ${formatDay(day)} ${cellTitle(cell)}`}
              className={
                "absolute top-1/2 -translate-y-1/2 rounded-[3px] outline-none transition-[filter] hover:brightness-110 focus-visible:ring-2 focus-visible:ring-brand "
                + (weekdayOf(day) === 0 || weekdayOf(day) === 6 ? "" : "")
              }
              style={{
                left: index * dayWidth + 1,
                width: Math.max(dayWidth - 2, 2),
                height: height - 14,
              }}
              onPointerEnter={(event) => {
                hoverRef.current = { projectId, planspaceId, day };
                if (cell) {
                  const rect = (event.currentTarget as HTMLElement).getBoundingClientRect();
                  setHover({ x: rect.left + rect.width / 2, y: rect.bottom, row: activity, name: label, day });
                } else {
                  setHover(null);
                }
              }}
              onClick={() => {
                if (cell) setSubject({ kind: "day", projectId, planspaceId, day });
              }}
              onDoubleClick={() =>
                setComposer({ projectId, planspaceId, day, type: day < today ? "note" : "todo" })
              }
            >
              <span
                className={"absolute inset-0 rounded-[3px] " + (level ? iconHue : past ? "bg-surface-sunken" : "")}
                style={{ opacity: level ? RAMP_OPACITY[level] : past ? 0.7 : 1 }}
              />
              {cell && cell.errors > 0 && (
                <span
                  className="absolute -top-[5px] left-1/2 -translate-x-1/2 text-[10px] font-bold leading-none text-state-error"
                  aria-hidden="true"
                >
                  ✕{cell.errors > 1 ? <sup className="text-[7px]">{cell.errors}</sup> : null}
                </span>
              )}
              {cell && cell.artifacts > 0 && (
                <span
                  className="absolute -bottom-[6px] left-1/2 -translate-x-1/2 text-[8px] leading-none text-ink-muted"
                  aria-hidden="true"
                >
                  ◆
                </span>
              )}
            </button>
          );
        })}

        {/* summaries: a translucent band across their range */}
        {rowEntries.filter((entry) => entry.type === "summary" && entry.date && entry.date_end).map((entry) => {
          const from = entry.date! < start ? start : entry.date!;
          const to = entry.date_end! > end ? end : entry.date_end!;
          if (to < start || from > end) return null;
          return (
            <button
              key={entry.id}
              type="button"
              title={`总结 · ${entry.title}`}
              onClick={() => setSubject({ kind: "entry", entryId: entry.id })}
              className="absolute bottom-0.5 h-[5px] rounded-full bg-ink/25 transition hover:bg-ink/45"
              style={{ left: xOf(from) + 2, width: Math.max(xOf(to) - xOf(from) + dayWidth - 4, 6) }}
            />
          );
        })}

        {/* notes (flags) */}
        {rowEntries.filter((entry) => (entry.type === "note" || entry.type === "summary") && entry.date).map((entry) => {
          const day = entry.type === "summary" ? entry.date_end! : entry.date!;
          if (day < start || day > end) return null;
          return (
            <button
              key={`flag-${entry.id}`}
              type="button"
              title={`${ENTRY_LABEL[entry.type]} · ${entry.title}`}
              onClick={() => setSubject({ kind: "entry", entryId: entry.id })}
              className={
                "absolute top-0.5 h-[calc(100%-4px)] w-[3px] rounded-full bg-ink-strong/70 transition hover:bg-ink-strong "
                + (subject?.kind === "entry" && subject.entryId === entry.id ? "ring-2 ring-brand" : "")
              }
              style={{ left: xOf(day) + dayWidth - 4 }}
            />
          );
        })}

        {/* todos */}
        {rowEntries.filter((entry) => entry.type === "todo" && entry.date).map((entry) => {
          const urgency = todoUrgency(entry, today);
          /* Overdue open todos pin to the today line rather than scrolling away. */
          const pinned = urgency === "overdue" && todayVisible;
          const day = pinned ? today : entry.date!;
          if (!pinned && (day < start || day > end)) return null;
          return (
            <TodoPill
              key={entry.id}
              entry={entry}
              today={today}
              left={pinned ? todayX + 4 : xOf(day) + 1}
              maxWidth={Math.max(dayWidth * 4, 96)}
              height={Math.min(height - 12, 22)}
              selected={subject?.kind === "entry" && subject.entryId === entry.id}
              onSelect={() => setSubject({ kind: "entry", entryId: entry.id })}
              onToggleDone={() => void saveEntry(entry, { todo_state: entry.todo_state === "done" ? "open" : "done" })}
              dayWidth={dayWidth}
              onMoveDays={(delta) => {
                if (!delta || !entry.date) return;
                void saveEntry(entry, { date: addDays(entry.date, delta) });
              }}
            />
          );
        })}

        {/* waiting marker, only on the today line */}
        {todayVisible && activity.waiting.length > 0 && (
          <button
            type="button"
            title={`${activity.waiting.length} 个步骤等你处理`}
            onClick={() => setSubject({ kind: "waiting", projectId })}
            className="absolute top-1/2 z-[2] grid h-[18px] min-w-[18px] -translate-x-1/2 -translate-y-1/2 place-items-center rounded-full bg-state-waiting px-1 text-[10px] font-bold text-white shadow-card"
            style={{ left: todayX }}
          >
            {activity.waiting.length}
          </button>
        )}
        {todayVisible && activity.running > 0 && activity.waiting.length === 0 && (
          <span
            className="animate-pulse absolute top-1/2 z-[1] h-2 w-2 -translate-x-1/2 -translate-y-1/2 rounded-full bg-state-running"
            style={{ left: todayX }}
            title={`${activity.running} 个步骤在跑`}
          />
        )}

        {/* inline composer */}
        {composer
          && composer.projectId === projectId
          && composer.planspaceId === planspaceId
          && composer.day
          && composer.day >= start
          && composer.day <= end && (
            <InlineComposer
              composer={composer}
              left={Math.min(xOf(composer.day), plotWidth - 280)}
              busy={busy}
              onType={(type) => setComposer({ ...composer, type })}
              onCancel={() => setComposer(null)}
              onSubmit={(title) => void createEntry(fieldsFor(composer, title))}
            />
          )}
      </div>
    );
  };

  /* ---- layout ---- */

  return (
    <div className="relative flex min-h-0 flex-1 flex-col overflow-hidden">
      {/* toolbar */}
      <div className="flex flex-none flex-wrap items-center gap-2 border-b border-line px-4 py-2.5 sm:px-6" style={{ paddingRight: sidebarOpen ? 380 : undefined }}>
        <SegmentedControl<TimelineSpan>
          value={span}
          onChange={setSpan}
          options={(["2w", "month", "quarter"] as TimelineSpan[]).map((value) => ({ value, label: SPAN_DAYS[value].label }))}
          className="relative inline-flex rounded-[9px] border border-line bg-surface-sunken p-0.5"
          optionClassName="relative z-[1] h-7 px-3 text-[12px] font-medium transition-colors"
          activeClassName="text-ink-strong"
          inactiveClassName="text-ink-muted hover:text-ink"
          thumbClassName="absolute inset-y-0.5 rounded-[7px] bg-surface-raised shadow-card"
        />
        <div className="flex items-center">
          <button type="button" className={TOOL} onClick={() => setFocus(addDays(focus, -Math.ceil(dayCount / 2)))} aria-label="向前">‹</button>
          <button type="button" className={TOOL + " px-2.5"} onClick={() => setFocus(today)} disabled={focus === today}>今天</button>
          <button type="button" className={TOOL} onClick={() => setFocus(addDays(focus, Math.ceil(dayCount / 2)))} aria-label="向后">›</button>
        </div>
        <span className="text-[12px] text-ink-muted">{formatDay(start)} – {formatDay(end)}</span>
        <div className="flex-1" />
        <label className="inline-flex cursor-pointer items-center gap-1.5 text-[12px] text-ink-muted">
          <input type="checkbox" checked={onlyFlagged} onChange={(event) => setOnlyFlagged(event.target.checked)} className="accent-[rgb(var(--brand))]" />
          只看有事项的项目
        </label>
        <div className="relative">
          <button type="button" className={TOOL + " gap-1 px-2.5"} onClick={() => setAdding((value) => !value)} disabled={!watch}>
            <Plus size={14} /> 添加项目
          </button>
          {adding && (
            <div className="absolute right-0 top-9 z-50 max-h-[320px] w-[260px] overflow-y-auto rounded-[12px] border border-line bg-surface-raised p-1.5 shadow-[0_12px_32px_rgb(var(--shadow)/0.18)]">
              {unwatched.length === 0 && <div className="px-2 py-3 text-[12px] text-ink-muted">所有项目都已在时间线上。</div>}
              {unwatched.map((session) => (
                <button
                  key={session.id}
                  type="button"
                  onClick={() => addWatch(session.id)}
                  className="flex w-full items-center gap-2 rounded-md px-2 py-1.5 text-left text-[12.5px] text-ink hover:bg-surface-sunken"
                >
                  <ProjectGlyph icon={session.icon} size={20} />
                  <span className="truncate">{session.name?.trim() || "未命名"}</span>
                </button>
              ))}
            </div>
          )}
        </div>
        <button
          type="button"
          className={TOOL + " gap-1 px-2.5"}
          onClick={() => setComposer({ projectId: null, planspaceId: null, day: null, type: "todo" })}
        >
          <Plus size={14} /> 新建日程
        </button>
      </div>

      {overdue.length > 0 && (
        <div className="flex flex-none items-center gap-2 border-b border-state-error/25 bg-state-error-soft px-6 py-1.5 text-[12px] text-state-error" style={{ paddingRight: sidebarOpen ? 380 : undefined }}>
          <span className="font-medium">{overdue.length} 个待办已逾期</span>
          {overdue.slice(0, 3).map((entry) => (
            <button key={entry.id} type="button" className="truncate underline-offset-2 hover:underline" onClick={() => setSubject({ kind: "entry", entryId: entry.id })}>
              {entry.title}
            </button>
          ))}
        </div>
      )}

      <div className="relative min-h-0 flex-1 overflow-y-auto overflow-x-hidden" style={{ paddingRight: sidebarOpen ? 360 : 0 }}>
        <div ref={bodyRef} className="relative min-w-0 pb-24">
          {/* axis */}
          <div className="sticky top-0 z-20 flex border-b border-line bg-surface/95 backdrop-blur" style={{ height: 30 }}>
            <div className="flex-none border-r border-line" style={{ width: HEAD_WIDTH }} />
            <div className="relative" style={{ width: plotWidth }}>
              {days.map((day, index) => {
                const step = dayWidth < 14 ? 7 : dayWidth < 28 ? 2 : 1;
                const first = day.endsWith("-01");
                if (index % step !== 0 && !first) return null;
                return (
                  <span
                    key={day}
                    className={
                      "absolute top-1/2 -translate-y-1/2 whitespace-nowrap text-[10.5px] "
                      + (day === today ? "font-semibold text-brand" : first ? "font-medium text-ink" : "text-ink-subtle")
                    }
                    style={{ left: index * dayWidth + 2 }}
                  >
                    {first || index === 0 ? shortDay(day) : day.slice(8).replace(/^0/, "")}
                  </span>
                );
              })}
            </div>
          </div>

          {/* global strip */}
          {globalEntries.length > 0 && (
            <div className="flex border-b border-line/60" style={{ height: GLOBAL_HEIGHT }}>
              <div className="flex flex-none items-center border-r border-line px-4 text-[11.5px] text-ink-muted" style={{ width: HEAD_WIDTH }}>全局</div>
              <div className="relative" style={{ width: plotWidth }}>
                {globalEntries.filter((entry) => entry.date && entry.date >= start && entry.date <= end).map((entry) => (
                  <button
                    key={entry.id}
                    type="button"
                    onClick={() => setSubject({ kind: "entry", entryId: entry.id })}
                    className="absolute top-1/2 max-w-[160px] -translate-y-1/2 truncate rounded-full border border-line bg-surface-raised px-2 py-0.5 text-[11px] text-ink hover:border-line-strong"
                    style={{ left: xOf(entry.date!) }}
                    title={`${ENTRY_LABEL[entry.type]} · ${entry.title}`}
                  >
                    {entry.type === "milestone" ? "⚑ " : ""}{entry.title}
                  </button>
                ))}
              </div>
            </div>
          )}

          {/* rows */}
          {orderedRows.map((row) => {
            const open = expanded.has(row.project_id);
            const session = byProject.get(row.project_id);
            const errorDays = Object.values(row.days).filter((cell) => cell.errors > 0).length;
            const rowEntries = entriesFor(row.project_id, null, open && row.lanes.length > 0);
            const milestones = entries.filter(
              (entry) => entry.project_id === row.project_id && entry.type === "milestone" && entry.date && entry.date >= start && entry.date <= end,
            );
            const lanesShown = open ? row.lanes : [];
            const blockHeight = ROW_HEIGHT + lanesShown.length * LANE_HEIGHT;
            const status = [
              row.waiting.length ? `⏳ ${row.waiting.length} 待处理` : "",
              errorDays ? `⚠ ${errorDays} 天出错` : "",
              `${row.lanes.length} 个方向`,
            ].filter(Boolean).join(" · ");
            return (
              <div
                key={row.project_id}
                className={"group/row relative border-b border-line/60 " + (dragOrder && dragRef.current?.id === row.project_id ? "bg-surface-sunken" : "")}
              >
                <div className="flex" style={{ height: ROW_HEIGHT }}>
                  <div
                    className="flex flex-none cursor-grab items-center gap-2 border-r border-line pl-2 pr-2 active:cursor-grabbing"
                    style={{ width: HEAD_WIDTH }}
                    onPointerDown={(event) => onHeadPointerDown(event, row.project_id)}
                  >
                    <button
                      type="button"
                      aria-label={open ? "收起方向" : "展开方向"}
                      disabled={row.lanes.length === 0}
                      onClick={() =>
                        setExpanded((current) => {
                          const next = new Set(current);
                          if (next.has(row.project_id)) next.delete(row.project_id);
                          else next.add(row.project_id);
                          return next;
                        })
                      }
                      className="grid h-6 w-5 flex-none place-items-center rounded text-ink-subtle hover:text-ink disabled:opacity-30"
                    >
                      {open ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
                    </button>
                    <button
                      type="button"
                      className="flex min-w-0 flex-1 items-center gap-2 text-left"
                      onClick={() => session && onOpenProject(session)}
                      title="打开项目画布"
                    >
                      <ProjectGlyph icon={row.icon} size={28} className={row.bound_here ? "" : "opacity-60"} />
                      <span className="min-w-0">
                        <span className="block truncate text-[13px] font-medium text-ink-strong">{row.name || "未命名"}</span>
                        <span className="block truncate text-[10.5px] text-ink-muted">{status}</span>
                      </span>
                    </button>
                    <button
                      type="button"
                      onClick={() => unwatch(row.project_id)}
                      title="取消关注"
                      aria-label="取消关注"
                      className="hidden h-6 w-6 flex-none place-items-center rounded text-ink-subtle hover:text-state-waiting group-hover/row:grid"
                    >
                      <Star size={13} fill="currentColor" />
                    </button>
                  </div>
                  {renderTrack(row.project_id, row, row.icon.hue, ROW_HEIGHT, row.project_id, null, rowEntries, row.name)}
                </div>
                {lanesShown.map((lane) => (
                  <div key={lane.planspace_id} className="flex border-t border-dashed border-line/50" style={{ height: LANE_HEIGHT }}>
                    <div className="flex flex-none items-center gap-1.5 border-r border-line pl-9 pr-2" style={{ width: HEAD_WIDTH }}>
                      <span className="truncate text-[11.5px] text-ink-muted" title={lane.title}>{lane.title}</span>
                      {lane.waiting.length > 0 && <span className="text-[10px] text-state-waiting">⏳{lane.waiting.length}</span>}
                    </div>
                    {renderTrack(lane.planspace_id, lane, row.icon.hue, LANE_HEIGHT, row.project_id, lane.planspace_id, entriesFor(row.project_id, lane.planspace_id, true), `${row.name} / ${lane.title}`)}
                  </div>
                ))}
                {/* milestones span the whole project block */}
                {milestones.map((entry) => {
                  const left = HEAD_WIDTH + xOf(entry.date!) + dayWidth / 2;
                  const countdown = dayDiff(today, entry.date!);
                  return (
                    <Fragment key={entry.id}>
                      <span
                        className="pointer-events-none absolute top-0 z-[1] border-l-[1.5px] border-dashed border-ink/50"
                        style={{ left, height: blockHeight }}
                      />
                      <button
                        type="button"
                        onClick={() => setSubject({ kind: "entry", entryId: entry.id })}
                        className="absolute top-0 z-[3] max-w-[140px] truncate rounded-r-md bg-ink-strong px-1.5 py-[1px] text-[10px] font-medium text-surface"
                        style={{ left }}
                        title={`里程碑 · ${entry.title}`}
                      >
                        ⚑ {entry.title}{countdown >= 0 && countdown <= 7 ? ` · D-${countdown}` : ""}
                      </button>
                    </Fragment>
                  );
                })}
              </div>
            );
          })}

          {/* today line */}
          {todayVisible && (
            <span
              className="pointer-events-none absolute bottom-0 top-[30px] z-[1] w-px bg-brand/70"
              style={{ left: HEAD_WIDTH + todayX }}
            />
          )}

          {/* empty / loading */}
          {!loading && snapshot && orderedRows.length === 0 && (
            <div className="px-8 py-16 text-center text-[13px] text-ink-muted">
              {onlyFlagged ? (
                "关注的项目里目前没有需要处理的事项。"
              ) : (
                <>
                  <div className="mb-3">时间线上还没有项目。用右上角「添加项目」把项目加进来。</div>
                  <button type="button" className={TOOL + " px-3"} onClick={autoPick} disabled={busy}>
                    自动选择最近活跃的 5 个
                  </button>
                </>
              )}
            </div>
          )}
          {loading && !snapshot && <div className="py-16 text-center text-[12px] text-ink-muted">Loading…</div>}

          {/* free-standing composer (toolbar "新建日程") */}
          {composer && composer.day === null && (
            <div className="mx-6 mt-4 max-w-[560px]">
              <FreeComposer
                rows={rows}
                busy={busy}
                today={today}
                onCancel={() => setComposer(null)}
                onSubmit={(fields) => void createEntry(fields)}
              />
            </div>
          )}

          {watch && orderedRows.length > 0 && (
            <div className="px-6 pt-3 text-[11px] text-ink-subtle">
              {watch.auto_ordered ? "按「等我处理 › 临近截止 › 最近活动」排序；拖动行头可手动排序 · " : "拖动行头调整顺序 · "}
              双击某一天新建（过去侧为批注，未来侧为待办）· 悬停时按 N 新建 · 拖动待办可改截止日
            </div>
          )}
        </div>
      </div>

      {/* undated drawer */}
      <div
        className="absolute bottom-0 left-0 z-30 border-t border-line bg-surface-raised/95 backdrop-blur"
        style={{ right: sidebarOpen ? 360 : 0 }}
      >
        <button
          type="button"
          onClick={() => setDrawerOpen((value) => !value)}
          className="flex w-full items-center gap-2 px-6 py-2 text-left text-[12px] text-ink-muted hover:text-ink"
        >
          {drawerOpen ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
          未排期 · {undated.length}
        </button>
        {drawerOpen && (
          <div className="flex max-h-[160px] flex-wrap gap-1.5 overflow-y-auto px-6 pb-3">
            {undated.length === 0 && <span className="text-[12px] text-ink-subtle">没有未排期的待办。</span>}
            {undated.map((entry) => {
              const owner = rows.find((row) => row.project_id === entry.project_id);
              return (
                <button
                  key={entry.id}
                  type="button"
                  onClick={() => setSubject({ kind: "entry", entryId: entry.id })}
                  className="inline-flex max-w-[260px] items-center gap-1.5 truncate rounded-full border border-line bg-surface px-2.5 py-1 text-[12px] text-ink hover:border-line-strong"
                >
                  {owner && <ProjectGlyph icon={owner.icon} size={20} />}
                  <span className="truncate">{entry.title}</span>
                </button>
              );
            })}
          </div>
        )}
      </div>

      {hover && (
        <HoverCard hover={hover} />
      )}

      <TimelinePanel
        subject={subject}
        rows={rows}
        entries={entries}
        busy={busy}
        onClose={() => setSubject(null)}
        onSave={saveEntry}
        onDelete={removeEntry}
        onDispatch={dispatchEntry}
        onOpenNode={onOpenNode}
        onSelectEntry={(entryId) => setSubject({ kind: "entry", entryId })}
      />
    </div>
  );
}

const TOOL =
  "inline-flex h-8 min-w-8 items-center justify-center rounded-[9px] border border-line bg-surface-raised px-2 text-[12.5px] font-medium text-ink-muted transition hover:border-line-strong hover:text-ink disabled:opacity-45";

function fieldsFor(composer: Composer, title: string): EntryFields {
  const base: EntryFields = {
    type: composer.type,
    title,
    project_id: composer.projectId,
    planspace_id: composer.planspaceId,
    date: composer.day,
  };
  if (composer.type === "summary") return { ...base, date_end: composer.day };
  if (composer.type === "todo") return { ...base, todo_state: "open" };
  return base;
}

/* ---- pieces ---- */

function TodoPill({
  entry,
  today,
  left,
  maxWidth,
  height,
  selected,
  dayWidth,
  onSelect,
  onToggleDone,
  onMoveDays,
}: {
  entry: ScheduleEntry;
  today: string;
  left: number;
  maxWidth: number;
  height: number;
  selected: boolean;
  dayWidth: number;
  onSelect: () => void;
  onToggleDone: () => void;
  onMoveDays: (delta: number) => void;
}) {
  const urgency = todoUrgency(entry, today);
  const done = isTodoDone(entry);
  const cancelled = entry.todo_state === "cancelled";
  const [offset, setOffset] = useState(0);
  const dragRef = useRef<{ x: number; moved: boolean } | null>(null);
  const tone = cancelled
    ? "border-line text-ink-subtle line-through opacity-60"
    : done
      ? "border-state-done/40 bg-state-done-soft text-ink-muted"
      : entry.dispatch_state === "error"
        ? "border-state-error bg-state-error-soft text-state-error"
        : urgency === "overdue"
          ? "border-state-error bg-surface-raised text-state-error"
          : urgency === "soon"
            ? "border-state-waiting bg-surface-raised text-ink-strong"
            : "border-line-strong bg-surface-raised text-ink-strong";
  const overdueDays = urgency === "overdue" && entry.date ? -dayDiff(today, entry.date) : 0;
  return (
    <div
      role="button"
      tabIndex={0}
      title={`${entry.title}\n${todoStatusLine(entry, today)}`}
      className={
        "absolute top-1/2 z-[2] flex -translate-y-1/2 cursor-pointer select-none items-center gap-1 overflow-hidden rounded-full border pl-1 pr-2 text-[11px] shadow-[0_1px_2px_rgb(var(--shadow)/0.08)] transition-shadow "
        + tone + (selected ? " ring-2 ring-brand" : "")
      }
      style={{ left: left + offset, maxWidth, height, touchAction: "none" }}
      onPointerDown={(event) => {
        if (event.button !== 0 || (event.target as HTMLElement).closest("[data-check]") || !entry.date) return;
        event.stopPropagation();
        dragRef.current = { x: event.clientX, moved: false };
        (event.currentTarget as HTMLElement).setPointerCapture(event.pointerId);
      }}
      onPointerMove={(event) => {
        const drag = dragRef.current;
        if (!drag) return;
        const delta = event.clientX - drag.x;
        if (!drag.moved && Math.abs(delta) < 5) return;
        drag.moved = true;
        setOffset(Math.round(delta / dayWidth) * dayWidth);
      }}
      onPointerUp={(event) => {
        const drag = dragRef.current;
        dragRef.current = null;
        if (!drag) return;
        if (drag.moved) {
          const delta = Math.round((event.clientX - drag.x) / dayWidth);
          setOffset(0);
          onMoveDays(delta);
        } else {
          onSelect();
        }
      }}
      onClick={(event) => {
        if (!entry.date) {
          event.stopPropagation();
          onSelect();
        }
      }}
      onKeyDown={(event: ReactKeyboardEvent) => {
        if (event.key === "Enter") onSelect();
      }}
    >
      <button
        type="button"
        data-check
        aria-label={done ? "标为未完成" : "标为完成"}
        onClick={(event) => {
          event.stopPropagation();
          onToggleDone();
        }}
        className={
          "grid h-[14px] w-[14px] flex-none place-items-center rounded-full border "
          + (done ? "border-state-done bg-state-done text-white" : "border-current")
        }
      >
        {done && <span className="text-[8px] leading-none">✓</span>}
      </button>
      {entry.dispatched_node_ids.length > 0 && <Link2 size={10} className="flex-none opacity-70" />}
      <span className="truncate">{entry.title}</span>
      {overdueDays > 0 && <span className="flex-none text-[10px] font-medium">逾期{overdueDays}天</span>}
    </div>
  );
}

function InlineComposer({
  composer,
  left,
  busy,
  onType,
  onCancel,
  onSubmit,
}: {
  composer: Composer;
  left: number;
  busy: boolean;
  onType: (type: EntryType) => void;
  onCancel: () => void;
  onSubmit: (title: string) => void;
}) {
  const [title, setTitle] = useState("");
  return (
    <div
      className="absolute top-1/2 z-[5] flex w-[280px] -translate-y-1/2 items-center gap-1 rounded-[10px] border border-brand bg-surface-raised p-1 shadow-[0_8px_24px_rgb(var(--shadow)/0.18)]"
      style={{ left: Math.max(left, 0) }}
      onPointerDown={(event) => event.stopPropagation()}
    >
      <select
        value={composer.type}
        onChange={(event) => onType(event.target.value as EntryType)}
        className="h-7 flex-none rounded-md border-0 bg-surface-sunken px-1 text-[11.5px] text-ink outline-none"
        aria-label="类型"
      >
        {(["note", "todo", "milestone", "summary"] as EntryType[]).map((type) => (
          <option key={type} value={type}>{ENTRY_LABEL[type]}</option>
        ))}
      </select>
      <input
        autoFocus
        value={title}
        maxLength={200}
        placeholder={`${formatDay(composer.day!)} · 回车保存`}
        onChange={(event) => setTitle(event.target.value)}
        onKeyDown={(event) => {
          if (event.key === "Enter" && title.trim() && !busy) onSubmit(title.trim());
          if (event.key === "Escape") onCancel();
        }}
        className="h-7 min-w-0 flex-1 bg-transparent px-1 text-[12.5px] text-ink-strong outline-none placeholder:text-ink-subtle"
      />
      <button type="button" onClick={onCancel} aria-label="取消" className="grid h-6 w-6 flex-none place-items-center rounded text-ink-subtle hover:text-ink">
        <X size={13} />
      </button>
    </div>
  );
}

function FreeComposer({
  rows,
  busy,
  today,
  onCancel,
  onSubmit,
}: {
  rows: ProjectRow[];
  busy: boolean;
  today: string;
  onCancel: () => void;
  onSubmit: (fields: EntryFields) => void;
}) {
  const [type, setType] = useState<EntryType>("todo");
  const [title, setTitle] = useState("");
  const [projectId, setProjectId] = useState<string>(rows[0]?.project_id ?? "");
  const [date, setDate] = useState<string>("");
  const needsDate = type !== "todo";
  const submit = () => {
    const day = date || (needsDate ? today : null);
    const fields: EntryFields = {
      type,
      title: title.trim(),
      project_id: projectId || null,
      date: day,
    };
    if (type === "summary") fields.date_end = day;
    if (type === "todo") fields.todo_state = "open";
    onSubmit(fields);
  };
  const input = "h-8 rounded-[8px] border border-line bg-surface-sunken px-2 text-[12.5px] text-ink-strong outline-none focus:border-brand";
  return (
    <div className="rounded-[12px] border border-line bg-surface-raised p-3 shadow-card">
      <div className="mb-2 flex flex-wrap gap-2">
        <select value={type} onChange={(event) => setType(event.target.value as EntryType)} className={input}>
          {(["todo", "note", "milestone", "summary"] as EntryType[]).map((value) => (
            <option key={value} value={value}>{ENTRY_LABEL[value]}</option>
          ))}
        </select>
        <select value={projectId} onChange={(event) => setProjectId(event.target.value)} className={input + " min-w-0 flex-1"}>
          {rows.map((row) => (
            <option key={row.project_id} value={row.project_id}>{row.name || "未命名"}</option>
          ))}
          <option value="">全局（不属于任何项目）</option>
        </select>
        <input type="date" value={date} onChange={(event) => setDate(event.target.value)} className={input} aria-label="日期" />
      </div>
      <input
        autoFocus
        value={title}
        maxLength={200}
        placeholder={type === "todo" && !date ? "标题（不填日期则进入「未排期」）" : "标题"}
        onChange={(event) => setTitle(event.target.value)}
        onKeyDown={(event) => {
          if (event.key === "Enter" && title.trim() && !busy) submit();
          if (event.key === "Escape") onCancel();
        }}
        className={input + " w-full"}
      />
      <div className="mt-2 flex gap-2">
        <button
          type="button"
          disabled={busy || !title.trim()}
          onClick={submit}
          className="inline-flex h-8 items-center rounded-[8px] bg-brand px-3 text-[12.5px] font-medium text-white disabled:opacity-50"
        >
          保存
        </button>
        <button type="button" onClick={onCancel} className="inline-flex h-8 items-center rounded-[8px] border border-line px-3 text-[12.5px] text-ink-muted">
          取消
        </button>
      </div>
    </div>
  );
}

function HoverCard({ hover }: { hover: { x: number; y: number; row: RowActivity; name: string; day: string } }) {
  const cell = hover.row.days[hover.day];
  if (!cell) return null;
  const left = Math.min(Math.max(hover.x - 140, 8), window.innerWidth - 288);
  return (
    <div
      className="pointer-events-none fixed z-[70] w-[280px] rounded-[10px] border border-line bg-surface-raised p-2.5 text-[12px] shadow-[0_10px_30px_rgb(var(--shadow)/0.18)]"
      style={{ left, top: hover.y + 6 }}
    >
      <div className="mb-1 font-medium text-ink-strong">
        {formatDay(hover.day, true)} · {hover.name}
      </div>
      <div className="mb-1.5 text-ink-muted">
        完成 {cell.done} 步{cell.errors ? ` · ${cell.errors} 个出错` : ""}
        {cell.artifacts ? ` · ${cell.artifacts} 个产出${cell.artifact_names[0] ? `：${cell.artifact_names[0]}` : ""}` : ""}
      </div>
      {cell.samples.map((sample) => (
        <div key={sample.node_id} className="truncate text-ink">
          <span className={sample.state === "error" ? "text-state-error" : "text-ink-subtle"}>{sample.state === "error" ? "✕ " : "· "}</span>
          {sample.label || "（无摘要）"}
        </div>
      ))}
    </div>
  );
}
