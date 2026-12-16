import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type CSSProperties,
  type MouseEvent as ReactMouseEvent,
  type PointerEvent as ReactPointerEvent,
} from "react";
import {
  ChevronDown,
  ChevronRight,
  ExternalLink,
  Plus,
  Settings2,
  Star,
} from "lucide-react";

import { ApiError } from "../../api";
import { hueSwatchClass } from "../../projectIcons";
import {
  ENTRY_LABEL,
  SCALE_LABEL,
  SCALE_ORDER,
  SCALE_WINDOW,
  snapWindow,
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
  readWindow,
  scaleOf,
  shortDay,
  sliderToWindow,
  todayKey,
  todoUrgency,
  updateScheduleEntry,
  windowShape,
  windowToSlider,
  writeExpanded,
  writeWindow,
  type DayCell,
  type EntryFields,
  type ProjectRow,
  type RowActivity,
  type ScheduleEntry,
  type TimelineScale,
  type TimelineSnapshot,
} from "../../timeline";
import type { ActiveNodeEntry, SessionInfo } from "../../types";
import { ProjectGlyph } from "../ProjectGlyph";
import { TimelinePanel, todoStatusLine, type PanelSubject } from "./TimelinePanel";

const HEAD_WIDTH = 216;
const ROW_HEIGHT = 48;
const LANE_HEIGHT = 32;
const REFRESH_MS = 30_000;
/** Pointer travel before a press counts as a drag rather than a click. */
const DRAG_SLOP = 4;

type Props = {
  sessions: SessionInfo[];
  /** Live feed; a change here triggers a quiet refetch of derived activity. */
  activeEntries: ActiveNodeEntry[];
  /** Opens a project's canvas in its own tab, optionally focused on a node. */
  onOpenCanvas: (projectId: string, nodeId?: string | null) => void;
  onError: (message: string) => void;
  onToast: (message: string) => void;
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

/** A pending left-drag across the plot: one day, or a span of them. */
type Selection = { from: string; to: string } | null;

/** The day or span the open panel belongs to, scoped to the row it was
 * picked on. `projectId === null` is the global strip. */
type DayMark = { from: string; to: string; projectId: string | null; planspaceId: string | null };

/** Follow the panel's detail layers back to the day or range they came from,
 * so the highlight stays put while the user reads a step inside the panel. */
function markOf(subject: PanelSubject): DayMark | null {
  let current: PanelSubject = subject;
  while (current) {
    if (current.kind === "day") {
      return { from: current.day, to: current.day, projectId: current.projectId, planspaceId: current.planspaceId };
    }
    if (current.kind === "range") {
      return { from: current.from, to: current.to, projectId: current.projectId, planspaceId: current.planspaceId };
    }
    if (current.kind === "entry") {
      current = current.from ?? null;
      continue;
    }
    if (current.kind === "node") {
      current = current.from;
      continue;
    }
    return null;
  }
  return null;
}

type Menu = { x: number; y: number; projectId: string; planspaceId: string | null };

export function TimelineView({ sessions, activeEntries, onOpenCanvas, onError, onToast }: Props) {
  const [windowDays, setWindowDays] = useState<number>(() => readWindow());
  /* The visible window is anchored on `focus` (the today line by default). */
  const [focus, setFocus] = useState<string>(() => todayKey());
  const [snapshot, setSnapshot] = useState<TimelineSnapshot | null>(null);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [expanded, setExpanded] = useState<Set<string>>(() => new Set(readExpanded()));
  const [subject, setSubject] = useState<PanelSubject>(null);
  const [selection, setSelection] = useState<Selection>(null);
  const [menu, setMenu] = useState<Menu | null>(null);
  const [hoverInfo, setHoverInfo] = useState<{ day: string; label: string; cell: DayCell } | null>(null);
  /* Sorting is opt-in per project: right-click a row head to enable it. */
  const [sortEnabledFor, setSortEnabledFor] = useState<string | null>(null);
  const [dragOrder, setDragOrder] = useState<string[] | null>(null);
  const [dragRow, setDragRow] = useState<{ id: string; from: number; to: number; dy: number } | null>(null);
  const [onlyFlagged, setOnlyFlagged] = useState(false);
  const [pan, setPan] = useState<number | null>(null);
  const bodyRef = useRef<HTMLDivElement | null>(null);
  const [bodyWidth, setBodyWidth] = useState(960);
  const hoverRef = useRef<{ projectId: string | null; planspaceId: string | null; day: string } | null>(null);
  const requestRef = useRef(0);

  const today = todayKey();
  const shape = windowShape(windowDays);
  const start = addDays(focus, -shape.past);
  const end = addDays(focus, shape.future);
  const dayCount = dayDiff(start, end) + 1;
  const days = useMemo(() => Array.from({ length: dayCount }, (_, index) => addDays(start, index)), [start, dayCount]);
  const plotWidth = Math.max(bodyWidth - HEAD_WIDTH, 240);
  const dayWidth = plotWidth / dayCount;
  const xOf = (day: string) => dayDiff(start, day) * dayWidth;
  const snapped = scaleOf(windowDays);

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

  /* A scale drag re-derives `start`/`end` on every step; coalesce those into
   * one read so the slider stays smooth instead of queueing a request per
   * pixel. The first load still runs immediately. */
  const firstLoad = useRef(true);
  useEffect(() => {
    if (firstLoad.current) {
      firstLoad.current = false;
      void load();
      return;
    }
    const timer = window.setTimeout(() => void load(true), 160);
    return () => window.clearTimeout(timer);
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

  useEffect(() => writeWindow(windowDays), [windowDays]);
  useEffect(() => writeExpanded([...expanded]), [expanded]);

  const rows = snapshot?.rows ?? [];
  const entries = snapshot?.entries ?? [];
  const watch = snapshot?.watch ?? null;
  const activeMark = useMemo(() => markOf(subject), [subject]);
  /* Panning moves only the plot: the project column stays put. Each plot
   * element translates by this variable, set on the shared wrapper. */
  const panStyle = { "--tl-pan": `${pan ?? 0}px` } as CSSProperties;
  const panning = pan !== null ? " tl-pan" : "";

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
      || entries.some((entry) => entry.project_id === row.project_id && entry.type === "todo" && todoUrgency(entry, today) !== "done"),
    );
  }, [dragOrder, entries, onlyFlagged, rows, today, watch]);

  /* ---- watch list edits ---- */

  const saveWatch = useCallback(async (
    projects: string[],
    autoOrdered: boolean,
    hiddenLanes?: string[],
  ) => {
    if (!watch) return;
    setBusy(true);
    try {
      await putTimelineWatch(projects, autoOrdered, watch.revision, hiddenLanes ?? watch.hidden_lanes);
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
    void saveWatch([...orderedRows.map((row) => row.project_id), projectId], watch.auto_ordered);
  };
  const hideLane = (planspaceId: string) => {
    if (!watch || watch.hidden_lanes.includes(planspaceId)) return;
    /* Hiding a lane is a visibility choice, not an ordering one: the automatic
     * order keeps running for a user who never dragged a row by hand. */
    void saveWatch(watch.projects, watch.auto_ordered, [...watch.hidden_lanes, planspaceId]);
  };
  const showLane = (planspaceId: string) => {
    if (!watch) return;
    void saveWatch(watch.projects, watch.auto_ordered, watch.hidden_lanes.filter((id) => id !== planspaceId));
  };
  const autoPick = () => {
    const recent = sessions
      .filter((session) => !session.archived_at)
      .sort((a, b) => (b.last_activity_at ?? b.created_at) - (a.last_activity_at ?? a.created_at))
      .slice(0, 5)
      .map((session) => session.id);
    void saveWatch(recent, true);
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
    return ok ? (created as unknown as ScheduleEntry) : null;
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
      if (ok) onToast(`已下发「${entry.title}」为待办步骤`);
    });

  /* ---- keyboard ---- */

  const goBack = useCallback(() => {
    setSubject((current) => {
      if (current?.kind === "node") return current.from;
      if (current?.kind === "entry" && current.from) return current.from;
      return null;
    });
  }, []);

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      const target = event.target as HTMLElement | null;
      if (target && target.closest("input, textarea, select, [contenteditable='true']")) return;
      if (event.key === "Escape") {
        if (menu) setMenu(null);
        else if (selection) setSelection(null);
        else if (subject?.kind === "node" || (subject?.kind === "entry" && subject.from)) goBack();
        else setSubject(null);
      } else if ((event.key === "n" || event.key === "N") && !event.metaKey && !event.ctrlKey && hoverRef.current) {
        event.preventDefault();
        const spot = hoverRef.current;
        setSubject({ kind: "day", projectId: spot.projectId, planspaceId: spot.planspaceId, day: spot.day });
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [goBack, menu, selection, subject]);

  /* ---- derived ---- */

  /** Lane ids the user removed from the timeline; their entries stay out of
   * the project row too, so a removed direction leaves no trace behind. */
  const hiddenLaneIds = useMemo(
    () => new Set(rows.flatMap((row) => row.hidden_lanes.map((lane) => lane.planspace_id))),
    [rows],
  );

  const entriesFor = (projectId: string | null, planspaceId: string | null, lanesShown: boolean) =>
    entries.filter((entry) => {
      if (entry.project_id !== projectId) return false;
      if (entry.planspace_id && hiddenLaneIds.has(entry.planspace_id)) return false;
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

  /* ---- panning: right-button drag moves the window sideways ---- */

  const startPan = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (event.button !== 2) return;
    /* A right press on a row head is that row's context menu, not a pan. */
    if ((event.target as HTMLElement).closest("[data-row-head]")) return;
    const originX = event.clientX;
    let dx = 0;
    setPan(0);
    const move = (moveEvent: PointerEvent) => {
      dx = moveEvent.clientX - originX;
      setPan(dx);
    };
    const up = () => {
      window.removeEventListener("pointermove", move);
      window.removeEventListener("pointerup", up);
      setPan(null);
      if (Math.abs(dx) >= DRAG_SLOP) {
        setFocus((current) => addDays(current, -Math.round(dx / Math.max(dayWidth, 1))));
      }
    };
    window.addEventListener("pointermove", move);
    window.addEventListener("pointerup", up);
  };

  /* ---- selection: left drag picks a span of days ---- */

  const trackDrag = useRef<{ x: number; day: string; moved: boolean } | null>(null);

  const dayAt = (clientX: number, element: HTMLElement): string => {
    const rect = element.getBoundingClientRect();
    const index = Math.max(0, Math.min(dayCount - 1, Math.floor((clientX - rect.left) / dayWidth)));
    return addDays(start, index);
  };

  const beginSelection = (
    event: ReactPointerEvent<HTMLDivElement>,
    projectId: string | null,
    planspaceId: string | null,
  ) => {
    if (event.button !== 0) return;
    const track = event.currentTarget;
    const day = dayAt(event.clientX, track);
    trackDrag.current = { x: event.clientX, day, moved: false };
    setSelection(null);
    /* The span lives in a ref as well as in state: the release handler needs
     * the *last* value, and a state updater is not a place to decide what to
     * open next. */
    let span: { from: string; to: string } | null = null;
    const move = (moveEvent: PointerEvent) => {
      const drag = trackDrag.current;
      if (!drag) return;
      if (!drag.moved && Math.abs(moveEvent.clientX - drag.x) < DRAG_SLOP) return;
      drag.moved = true;
      const current = dayAt(moveEvent.clientX, track);
      span = drag.day <= current ? { from: drag.day, to: current } : { from: current, to: drag.day };
      setSelection(span);
    };
    const up = () => {
      window.removeEventListener("pointermove", move);
      window.removeEventListener("pointerup", up);
      const drag = trackDrag.current;
      trackDrag.current = null;
      setSelection(null);
      if (drag?.moved && span) {
        setSubject({ kind: "range", projectId, planspaceId, from: span.from, to: span.to });
      } else {
        setSubject({ kind: "day", projectId, planspaceId, day: drag?.day ?? day });
      }
    };
    window.addEventListener("pointermove", move);
    window.addEventListener("pointerup", up);
  };

  /* ---- row reorder: only while this project's sort mode is on ---- */

  const startRowDrag = (event: ReactPointerEvent<HTMLDivElement>, projectId: string) => {
    if (event.button !== 0 || sortEnabledFor !== projectId) return;
    event.preventDefault();
    const order = orderedRows.map((row) => row.project_id);
    const from = order.indexOf(projectId);
    const originY = event.clientY;
    let moved = false;
    let next = order;
    const move = (moveEvent: PointerEvent) => {
      const dy = moveEvent.clientY - originY;
      if (!moved && Math.abs(dy) < DRAG_SLOP) return;
      moved = true;
      const to = Math.max(0, Math.min(order.length - 1, from + Math.round(dy / ROW_HEIGHT)));
      next = [...order];
      next.splice(from, 1);
      next.splice(to, 0, projectId);
      /* Only the visual gap moves while dragging: `dragOrder` stays untouched,
       * because reordering it here *and* shifting the rows would move each one
       * twice. The order is committed on release. */
      setDragRow({ id: projectId, from, to, dy });
    };
    const up = () => {
      window.removeEventListener("pointermove", move);
      window.removeEventListener("pointerup", up);
      setDragRow(null);
      /* A drag must not leave the pointer having selected another row's
       * title text; browsers start a selection on pointermove by default. */
      window.getSelection()?.removeAllRanges();
      if (!moved || !watch) {
        return;
      }
      setDragOrder(next);
      const hidden = watch.projects.filter((id) => !next.includes(id));
      void saveWatch([...next, ...hidden], false).finally(() => setDragOrder(null));
    };
    window.addEventListener("pointermove", move);
    window.addEventListener("pointerup", up);
  };

  /* ---- rendering helpers ---- */

  const openMenu = (event: ReactMouseEvent, projectId: string, planspaceId: string | null) => {
    event.preventDefault();
    event.stopPropagation();
    setMenu({ x: event.clientX, y: event.clientY, projectId, planspaceId });
  };

  const renderTrack = (
    key: string,
    activity: RowActivity,
    hue: string,
    height: number,
    projectId: string | null,
    planspaceId: string | null,
    rowEntries: ScheduleEntry[],
    label: string,
  ) => {
    const iconHue = hueSwatchClass(hue);
    /* The panel's day/range stays marked after the drag ends; a live drag
     * wins while it is still in progress. Global picks mark every track. */
    const mark = activeMark
      && (activeMark.projectId === null
        || (activeMark.projectId === projectId && activeMark.planspaceId === planspaceId))
      ? activeMark
      : null;
    const highlight = selection ?? mark;
    return (
      <div
        key={key}
        className={"tl-track relative select-none" + panning}
        style={{ height, width: plotWidth, touchAction: "none" }}
        onPointerDown={(event) => beginSelection(event, projectId, planspaceId)}
        onPointerMove={(event) => {
          if (pan !== null) return;
          const day = dayAt(event.clientX, event.currentTarget);
          hoverRef.current = { projectId, planspaceId, day };
          /* Hovering fires on every pixel; only a change of day (or of the
           * cell behind it) is worth a render of the whole plot. */
          const cell = activity.days[day];
          setHoverInfo((current) => {
            if (!cell) return current === null ? current : null;
            if (current?.day === day && current?.label === label && current.cell === cell) return current;
            return { day, label, cell };
          });
        }}
        onPointerLeave={() => {
          hoverRef.current = null;
          setHoverInfo(null);
        }}
      >
        {/* day stripes: painted, never focusable — the track owns the pointer.
            Keyed by slot index, not by date: a scale switch then moves each
            stripe to its new left/width instead of tearing the whole grid
            down and painting a fresh one. */}
        {days.map((day, index) => {
          const cell = activity.days[day];
          const level = intensity(cell?.done ?? 0);
          const past = day <= today;
          return (
            <span
              key={index}
              aria-hidden="true"
              className={
                "tl-cell absolute top-1/2 -translate-y-1/2 rounded-[3px] "
                + (level ? iconHue : past ? "bg-surface-sunken" : "")
              }
              style={{
                left: index * dayWidth + 1,
                width: Math.max(dayWidth - 2, 2),
                height: height - 14,
                opacity: level ? RAMP_OPACITY[level] : past ? 0.7 : 1,
              }}
            />
          );
        })}

        {/* the dragged span, or the day/range the open panel belongs to */}
        {highlight && (
          <span
            className={
              "pointer-events-none absolute inset-y-1 z-[1] rounded-[4px] border bg-brand/15 "
              + (selection ? "border-brand/60" : "border-brand")
            }
            style={{
              left: xOf(highlight.from),
              width: Math.max(xOf(highlight.to) - xOf(highlight.from) + dayWidth, 4),
            }}
          />
        )}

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
              onPointerDown={(event) => event.stopPropagation()}
              onClick={() => setSubject({ kind: "entry", entryId: entry.id })}
              className="tl-cell absolute bottom-0.5 h-[5px] rounded-full bg-ink/25 transition hover:bg-ink/45"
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
              onPointerDown={(event) => event.stopPropagation()}
              onClick={() => setSubject({ kind: "entry", entryId: entry.id })}
              className={
                "tl-cell absolute top-0.5 h-[calc(100%-4px)] w-[3px] rounded-full bg-ink-strong/70 transition hover:bg-ink-strong "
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
        {todayVisible && activity.waiting.length > 0 && projectId && (
          <button
            type="button"
            title={`${activity.waiting.length} 个步骤等你处理`}
            onPointerDown={(event) => event.stopPropagation()}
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
      </div>
    );
  };

  /* ---- layout ---- */

  return (
    <div className="relative flex min-h-0 flex-1 flex-col overflow-hidden">
      {/* toolbar */}
      <div className="flex flex-none flex-wrap items-center gap-2 border-b border-line px-4 py-2.5 sm:px-6">
        <div className="inline-flex items-center rounded-[9px] border border-line bg-surface-sunken p-0.5">
          {SCALE_ORDER.map((scale: TimelineScale) => (
            <button
              key={scale}
              type="button"
              aria-pressed={snapped === scale}
              onClick={() => setWindowDays(SCALE_WINDOW[scale])}
              className={
                "relative z-[1] h-7 rounded-[7px] px-2.5 text-[12px] font-medium transition-colors duration-[140ms] "
                + (snapped === scale
                  ? "bg-surface-raised text-ink-strong shadow-card"
                  : "text-ink-muted hover:text-ink")
              }
            >
              {SCALE_LABEL[scale]}
            </button>
          ))}
        </div>

        {/* Free zoom: continuous, settling onto a named stop on release. */}
        <label className="flex items-center gap-2" title="拖动调整可见天数">
          <input
            type="range"
            min={0}
            max={1}
            step={0.001}
            value={windowToSlider(windowDays)}
            onChange={(event) => setWindowDays(sliderToWindow(Number(event.target.value)))}
            onPointerUp={() => setWindowDays((current) => snapWindow(current))}
            onKeyUp={() => setWindowDays((current) => snapWindow(current))}
            aria-label="时间尺度"
            className="mc-range w-[116px] cursor-pointer"
          />
          <span className="w-[46px] text-[11.5px] tabular-nums text-ink-muted">
            {snapped ? SCALE_LABEL[snapped] : `${dayCount} 天`}
          </span>
        </label>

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
        <AddProject unwatched={unwatched} disabled={!watch} onAdd={addWatch} />
        <button
          type="button"
          className={TOOL + " gap-1 px-2.5"}
          onClick={() => setSubject({ kind: "day", projectId: null, planspaceId: null, day: today })}
        >
          <Plus size={14} /> 新建日程
        </button>
      </div>

      {overdue.length > 0 && (
        <div className="flex flex-none items-center gap-2 border-b border-state-error/25 bg-state-error-soft px-6 py-1.5 text-[12px] text-state-error">
          <span className="font-medium">{overdue.length} 个待办已逾期</span>
          {overdue.slice(0, 3).map((entry) => (
            <button key={entry.id} type="button" className="truncate underline-offset-2 hover:underline" onClick={() => setSubject({ kind: "entry", entryId: entry.id })}>
              {entry.title}
            </button>
          ))}
        </div>
      )}

      <div
        className="relative min-h-0 flex-1 overflow-y-auto overflow-x-hidden"
        onPointerDown={startPan}
        onContextMenu={(event) => {
          /* Right-drag pans; a right press on a row head opens its own menu. */
          if (!(event.target as HTMLElement).closest("[data-row-head]")) event.preventDefault();
        }}
      >
        <div ref={bodyRef} className="relative min-w-0 pb-24">
          <div style={panStyle}>
            {/* axis */}
            <div className="sticky top-0 z-20 flex border-b border-line bg-surface/95 backdrop-blur" style={{ height: 30 }}>
              <div className="relative z-10 flex-none border-r border-line bg-surface" style={{ width: HEAD_WIDTH }} />
              <div className={"relative" + panning} style={{ width: plotWidth }}>
                {days.map((day, index) => {
                  const step = dayWidth < 14 ? 7 : dayWidth < 28 ? 2 : 1;
                  const first = day.endsWith("-01");
                  if (index % step !== 0 && !first) return null;
                  return (
                    <span
                      key={day}
                      className={
                        "tl-cell absolute top-1/2 -translate-y-1/2 whitespace-nowrap text-[10.5px] "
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
              <div className="flex border-b border-line/60" style={{ height: 28 }}>
                <div className="relative z-10 flex flex-none items-center border-r border-line bg-surface px-4 text-[11.5px] text-ink-muted" style={{ width: HEAD_WIDTH }}>全局</div>
                <div className={"relative" + panning} style={{ width: plotWidth }}>
                  {globalEntries.filter((entry) => entry.date && entry.date >= start && entry.date <= end).map((entry) => (
                    <button
                      key={entry.id}
                      type="button"
                      onClick={() => setSubject({ kind: "entry", entryId: entry.id })}
                      className="tl-cell absolute top-1/2 max-w-[160px] -translate-y-1/2 truncate rounded-full border border-line bg-surface-raised px-2 py-0.5 text-[11px] text-ink hover:border-line-strong"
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
            {orderedRows.map((row, index) => {
              const open = expanded.has(row.project_id);
              const rowEntries = entriesFor(row.project_id, null, open && row.lanes.length > 0);
              const milestones = entries.filter(
                (entry) => entry.project_id === row.project_id && entry.type === "milestone" && entry.date && entry.date >= start && entry.date <= end,
              );
              const lanesShown = open ? row.lanes : [];
              const blockHeight = ROW_HEIGHT + lanesShown.length * LANE_HEIGHT;
              const status = [
                row.waiting.length ? `⏳ ${row.waiting.length} 待处理` : "",
                `${row.lanes.length} 个方向${row.hidden_lanes.length ? ` · ${row.hidden_lanes.length} 已移除` : ""}`,
              ].filter(Boolean).join(" · ");
              const dragging = dragRow?.id === row.project_id;
              /* Rows between the dragged row's old and new slot slide one row
               * over, so the list reads as a single moving gap. */
              const shift = !dragRow || dragging
                ? 0
                : dragRow.from < dragRow.to
                  ? index > dragRow.from && index <= dragRow.to ? -ROW_HEIGHT : 0
                  : dragRow.from > dragRow.to
                    ? index >= dragRow.to && index < dragRow.from ? ROW_HEIGHT : 0
                    : 0;
              return (
                <div
                  key={row.project_id}
                  className={
                    "relative border-b border-line/60 "
                    + (dragging
                      ? "z-30 rounded-md bg-surface-raised shadow-[0_10px_24px_rgb(var(--shadow)/0.18)]"
                      : "tl-row")
                  }
                  style={
                    dragging
                      ? { transform: `translateY(${dragRow.dy}px)`, transition: "none" }
                      : { transform: shift ? `translateY(${shift}px)` : undefined }
                  }
                >
                  <div className="flex" style={{ height: ROW_HEIGHT }}>
                    <div
                      data-row-head
                      className={
                        "relative z-10 flex flex-none items-center gap-2 border-r border-line bg-surface pl-2 pr-2 select-none "
                        + (sortEnabledFor === row.project_id ? "cursor-grab active:cursor-grabbing" : "")
                      }
                      style={{ width: HEAD_WIDTH }}
                      onPointerDown={(event) => startRowDrag(event, row.project_id)}
                      onContextMenu={(event) => openMenu(event, row.project_id, null)}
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
                        <ChevronDown
                          size={14}
                          style={{ transform: open ? "none" : "rotate(-90deg)", transition: "transform var(--dur-base) var(--ease-out)" }}
                        />
                      </button>
                      <button
                        type="button"
                        className="flex min-w-0 flex-1 items-center gap-2 text-left"
                        onClick={() => setSubject({ kind: "lanes", projectId: row.project_id })}
                        title="方向与可见性"
                      >
                        <ProjectGlyph icon={row.icon} size={28} className={row.bound_here ? "" : "opacity-60"} />
                        <span className="min-w-0">
                          <span className="block truncate text-[13px] font-medium text-ink-strong">{row.name || "未命名"}</span>
                          <span className="block truncate text-[10.5px] text-ink-muted">{status}</span>
                        </span>
                      </button>
                      <button
                        type="button"
                        title="在新标签页的画布中打开"
                        aria-label="在新标签页的画布中打开"
                        className="hidden h-6 w-6 flex-none place-items-center rounded text-ink-subtle hover:text-ink group-hover/row:grid"
                        onClick={() => onOpenCanvas(row.project_id)}
                      >
                        <ExternalLink size={13} />
                      </button>
                    </div>
                    {renderTrack(row.project_id, row, row.icon.hue, ROW_HEIGHT, row.project_id, null, rowEntries, row.name)}
                  </div>

                  {/* lanes: open and close by animating the block's height */}
                  <div
                    className="tl-lanes overflow-hidden"
                    style={{ height: open ? lanesShown.length * LANE_HEIGHT : 0 }}
                  >
                    {lanesShown.map((lane) => (
                      <div
                        key={lane.planspace_id}
                        className="flex border-t border-dashed border-line/50"
                        style={{ height: LANE_HEIGHT }}
                      >
                        <div
                          data-row-head
                          className="relative z-10 flex flex-none items-center gap-1.5 border-r border-line bg-surface pl-9 pr-2 select-none"
                          style={{ width: HEAD_WIDTH }}
                          onContextMenu={(event) => openMenu(event, row.project_id, lane.planspace_id)}
                        >
                          <span className="truncate text-[11.5px] text-ink-muted" title={lane.title}>{lane.title}</span>
                          {lane.waiting.length > 0 && <span className="text-[10px] text-state-waiting">⏳{lane.waiting.length}</span>}
                        </div>
                        {renderTrack(lane.planspace_id, lane, row.icon.hue, LANE_HEIGHT, row.project_id, lane.planspace_id, entriesFor(row.project_id, lane.planspace_id, true), `${row.name} / ${lane.title}`)}
                      </div>
                    ))}
                  </div>

                  {/* milestones span the whole project block */}
                  {milestones.map((entry) => {
                    const left = HEAD_WIDTH + xOf(entry.date!) + dayWidth / 2;
                    const countdown = dayDiff(today, entry.date!);
                    return (
                      <span key={entry.id}>
                        <span
                          className={"pointer-events-none absolute top-0 z-[1] border-l-[1.5px] border-dashed border-ink/50" + panning}
                          style={{ left, height: blockHeight }}
                        />
                        <button
                          type="button"
                          onClick={() => setSubject({ kind: "entry", entryId: entry.id })}
                          className={"absolute top-0 z-[3] max-w-[140px] truncate rounded-r-md bg-ink-strong px-1.5 py-[1px] text-[10px] font-medium text-surface" + panning}
                          style={{ left }}
                          title={`里程碑 · ${entry.title}`}
                        >
                          ⚑ {entry.title}{countdown >= 0 && countdown <= 7 ? ` · D-${countdown}` : ""}
                        </button>
                      </span>
                    );
                  })}
                </div>
              );
            })}

            {/* today line (clipped to the plot so panning never crosses the heads) */}
            {todayVisible && (
              <div
                className="pointer-events-none absolute bottom-0 top-[30px] z-[1] overflow-hidden"
                style={{ left: HEAD_WIDTH, width: plotWidth }}
              >
                <div className={"absolute inset-0" + panning}>
                  <span className="absolute bottom-0 top-0 w-px bg-brand/70" style={{ left: todayX }} />
                </div>
              </div>
            )}
          </div>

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

          {watch && orderedRows.length > 0 && (
            <div className="px-6 pt-3 text-[11px] text-ink-subtle">
              左键拖动框选一段时间 · 单击任意一天（空白日也可以）在侧栏查看并新建 · 右键拖动横向平移 ·
              右键项目行可编辑方向或开启拖动排序
            </div>
          )}
        </div>
      </div>

      {/* undated drawer. Only this strip steps aside for the panel: the plot
          above it keeps its width, so opening a detail never reflows the grid. */}
      <div
        className="absolute bottom-0 left-0 z-30 border-t border-line bg-surface-raised/95 backdrop-blur transition-[right] duration-[var(--dur-modal)]"
        style={{ right: subject ? "min(360px, 100%)" : 0 }}
      >
        <UndatedDrawer
          entries={undated}
          rows={rows}
          onSelect={(entryId) => setSubject({ kind: "entry", entryId })}
        />
      </div>

      {hoverInfo && <HoverCard info={hoverInfo} />}

      {menu && (
        <RowMenu
          menu={menu}
          row={rows.find((row) => row.project_id === menu.projectId) ?? null}
          sorting={sortEnabledFor === menu.projectId}
          busy={busy}
          onToggleSort={() => {
            setSortEnabledFor((current) => (current === menu.projectId ? null : menu.projectId));
            setMenu(null);
          }}
          onLanes={() => {
            setSubject({ kind: "lanes", projectId: menu.projectId });
            setMenu(null);
          }}
          onHideLane={(laneId) => {
            hideLane(laneId);
            setMenu(null);
          }}
          onUnwatch={() => {
            unwatch(menu.projectId);
            setMenu(null);
          }}
          onClose={() => setMenu(null)}
        />
      )}

      <TimelinePanel
        subject={subject}
        rows={rows}
        entries={entries}
        busy={busy}
        onClose={() => setSubject(null)}
        onBack={goBack}
        onSave={saveEntry}
        onDelete={removeEntry}
        onDispatch={dispatchEntry}
        onCreate={createEntry}
        onSelectEntry={(entryId, from) => setSubject({ kind: "entry", entryId, from })}
        onOpenNode={(projectId, nodeId, from) => setSubject({ kind: "node", projectId, nodeId, from })}
        onOpenCanvas={onOpenCanvas}
        onHideLane={hideLane}
        onShowLane={showLane}
      />
    </div>
  );
}

const TOOL =
  "inline-flex h-8 min-w-8 items-center justify-center rounded-[9px] border border-line bg-surface-raised px-2 text-[12.5px] font-medium text-ink-muted transition hover:border-line-strong hover:text-ink disabled:opacity-45";

/* ---- pieces ---- */

function AddProject({
  unwatched,
  disabled,
  onAdd,
}: {
  unwatched: SessionInfo[];
  disabled: boolean;
  onAdd: (projectId: string) => void;
}) {
  const [open, setOpen] = useState(false);
  return (
    <div className="relative">
      <button type="button" className={TOOL + " gap-1 px-2.5"} onClick={() => setOpen((value) => !value)} disabled={disabled}>
        <Plus size={14} /> 添加项目
      </button>
      {open && (
        <div className="absolute right-0 top-9 z-50 max-h-[320px] w-[260px] overflow-y-auto rounded-[12px] border border-line bg-surface-raised p-1.5 shadow-[0_12px_32px_rgb(var(--shadow)/0.18)]">
          {unwatched.length === 0 && <div className="px-2 py-3 text-[12px] text-ink-muted">所有项目都已在时间线上。</div>}
          {unwatched.map((session) => (
            <button
              key={session.id}
              type="button"
              onClick={() => {
                onAdd(session.id);
                setOpen(false);
              }}
              className="flex w-full items-center gap-2 rounded-md px-2 py-1.5 text-left text-[12.5px] text-ink hover:bg-surface-sunken"
            >
              <ProjectGlyph icon={session.icon} size={20} />
              <span className="truncate">{session.name?.trim() || "未命名"}</span>
            </button>
          ))}
        </div>
      )}
    </div>
  );
}

function UndatedDrawer({
  entries,
  onSelect,
  rows,
}: {
  entries: ScheduleEntry[];
  onSelect: (entryId: string) => void;
  rows: ProjectRow[];
}) {
  const [open, setOpen] = useState(false);
  return (
    <>
      <button
        type="button"
        onClick={() => setOpen((value) => !value)}
        className="flex w-full items-center gap-2 px-6 py-2 text-left text-[12px] text-ink-muted hover:text-ink"
      >
        {open ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
        未排期 · {entries.length}
      </button>
      {open && (
        <div className="flex max-h-[160px] flex-wrap gap-1.5 overflow-y-auto px-6 pb-3">
          {entries.length === 0 && <span className="text-[12px] text-ink-subtle">没有未排期的待办。</span>}
          {entries.map((entry) => {
            const owner = rows.find((row) => row.project_id === entry.project_id);
            return (
              <button
                key={entry.id}
                type="button"
                onClick={() => onSelect(entry.id)}
                className="inline-flex max-w-[260px] items-center gap-1.5 truncate rounded-full border border-line bg-surface px-2.5 py-1 text-[12px] text-ink hover:border-line-strong"
              >
                {owner && <ProjectGlyph icon={owner.icon} size={20} />}
                <span className="truncate">{entry.title}</span>
              </button>
            );
          })}
        </div>
      )}
    </>
  );
}

function RowMenu({
  menu,
  row,
  sorting,
  busy,
  onToggleSort,
  onLanes,
  onHideLane,
  onUnwatch,
  onClose,
}: {
  menu: Menu;
  row: ProjectRow | null;
  sorting: boolean;
  busy: boolean;
  onToggleSort: () => void;
  onLanes: () => void;
  onHideLane: (laneId: string) => void;
  onUnwatch: () => void;
  onClose: () => void;
}) {
  const item =
    "flex w-full items-center gap-2 rounded-md px-2 py-1.5 text-left text-[12.5px] text-ink transition-colors hover:bg-surface-sunken disabled:opacity-45";
  const lane = menu.planspaceId
    ? row?.lanes.find((entry) => entry.planspace_id === menu.planspaceId)
    : null;
  return (
    <>
      <div
        className="fixed inset-0 z-[60]"
        onPointerDown={onClose}
        onContextMenu={(event) => {
          event.preventDefault();
          onClose();
        }}
      />
      <div
        role="menu"
        className="fixed z-[61] w-[200px] rounded-[11px] border border-line bg-surface-raised p-1.5 text-[12.5px] shadow-[0_14px_34px_rgb(var(--shadow)/0.22)]"
        style={{
          left: Math.min(menu.x, window.innerWidth - 212),
          top: Math.min(menu.y, window.innerHeight - 190),
        }}
      >
        <div className="truncate px-2 py-1 text-[11px] text-ink-subtle">{row?.name || "未命名"}</div>
        {lane ? (
          <button type="button" className={item} disabled={busy} onClick={() => onHideLane(lane.planspace_id)}>
            从时间线移除「{lane.title}」
          </button>
        ) : (
          <>
            <button type="button" className={item} disabled={busy} onClick={onToggleSort}>
              {sorting ? "结束拖动排序" : "开启拖动排序"}
            </button>
            <button type="button" className={item} onClick={onLanes}>
              <Settings2 size={13} /> 编辑方向…
            </button>
            <button type="button" className={item} disabled={busy} onClick={onUnwatch}>
              <Star size={13} /> 从时间线移除项目
            </button>
          </>
        )}
      </div>
    </>
  );
}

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
      onKeyDown={(event) => {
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
      {entry.dispatched_node_ids.length > 0 && (
        <svg viewBox="0 0 24 24" width={10} height={10} className="flex-none opacity-70" fill="none" stroke="currentColor" strokeWidth={2} aria-hidden="true">
          <path d="M10 13a5 5 0 0 0 7.5.5l3-3a5 5 0 0 0-7-7l-1.7 1.7" />
          <path d="M14 11a5 5 0 0 0-7.5-.5l-3 3a5 5 0 0 0 7 7l1.7-1.7" />
        </svg>
      )}
      <span className="truncate">{entry.title}</span>
      {overdueDays > 0 && <span className="flex-none text-[10px] font-medium">逾期{overdueDays}天</span>}
    </div>
  );
}

function HoverCard({ info }: { info: { day: string; label: string; cell: DayCell } }) {
  const cell = info.cell;
  return (
    <div className="pointer-events-none absolute bottom-12 left-4 z-[5] max-w-[320px] rounded-[10px] border border-line bg-surface-raised p-2.5 text-[12px] shadow-[0_10px_30px_rgb(var(--shadow)/0.18)]">
      <div className="mb-1 font-medium text-ink-strong">
        {formatDay(info.day, true)} · {info.label}
      </div>
      <div className="mb-1.5 text-ink-muted">完成 {cell.done} 步</div>
      {cell.samples.slice(0, 4).map((sample) => (
        <div key={sample.node_id} className="truncate text-ink">
          <span className="text-ink-subtle">· </span>
          {sample.label || "（无摘要）"}
        </div>
      ))}
    </div>
  );
}
