import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type MouseEvent as ReactMouseEvent,
  type PointerEvent as ReactPointerEvent,
} from "react";
import { ChevronDown, ChevronRight, Plus, Undo2 } from "lucide-react";

import { ApiError } from "../../api";
import { EXIT_MS, useLatest, usePresence } from "../../motion";
import { isProjectHue, type ProjectHue } from "../../projectIcons";
import {
  addDays,
  bindPlanNodes,
  createPlan,
  dayDiff,
  deletePlan,
  formatDay,
  getTimeline,
  isLiveState,
  isWaitingState,
  laneColorValue,
  MAX_WINDOW,
  MIN_WINDOW,
  putTimelineWatch,
  readWindow,
  SCALE_LABEL,
  SCALE_ORDER,
  SCALE_WINDOW,
  scaleOf,
  shortDay,
  sliderToWindow,
  snapWindow,
  todayKey,
  unbindPlanNodes,
  updatePlan,
  updateTimelineMeta,
  weekdayIndex,
  weekdayLabel,
  windowToSlider,
  writeWindow,
  type PanelSubject,
  type Plan,
  type PlanFields,
  type ProjectRow,
  type TimelineNode,
  type TimelineScale,
  type TimelineSnapshot,
} from "../../timeline";
import {
  assignPlanSlots,
  buildNodeEdgePath,
  buildPlanEdgePath,
  causalChain,
  centerXOfDay,
  computeForestComponents,
  computeNonInterleavingDrop,
  dayAtX,
  daysBetween,
  elasticColumns,
  endXOfDay,
  layoutDayStack,
  neighborBarycenters,
  nodesFallingOut,
  orderContainerDayNodes,
  OVERVIEW_ANCHOR_RATIO,
  overviewDayAtX,
  overviewDayX,
  overviewVisibleDays,
  spanWidth,
  transitiveReduceNodeEdges,
  WING_DAY_WIDTH,
  xOfDay,
  zoomOverviewAroundX,
  type ForestInfo,
  type ReducedEdge,
  type Segment,
} from "../../timelineLayout";
import type { ActiveNodeEntry, SessionInfo } from "../../types";
import { ProjectGlyph } from "../ProjectGlyph";
import { TimelinePanel, type PanelCallbacks } from "./TimelinePanel";

const HEAD_WIDTH = 216;
const AXIS_HEIGHT = 40;
const ROW_PAD = 10;
const PLAN_TITLE_H = 24;
const PLAN_TITLE_H_HIGHLIGHT = 26;
const PLAN_GAP = 6;
const FREE_MIN = 22;
const DOT_SLOT_H = 14;
const DOT_TREE_GAP = 10;
const CARD_H = 54;
const CARD_SLOT_H = 60;
const CARD_TREE_GAP = 16;
const DRAG_SLOP = 4;
const RIGHT_PAN_SLOP = 3;
const REFRESH_MS = 30_000;
const VIRTUAL_KEY = "virtual";
const INITIAL_WING = { past: 45, future: 60 };
const WING_EXTEND_STEP = 60;
const WING_EDGE_MARGIN = 480;

type Props = {
  sessions: SessionInfo[];
  activeEntries: ActiveNodeEntry[];
  onOpenCanvas: (projectId: string, nodeId?: string | null) => void;
  onError: (message: string) => void;
  onToast: (message: string) => void;
};

type RowKey = string; // project id or VIRTUAL_KEY

type NodePlacement = {
  node: TimelineNode;
  x: number; // viewport plot X (center of dot/card)
  y: number; // relative to row top
  plan: Plan | null;
  w: number;
  h: number;
  isCard: boolean;
};

type PlanPlacement = {
  plan: Plan;
  start: string;
  end: string;
  left: number; // viewport plot X
  width: number;
  top: number; // relative to row top
  height: number;
  slot: number;
};

type RowLayout = {
  key: RowKey;
  row: ProjectRow | null;
  projectId: string | null;
  isHighlighted: boolean;
  top: number;
  height: number;
  planAreaHeight: number;
  freeAreaTop: number;
  plans: PlanPlacement[];
  nodes: NodePlacement[];
  plansById: Map<string, PlanPlacement>;
  nodesById: Map<string, NodePlacement>;
  reducedEdges: ReducedEdge[];
  forest: ForestInfo;
};

type UndoEntry = { label: string; run: () => Promise<void> };

type AxisMapper = {
  xOf: (day: string) => number;
  endXOf: (day: string) => number;
  centerXOf: (day: string) => number;
  widthOf: (from: string, to: string) => number;
  dayAt: (plotX: number, end?: boolean) => string;
  dayWidthOf: (day: string) => number;
};

function errorText(err: unknown): string {
  if (err instanceof ApiError) return err.detail ?? err.message;
  return String(err);
}

function moveInOrder(order: string[], id: string, direction: -1 | 1): string[] {
  const index = order.indexOf(id);
  if (index === -1) return order;
  const target = index + direction;
  if (target < 0 || target >= order.length) return order;
  const next = [...order];
  next.splice(index, 1);
  next.splice(target, 0, id);
  return next;
}

function fillPlanOrder(snapshot: TimelineSnapshot | null, projectKey: string, plans: Plan[]): string[] {
  const saved = snapshot?.meta?.[projectKey]?.plan_order?.ids ?? [];
  const known = new Set(plans.map((plan) => plan.id));
  const out = saved.filter((id) => known.has(id));
  const sorted = [...plans].sort((a, b) => a.date_start.localeCompare(b.date_start) || a.id.localeCompare(b.id));
  for (const plan of sorted) {
    if (!out.includes(plan.id)) out.push(plan.id);
  }
  return out;
}

function planTintStyle(hue: string | undefined, isVirtual: boolean, selected: boolean, dropTarget: boolean) {
  if (isVirtual) {
    return {
      background: "rgb(var(--surface-sunken) / 0.88)",
      borderColor: dropTarget || selected
        ? "rgb(var(--brand))"
        : "rgb(var(--border-strong) / 0.65)",
    };
  }
  const safeHue: ProjectHue = hue && isProjectHue(hue) ? hue : "azure";
  return {
    background: `rgb(var(--hue-${safeHue}-soft) / 0.82)`,
    borderColor: dropTarget || selected
      ? "rgb(var(--brand))"
      : `rgb(var(--hue-${safeHue}) / 0.34)`,
  };
}

export function TimelineView({ sessions, activeEntries, onOpenCanvas, onError, onToast }: Props) {
  /* ---- viewport measurements (always bound to the full outer pane) ---- */
  const viewportRef = useRef<HTMLDivElement | null>(null);
  const vScrollRef = useRef<HTMLDivElement | null>(null);
  const plotRef = useRef<HTMLDivElement | null>(null);
  const [viewportWidth, setViewportWidth] = useState(1200);
  const [viewportBodyHeight, setViewportBodyHeight] = useState(600);

  useEffect(() => {
    const vp = viewportRef.current;
    const vs = vScrollRef.current;
    if (!vp) return;
    const measure = () => {
      setViewportWidth(vp.clientWidth || 1200);
      if (vs) setViewportBodyHeight(vs.clientHeight || 600);
    };
    const observer = new ResizeObserver(measure);
    observer.observe(vp);
    if (vs) observer.observe(vs);
    measure();
    return () => observer.disconnect();
  }, []);

  const plotWidth = Math.max(viewportWidth - HEAD_WIDTH, 240);

  /* ---- infinite camera state ---- */
  // Overview camera: continuous days offset from `today` at OVERVIEW_ANCHOR_RATIO.
  const [windowDays, setWindowDays] = useState<number>(() => readWindow());
  const [panDays, setPanDays] = useState<number>(0);

  // Highlight (elastic) camera: track pixel offset + dynamically extending wings.
  const [highlighted, setHighlighted] = useState<string | null>(null);
  const [elasticPanX, setElasticPanX] = useState<number>(0);
  const [wingPadding, setWingPadding] = useState<{ past: number; future: number }>(INITIAL_WING);
  const [expandedBlocks, setExpandedBlocks] = useState<Set<string>>(() => new Set());
  const [panning, setPanning] = useState(false);

  /* ---- data & UI state ---- */
  const [snapshot, setSnapshot] = useState<TimelineSnapshot | null>(null);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [subject, setSubject] = useState<PanelSubject>(null);
  const [hoverNode, setHoverNode] = useState<{ projectId: string; nodeId: string } | null>(null);
  const [selectedPlanEdge, setSelectedPlanEdge] = useState<{ from: string; to: string } | null>(null);
  const [addOpen, setAddOpen] = useState(false);
  const [menu, setMenu] = useState<{ x: number; y: number; projectId: string } | null>(null);
  const [undoStack, setUndoStack] = useState<UndoEntry[]>([]);
  const [selection, setSelection] = useState<{ projectKey: string; from: string; to: string } | null>(null);
  const [draggingPlan, setDraggingPlan] = useState<{
    planId: string;
    projectKey: string;
    start: string;
    end: string;
    dy: number;
  } | null>(null);
  const [draggingNode, setDraggingNode] = useState<{
    projectId: string;
    nodeId: string;
    day: string;
    dy: number;
    targetPlanId: string | null;
    overFree: boolean;
    snapY: number | null;
    movingBlockIds: string[];
    isTreeMove: boolean;
  } | null>(null);
  const [linking, setLinking] = useState<{ fromPlanId: string; x1: number; y1: number; x2: number; y2: number } | null>(null);
  const linkingRef = useRef<{ fromPlanId: string; direction: "out" | "in" } | null>(null);
  const suppressPlanClickRef = useRef(false);
  const requestRef = useRef(0);

  const today = snapshot?.today ?? todayKey();
  const snapped = scaleOf(windowDays);

  /* ---- data fetching ---- */

  const load = useCallback(async (quiet = false) => {
    const id = ++requestRef.current;
    if (!quiet) setLoading(true);
    try {
      const next = await getTimeline();
      if (id === requestRef.current) setSnapshot(next);
    } catch (err) {
      if (id === requestRef.current && !quiet) onError(`时间线加载失败：${errorText(err)}`);
    } finally {
      if (id === requestRef.current) setLoading(false);
    }
  }, [onError]);

  useEffect(() => {
    void load();
  }, [load]);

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
  useEffect(() => writeWindow(windowDays), [windowDays]);

  const watch = snapshot?.watch ?? null;
  const rows = useMemo(() => snapshot?.rows ?? [], [snapshot]);
  const plans = snapshot?.plans ?? [];

  const plansByRow = useMemo(() => {
    const map = new Map<RowKey, Plan[]>();
    for (const plan of plans) {
      const key = plan.project_id ?? VIRTUAL_KEY;
      const list = map.get(key) ?? [];
      list.push(plan);
      map.set(key, list);
    }
    return map;
  }, [plans]);

  // Virtual global project sits cleanly at the top, followed by watched projects.
  const rowKeys = useMemo<RowKey[]>(() => [VIRTUAL_KEY, ...rows.map((row) => row.project_id)], [rows]);
  const highlightedRow = highlighted ? rows.find((row) => row.project_id === highlighted) ?? null : null;
  const isHighlight = highlightedRow !== null;

  /* ---- elastic track for highlight mode (strictly scoped to highlightedRow) ---- */

  const activeDays = useMemo(() => {
    const out = new Set<string>();
    if (!highlightedRow) return out;
    for (const node of highlightedRow.nodes) out.add(node.day);
    return out;
  }, [highlightedRow]);

  const elasticTrack = useMemo(() => {
    if (!highlightedRow) return null;
    const projectPlans = plansByRow.get(highlightedRow.project_id) ?? [];
    let contentMin = today;
    let contentMax = today;
    for (const day of activeDays) {
      if (day < contentMin) contentMin = day;
      if (day > contentMax) contentMax = day;
    }
    for (const plan of projectPlans) {
      if (plan.date_start < contentMin) contentMin = plan.date_start;
      if (plan.date_end > contentMax) contentMax = plan.date_end;
    }
    const trackStart = addDays(contentMin, -wingPadding.past);
    const trackEnd = addDays(contentMax, wingPadding.future);
    const allDays = daysBetween(trackStart, trackEnd);
    const covered = new Set<string>();
    for (const plan of projectPlans) {
      for (const day of allDays) {
        if (plan.date_start <= day && day <= plan.date_end) covered.add(day);
      }
    }
    const { segments, width } = elasticColumns(allDays, {
      active: activeDays,
      covered,
      today,
      expanded: expandedBlocks,
      available: plotWidth,
      collapseWings: false,
    });
    const daySegmentMap = new Map<string, Extract<Segment, { kind: "day" }>>();
    for (const seg of segments) {
      if (seg.kind === "day") daySegmentMap.set(seg.day, seg);
    }
    return {
      segments,
      width,
      daySegmentMap,
      contentMin,
      contentMax,
      trackStart,
      trackEnd,
    };
  }, [activeDays, expandedBlocks, highlightedRow, plansByRow, plotWidth, today, wingPadding]);

  /* Auto-extend elastic infinite wings whenever the user pans close to either edge. */
  useEffect(() => {
    if (!elasticTrack) return;
    if (elasticPanX < WING_EDGE_MARGIN) {
      setWingPadding((prev) => ({ ...prev, past: prev.past + WING_EXTEND_STEP }));
      setElasticPanX((prev) => prev + WING_EXTEND_STEP * WING_DAY_WIDTH);
    } else if (elasticPanX + plotWidth > elasticTrack.width - WING_EDGE_MARGIN) {
      setWingPadding((prev) => ({ ...prev, future: prev.future + WING_EXTEND_STEP }));
    }
  }, [elasticPanX, elasticTrack, plotWidth]);

  /* ---- unified coordinate mapper (Overview infinite linear vs Highlight infinite elastic) ---- */

  const overviewDayWidth = plotWidth / Math.max(windowDays, 1);

  const axis = useMemo<AxisMapper>(() => {
    if (elasticTrack) {
      const segs = elasticTrack.segments;
      return {
        xOf: (day) => xOfDay(segs, day) - elasticPanX,
        endXOf: (day) => endXOfDay(segs, day) - elasticPanX,
        centerXOf: (day) => centerXOfDay(segs, day) - elasticPanX,
        widthOf: (from, to) => spanWidth(segs, from, to),
        dayAt: (px, end = false) => dayAtX(segs, px + elasticPanX, end) ?? today,
        dayWidthOf: (day) => elasticTrack.daySegmentMap.get(day)?.width ?? WING_DAY_WIDTH,
      };
    }
    return {
      xOf: (day) => overviewDayX(day, today, panDays, overviewDayWidth, plotWidth),
      endXOf: (day) => overviewDayX(day, today, panDays, overviewDayWidth, plotWidth) + overviewDayWidth,
      centerXOf: (day) => overviewDayX(day, today, panDays, overviewDayWidth, plotWidth) + overviewDayWidth / 2,
      widthOf: (from, to) => Math.max((dayDiff(from, to) + 1) * overviewDayWidth, 4),
      dayAt: (px) => overviewDayAtX(px, today, panDays, overviewDayWidth, plotWidth),
      dayWidthOf: () => overviewDayWidth,
    };
  }, [elasticPanX, elasticTrack, overviewDayWidth, panDays, plotWidth, today]);

  /* Visible segments to render in axis header & vertical day dividers (virtualized!). */
  const visibleAxisSegments = useMemo<Segment[]>(() => {
    const margin = 160;
    if (elasticTrack) {
      return elasticTrack.segments
        .filter((seg) => seg.x + seg.width - elasticPanX >= -margin && seg.x - elasticPanX <= plotWidth + margin)
        .map((seg) => ({ ...seg, x: seg.x - elasticPanX }));
    }
    const { days } = overviewVisibleDays(today, panDays, overviewDayWidth, plotWidth, 4);
    return days.map((day) => ({
      kind: "day" as const,
      day,
      x: overviewDayX(day, today, panDays, overviewDayWidth, plotWidth),
      width: overviewDayWidth,
      wide: false,
    }));
  }, [elasticPanX, elasticTrack, overviewDayWidth, panDays, plotWidth, today]);

  const visibleStartDay = axis.dayAt(0);
  const visibleEndDay = axis.dayAt(plotWidth - 1, true);

  /* ---- enter / exit highlight project smoothly ---- */

  const focusHighlightCamera = useCallback((projectId: string) => {
    const targetRow = rows.find((item) => item.project_id === projectId);
    if (!targetRow) return;
    const projActive = new Set(targetRow.nodes.map((node) => node.day));
    const projPlans = plansByRow.get(projectId) ?? [];
    let contentMin = today;
    let contentMax = today;
    for (const d of projActive) {
      if (d < contentMin) contentMin = d;
      if (d > contentMax) contentMax = d;
    }
    for (const p of projPlans) {
      if (p.date_start < contentMin) contentMin = p.date_start;
      if (p.date_end > contentMax) contentMax = p.date_end;
    }
    const trackStart = addDays(contentMin, -INITIAL_WING.past);
    const trackEnd = addDays(contentMax, INITIAL_WING.future);
    const allDays = daysBetween(trackStart, trackEnd);
    const covered = new Set<string>();
    for (const p of projPlans) {
      for (const d of allDays) {
        if (p.date_start <= d && d <= p.date_end) covered.add(d);
      }
    }
    const { segments } = elasticColumns(allDays, {
      active: projActive,
      covered,
      today,
      expanded: new Set(),
      available: plotWidth,
      collapseWings: false,
    });
    const sortedActive = [...projActive].sort();
    const anchorDay = sortedActive.length > 0 ? sortedActive[sortedActive.length - 1] : today;
    const anchorRight = endXOfDay(segments, anchorDay);
    const minLeft = xOfDay(segments, contentMin);
    const span = anchorRight - minLeft;
    // If all content fits comfortably, keep the whole active history framed
    // with breathing room on the right for future planning; otherwise anchor
    // the latest active day at ~72% across the viewport.
    const nextPanX = span < plotWidth * 0.72
      ? minLeft - Math.max(48, (plotWidth * 0.72 - span) * 0.4)
      : anchorRight - plotWidth * 0.74;
    setWingPadding(INITIAL_WING);
    setExpandedBlocks(new Set());
    setElasticPanX(nextPanX);
  }, [plansByRow, plotWidth, rows, today]);

  const enterHighlight = useCallback((projectId: string) => {
    focusHighlightCamera(projectId);
    setHighlighted(projectId);
    setSubject({ kind: "project", projectId });
    setHoverNode(null);
  }, [focusHighlightCamera]);

  const exitHighlight = useCallback(() => {
    if (elasticTrack) {
      const anchorDay = dayAtX(elasticTrack.segments, elasticPanX + plotWidth * OVERVIEW_ANCHOR_RATIO) ?? today;
      setPanDays(dayDiff(today, anchorDay));
    }
    setHighlighted(null);
    setSubject(null);
  }, [elasticPanX, elasticTrack, plotWidth, today]);

  /* ---- mutations ---- */

  const mutate = useCallback(async (work: () => Promise<unknown>, failure: string) => {
    setBusy(true);
    try {
      await work();
      await load(true);
      return true;
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
        await load(true);
        onError("时间线在别处被修改过，已刷新到最新版本。");
      } else {
        onError(`${failure}：${errorText(err)}`);
      }
      return false;
    } finally {
      setBusy(false);
    }
  }, [load, onError]);

  const pushUndo = useCallback((label: string, run: () => Promise<void>) => {
    setUndoStack((stack) => [...stack.slice(-19), { label, run }]);
  }, []);

  const runUndo = useCallback(async () => {
    const last = undoStack[undoStack.length - 1];
    if (!last) return;
    setUndoStack((stack) => stack.slice(0, -1));
    const ok = await mutate(last.run, "撤销失败");
    if (ok) onToast(`已撤销：${last.label}`);
  }, [mutate, onToast, undoStack]);

  const saveWatch = useCallback(async (projects: string[], autoOrdered: boolean, hiddenLanes?: string[]) => {
    if (!watch) return;
    const ok = await mutate(
      () => putTimelineWatch(projects, autoOrdered, watch.revision, hiddenLanes ?? watch.hidden_lanes),
      "保存关注列表失败",
    );
    if (!ok) await load(true);
  }, [load, mutate, watch]);

  const addProject = (projectId: string) => {
    if (!watch || watch.projects.includes(projectId)) return;
    void saveWatch([...watch.projects, projectId], watch.auto_ordered);
  };
  const removeProject = (projectId: string) => {
    if (!watch) return;
    void saveWatch(watch.projects.filter((id) => id !== projectId), watch.auto_ordered);
  };
  const moveProject = (projectId: string, direction: -1 | 1) => {
    if (!watch) return;
    const next = moveInOrder(watch.projects, projectId, direction);
    if (next === watch.projects) return;
    void saveWatch(next, false);
  };
  const hideLane = (_projectId: string, planspaceId: string) => {
    if (!watch || watch.hidden_lanes.includes(planspaceId)) return;
    void saveWatch(watch.projects, watch.auto_ordered, [...watch.hidden_lanes, planspaceId]);
  };
  const showLane = (_projectId: string, planspaceId: string) => {
    if (!watch) return;
    void saveWatch(watch.projects, watch.auto_ordered, watch.hidden_lanes.filter((id) => id !== planspaceId));
  };

  const onUpdatePlan = useCallback(async (plan: Plan, fields: PlanFields): Promise<Plan | null> => {
    let saved: Plan | null = null;
    const ok = await mutate(async () => {
      saved = await updatePlan(plan, fields);
    }, "保存计划失败");
    return ok ? saved : null;
  }, [mutate]);

  const onDeletePlan = useCallback(async (plan: Plan) => {
    const ok = await mutate(() => deletePlan(plan.id), "删除计划失败");
    if (ok) setSubject((current) => (current?.kind === "plan" && current.planId === plan.id ? null : current));
  }, [mutate]);

  const onBindNodes = useCallback(async (plan: Plan, nodeIds: string[]) => {
    await mutate(() => bindPlanNodes(plan, nodeIds), "绑定节点失败");
  }, [mutate]);

  const onUnbindNodes = useCallback(async (plan: Plan, nodeIds: string[]) => {
    await mutate(() => unbindPlanNodes(plan, nodeIds), "解绑节点失败");
  }, [mutate]);

  const onSetUserPreview = useCallback(async (projectId: string, nodeId: string, text: string) => {
    await mutate(() => updateTimelineMeta(projectId, { user_previews: { [nodeId]: text } }), "保存预览失败");
  }, [mutate]);

  /* ---- keyboard shortcuts ---- */

  const goBack = useCallback(() => {
    setSubject((current) => {
      if (current?.kind === "node" && current.from) return current.from;
      if (current?.kind === "plan" && current.from) return current.from;
      if (highlighted) return { kind: "project", projectId: highlighted };
      return null;
    });
  }, [highlighted]);

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      const target = event.target as HTMLElement | null;
      if (target && target.closest("input, textarea, select, [contenteditable='true']")) return;
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "z" && !event.shiftKey) {
        if (undoStack.length > 0) {
          event.preventDefault();
          void runUndo();
        }
        return;
      }
      if (event.key === "Escape") {
        if (selectedPlanEdge) setSelectedPlanEdge(null);
        else if (menu) setMenu(null);
        else if (draggingPlan || draggingNode) return;
        else if (subject?.kind === "node" || (subject?.kind === "plan" && subject.from)) goBack();
        else if (highlighted) exitHighlight();
        else setSubject(null);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [draggingNode, draggingPlan, exitHighlight, goBack, highlighted, menu, runUndo, selectedPlanEdge, subject, undoStack.length]);

  /* ---- native wheel listener: infinite horizontal pan + cursor-anchored zoom ---- */

  const wheelStateRef = useRef({
    isHighlight,
    windowDays,
    overviewDayWidth,
    plotWidth,
  });
  wheelStateRef.current = { isHighlight, windowDays, overviewDayWidth, plotWidth };

  useEffect(() => {
    const element = viewportRef.current;
    if (!element) return;
    const onWheel = (event: WheelEvent) => {
      const state = wheelStateRef.current;
      // Pinch / Ctrl+wheel: zoom around cursor X in Overview mode.
      if (event.ctrlKey || event.metaKey) {
        event.preventDefault();
        if (state.isHighlight) return;
        const plotEl = plotRef.current;
        const cursorX = plotEl
          ? Math.max(0, Math.min(state.plotWidth, event.clientX - plotEl.getBoundingClientRect().left))
          : state.plotWidth * OVERVIEW_ANCHOR_RATIO;
        const factor = Math.exp(event.deltaY * 0.0025);
        const nextDays = Math.max(MIN_WINDOW, Math.min(MAX_WINDOW, state.windowDays * factor));
        const nextDayWidth = state.plotWidth / nextDays;
        setPanDays((prev) => zoomOverviewAroundX(prev, state.overviewDayWidth, nextDayWidth, cursorX, state.plotWidth));
        setWindowDays(nextDays);
        return;
      }
      // Trackpad horizontal scroll or Shift+wheel -> infinite horizontal map pan.
      const horizontalDelta = event.shiftKey && Math.abs(event.deltaY) > Math.abs(event.deltaX)
        ? event.deltaY
        : Math.abs(event.deltaX) > Math.abs(event.deltaY) && Math.abs(event.deltaX) > 0
          ? event.deltaX
          : 0;
      if (horizontalDelta !== 0) {
        event.preventDefault();
        if (state.isHighlight) {
          setElasticPanX((prev) => prev + horizontalDelta);
        } else {
          setPanDays((prev) => prev + horizontalDelta / Math.max(state.overviewDayWidth, 1));
        }
      }
    };
    element.addEventListener("wheel", onWheel, { passive: false });
    return () => element.removeEventListener("wheel", onWheel);
  }, []);

  /* ---- right-button 2D infinite map panning (matches canvas rightDragPan) ---- */

  const onViewportPointerDownCapture = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (event.button !== 2) return;
    const target = event.target as HTMLElement;
    if (target.closest("[data-row-head], input, textarea, select, [contenteditable='true']")) return;
    const originX = event.clientX;
    const originY = event.clientY;
    let lastX = originX;
    const scrollTop0 = vScrollRef.current?.scrollTop ?? 0;
    let didPan = false;
    const modeHighlight = isHighlight;
    const dayW = Math.max(overviewDayWidth, 1);

    const move = (moveEvent: PointerEvent) => {
      const totalDx = moveEvent.clientX - originX;
      const totalDy = moveEvent.clientY - originY;
      if (!didPan && Math.hypot(totalDx, totalDy) < RIGHT_PAN_SLOP) return;
      if (!didPan) {
        didPan = true;
        setPanning(true);
        setSelectedPlanEdge(null);
      }
      const stepX = moveEvent.clientX - lastX;
      lastX = moveEvent.clientX;
      if (stepX !== 0) {
        if (modeHighlight) {
          setElasticPanX((prev) => prev - stepX);
        } else {
          setPanDays((prev) => prev - stepX / dayW);
        }
      }
      if (vScrollRef.current) {
        vScrollRef.current.scrollTop = scrollTop0 - totalDy;
      }
    };
    const up = () => {
      window.removeEventListener("pointermove", move);
      window.removeEventListener("pointerup", up);
      if (didPan) setPanning(false);
    };
    window.addEventListener("pointermove", move);
    window.addEventListener("pointerup", up);
  };

  /* ---- transitive reduction + forest components per project (cached independently of camera pan!) ---- */

  const reducedEdgesByProject = useMemo(() => {
    const map = new Map<string, ReducedEdge[]>();
    for (const row of rows) {
      map.set(row.project_id, transitiveReduceNodeEdges(row.nodes));
    }
    return map;
  }, [rows]);

  const forestByProject = useMemo(() => {
    const map = new Map<string, ForestInfo>();
    for (const row of rows) {
      const reduced = reducedEdgesByProject.get(row.project_id) ?? [];
      map.set(row.project_id, computeForestComponents(row.nodes, reduced));
    }
    return map;
  }, [reducedEdgesByProject, rows]);

  /* ---- row layouts (only the highlighted project expands to cards!) ---- */

  const rowLayouts = useMemo<RowLayout[]>(() => {
    const out: RowLayout[] = [];
    let yCursor = 0;

    for (const key of rowKeys) {
      const row = key === VIRTUAL_KEY ? null : rows.find((item) => item.project_id === key) ?? null;
      const projectId = row ? row.project_id : null;
      const projectKey = projectId ?? VIRTUAL_KEY;
      const rowIsHighlighted = projectId !== null && projectId === highlighted;
      const rowSlotH = rowIsHighlighted ? CARD_SLOT_H : DOT_SLOT_H;
      const rowTreeGap = rowIsHighlighted ? CARD_TREE_GAP : DOT_TREE_GAP;
      const rowPlanTitleH = rowIsHighlighted ? PLAN_TITLE_H_HIGHLIGHT : PLAN_TITLE_H;

      const rowPlansRaw = plansByRow.get(key) ?? [];
      const rowPlans = rowPlansRaw.map((plan) => {
        if (draggingPlan && draggingPlan.planId === plan.id) {
          return { ...plan, date_start: draggingPlan.start, date_end: draggingPlan.end };
        }
        return plan;
      });
      const order = fillPlanOrder(snapshot, projectKey, rowPlans);
      const { slotOf, slotCount } = assignPlanSlots(rowPlans, order);

      const nodes = row?.nodes ?? [];
      const nodeById = new Map(nodes.map((node) => [node.id, node]));
      const reducedEdges = projectId ? (reducedEdgesByProject.get(projectId) ?? []) : [];
      const forest: ForestInfo = (projectId ? forestByProject.get(projectId) : undefined)
        ?? { componentOf: new Map(), componentRank: new Map() };

      const boundOwner = new Map<string, Plan>();
      for (const plan of rowPlans) {
        for (const nodeId of plan.node_ids) boundOwner.set(nodeId, plan);
      }

      // Under the forest non-interleaving invariant, a container on one day
      // with N nodes spanning C distinct connected components ALWAYS has
      // height N * rowSlotH + (C - 1) * rowTreeGap regardless of tree order.
      const dayStackHeightFor = (list: TimelineNode[]): number => {
        if (list.length === 0) return 0;
        const comps = new Set<string>();
        for (const item of list) comps.add(forest.componentOf.get(item.id) ?? item.id);
        return list.length * rowSlotH + Math.max(0, comps.size - 1) * rowTreeGap;
      };

      const planContentHeights = new Map<string, number>();
      for (const plan of rowPlans) {
        let maxStack = 0;
        const perDay = new Map<string, TimelineNode[]>();
        for (const nodeId of plan.node_ids) {
          const node = nodeById.get(nodeId);
          if (!node) continue;
          if (node.day < plan.date_start || node.day > plan.date_end) continue;
          const list = perDay.get(node.day) ?? [];
          list.push(node);
          perDay.set(node.day, list);
        }
        for (const list of perDay.values()) {
          maxStack = Math.max(maxStack, dayStackHeightFor(list));
        }
        planContentHeights.set(plan.id, maxStack);
      }

      const slotHeights: number[] = Array.from({ length: slotCount }, () => rowPlanTitleH + 8);
      for (const plan of rowPlans) {
        const slot = slotOf.get(plan.id) ?? 0;
        const stackH = planContentHeights.get(plan.id) ?? 0;
        const h = rowPlanTitleH + (stackH > 0 ? stackH + 10 : 8);
        if (h > slotHeights[slot]) slotHeights[slot] = h;
      }

      const slotTop: number[] = [];
      let acc = ROW_PAD;
      for (const h of slotHeights) {
        slotTop.push(acc);
        acc += h + PLAN_GAP;
      }
      const planAreaHeight = slotCount > 0 ? acc - ROW_PAD : 0;

      const freeByDay = new Map<string, TimelineNode[]>();
      for (const node of nodes) {
        if (boundOwner.has(node.id)) continue;
        const list = freeByDay.get(node.day) ?? [];
        list.push(node);
        freeByDay.set(node.day, list);
      }
      let maxFreeStack = 0;
      for (const list of freeByDay.values()) {
        maxFreeStack = Math.max(maxFreeStack, dayStackHeightFor(list));
      }

      const freeAreaTop = ROW_PAD + planAreaHeight;
      const isVirtual = projectId === null;
      const freeAreaHeight = isVirtual
        ? (slotCount === 0 ? 24 : 4)
        : Math.max(FREE_MIN, maxFreeStack > 0 ? maxFreeStack + 10 : FREE_MIN);
      const height = Math.max(isVirtual ? 42 : 52, freeAreaTop + freeAreaHeight + ROW_PAD);

      const planPlacements: PlanPlacement[] = rowPlans.map((plan) => {
        const left = axis.xOf(plan.date_start) + 2;
        const width = Math.max(axis.widthOf(plan.date_start, plan.date_end) - 4, 20);
        const slot = slotOf.get(plan.id) ?? 0;
        const stackH = planContentHeights.get(plan.id) ?? 0;
        return {
          plan,
          start: plan.date_start,
          end: plan.date_end,
          left,
          width,
          top: slotTop[slot] ?? ROW_PAD,
          height: rowPlanTitleH + (stackH > 0 ? stackH + 10 : 8),
          slot,
        };
      });
      const plansById = new Map(planPlacements.map((item) => [item.plan.id, item]));

      // Sweep days chronologically so each day's default ordering groups nodes
      // by forest connected component, keeps each tree contiguous with
      // topological order + upstream Y barycenter, and adds `rowTreeGap`
      // between distinct components.
      const savedOrder = snapshot?.meta?.[projectKey]?.node_order ?? {};
      const placedY = new Map<string, number>();
      const placements: NodePlacement[] = [];
      const sortedDays = [...new Set(nodes.map((node) => node.day))].sort();

      for (const day of sortedDays) {
        const dayNodes = nodes.filter((node) => node.day === day);
        const daySet = new Set(dayNodes.map((node) => node.id));
        const sameDayEdges = reducedEdges.filter((edge) => daySet.has(edge.from) && daySet.has(edge.to));
        const incomingEdges = reducedEdges.filter((edge) => daySet.has(edge.to) && placedY.has(edge.from));
        const yWeights = neighborBarycenters(incomingEdges, placedY);
        const x = axis.centerXOf(day);
        const colW = axis.dayWidthOf(day);
        const cardW = rowIsHighlighted ? Math.max(colW - 18, 120) : 8;
        const nodeH = rowIsHighlighted ? CARD_H : 8;
        const saved = savedOrder[day]?.ids;

        for (const plan of rowPlans) {
          const bound = dayNodes.filter((node) => boundOwner.get(node.id)?.id === plan.id);
          if (bound.length === 0) continue;
          const ordered = orderContainerDayNodes(
            bound.map((node) => node.id),
            saved,
            forest,
            yWeights,
            sameDayEdges,
          );
          const placement = plansById.get(plan.id);
          if (!placement) continue;
          const stack = layoutDayStack(ordered, forest.componentOf, rowSlotH, rowTreeGap);
          ordered.forEach((nodeId, index) => {
            const node = nodeById.get(nodeId);
            if (!node) return;
            const y = placement.top + rowPlanTitleH + 5 + stack.centers[index];
            placements.push({ node, x, y, plan, w: cardW, h: nodeH, isCard: rowIsHighlighted });
            placedY.set(node.id, y);
          });
        }

        const free = dayNodes.filter((node) => !boundOwner.has(node.id));
        if (free.length > 0) {
          const ordered = orderContainerDayNodes(
            free.map((node) => node.id),
            saved,
            forest,
            yWeights,
            sameDayEdges,
          );
          const stack = layoutDayStack(ordered, forest.componentOf, rowSlotH, rowTreeGap);
          ordered.forEach((nodeId, index) => {
            const node = nodeById.get(nodeId);
            if (!node) return;
            const y = freeAreaTop + 5 + stack.centers[index];
            placements.push({ node, x, y, plan: null, w: cardW, h: nodeH, isCard: rowIsHighlighted });
            placedY.set(node.id, y);
          });
        }
      }

      const nodesById = new Map(placements.map((item) => [item.node.id, item]));
      out.push({
        key,
        row,
        projectId,
        isHighlighted: rowIsHighlighted,
        top: yCursor,
        height,
        planAreaHeight,
        freeAreaTop,
        plans: planPlacements,
        nodes: placements,
        plansById,
        nodesById,
        reducedEdges,
        forest,
      });
      yCursor += height;
    }
    return out;
  }, [axis, draggingPlan, forestByProject, highlighted, plansByRow, reducedEdgesByProject, rowKeys, rows, snapshot]);

  const totalHeight = rowLayouts.reduce((sum, layout) => sum + layout.height, 0);
  const canvasHeight = Math.max(totalHeight, viewportBodyHeight);
  const layoutByKey = useMemo(() => new Map(rowLayouts.map((layout) => [layout.key, layout])), [rowLayouts]);

  const nodePlacements = useMemo(() => {
    const map = new Map<string, {
      projectId: string;
      node: TimelineNode;
      x: number;
      y: number;
      w: number;
      h: number;
      isCard: boolean;
      plan: Plan | null;
    }>();
    for (const layout of rowLayouts) {
      if (!layout.projectId) continue;
      for (const item of layout.nodes) {
        map.set(`${layout.projectId}:${item.node.id}`, {
          projectId: layout.projectId,
          node: item.node,
          x: item.x,
          y: layout.top + item.y,
          w: item.w,
          h: item.h,
          isCard: item.isCard,
          plan: item.plan,
        });
      }
    }
    return map;
  }, [rowLayouts]);

  /* ---- hover / active causal chain (identical reachability on reduced graph) ---- */

  const activeFocusNode = hoverNode
    ?? (subject?.kind === "node" ? { projectId: subject.projectId, nodeId: subject.nodeId } : null);

  const chain = useMemo(() => {
    if (!activeFocusNode) return null;
    const edges = reducedEdgesByProject.get(activeFocusNode.projectId);
    if (!edges) return null;
    const { related } = causalChain(edges, activeFocusNode.nodeId);
    return {
      projectId: activeFocusNode.projectId,
      focus: activeFocusNode.nodeId,
      related,
    };
  }, [activeFocusNode, reducedEdgesByProject]);

  /* ---- plan actions ---- */

  const createPlanOnRange = async (projectId: string | null, from: string, to: string) => {
    const [lo, hi] = from <= to ? [from, to] : [to, from];
    let created: Plan | null = null;
    const ok = await mutate(async () => {
      created = await createPlan({
        project_id: projectId,
        title: "新计划",
        date_start: lo,
        date_end: hi,
      });
    }, "创建计划失败");
    if (ok && created) {
      setSubject({ kind: "plan", planId: (created as Plan).id });
    }
    return ok;
  };

  const commitPlanDrag = async (
    plan: Plan,
    row: ProjectRow | null,
    original: { date_start: string; date_end: string; node_ids: string[]; plan_order: string[] },
    nextStart: string,
    nextEnd: string,
    verticalOrder: string[] | null,
    projectKey: string,
  ) => {
    if (nextStart === original.date_start && nextEnd === original.date_end && !verticalOrder) return;
    const dayOf = new Map((row?.nodes ?? []).map((node) => [node.id, node.day]));
    const kept = plan.node_ids.filter((id) => {
      const day = dayOf.get(id);
      return day === undefined ? true : day >= nextStart && day <= nextEnd;
    });
    const removed = plan.node_ids.filter((id) => !kept.includes(id));
    const label = nextStart === original.date_start && nextEnd === original.date_end ? "调整计划顺序" : "移动计划";
    const ok = await mutate(async () => {
      if (nextStart !== original.date_start || nextEnd !== original.date_end || removed.length > 0) {
        await updatePlan(plan, { date_start: nextStart, date_end: nextEnd, node_ids: kept });
      }
      if (verticalOrder) {
        await updateTimelineMeta(projectKey, { plan_order: verticalOrder });
      }
    }, "移动计划失败");
    if (ok) {
      pushUndo(label, async () => {
        const fresh = await getTimeline();
        const latest = fresh.plans.find((item) => item.id === plan.id);
        if (latest) {
          await updatePlan(latest, {
            date_start: original.date_start,
            date_end: original.date_end,
            node_ids: original.node_ids,
          });
        }
        if (verticalOrder) {
          await updateTimelineMeta(projectKey, { plan_order: original.plan_order });
        }
      });
      if (removed.length > 0) onToast(`计划已移动，${removed.length} 个越界节点已自动解绑`);
    }
  };

  /* ---- pointer coordinate helpers (bug-free, no double scroll offsets!) ---- */

  const plotXOf = (clientX: number): number => {
    const plot = plotRef.current;
    if (!plot) return 0;
    return clientX - plot.getBoundingClientRect().left;
  };

  const canvasYOf = (clientY: number): number => {
    const plot = plotRef.current;
    if (!plot) return 0;
    return clientY - plot.getBoundingClientRect().top;
  };

  /* ---- plan drag (horizontal move, edge resize, vertical reorder) ---- */

  const beginPlanDrag = (
    event: ReactPointerEvent<HTMLDivElement>,
    layout: RowLayout,
    placement: PlanPlacement,
    mode: "move" | "start" | "end",
  ) => {
    if (event.button !== 0) return;
    event.stopPropagation();
    event.preventDefault();
    const plan = placement.plan;
    const originX = event.clientX;
    const originY = event.clientY;
    const grabDay = axis.dayAt(plotXOf(event.clientX));
    const currentOrder = fillPlanOrder(snapshot, layout.key, plansByRow.get(layout.key) ?? []);
    const original = {
      date_start: plan.date_start,
      date_end: plan.date_end,
      node_ids: [...plan.node_ids],
      plan_order: currentOrder,
    };
    const linearDayW = !isHighlight ? overviewDayWidth : 0;
    let moved = false;
    let nextStart = plan.date_start;
    let nextEnd = plan.date_end;
    let nextDy = 0;

    const move = (moveEvent: PointerEvent) => {
      const dx = moveEvent.clientX - originX;
      const dy = moveEvent.clientY - originY;
      if (!moved && Math.abs(dx) < DRAG_SLOP && Math.abs(dy) < DRAG_SLOP) return;
      moved = true;
      if (mode === "move") {
        const delta = linearDayW > 0
          ? Math.round(dx / linearDayW)
          : dayDiff(grabDay, axis.dayAt(plotXOf(moveEvent.clientX)));
        nextStart = addDays(original.date_start, delta);
        nextEnd = addDays(original.date_end, delta);
        nextDy = dy;
      } else if (mode === "start") {
        const currentDay = axis.dayAt(plotXOf(moveEvent.clientX));
        nextStart = currentDay > original.date_end ? original.date_end : currentDay;
        nextEnd = original.date_end;
      } else {
        const currentDay = axis.dayAt(plotXOf(moveEvent.clientX), true);
        nextStart = original.date_start;
        nextEnd = currentDay < original.date_start ? original.date_start : currentDay;
      }
      setDraggingPlan({ planId: plan.id, projectKey: layout.key, start: nextStart, end: nextEnd, dy: nextDy });
    };

    const up = () => {
      window.removeEventListener("pointermove", move);
      window.removeEventListener("pointerup", up);
      window.getSelection()?.removeAllRanges();
      setDraggingPlan(null);
      if (!moved) return;
      suppressPlanClickRef.current = true;
      window.setTimeout(() => {
        suppressPlanClickRef.current = false;
      }, 0);
      let verticalOrder: string[] | null = null;
      if (mode === "move" && Math.abs(nextDy) > 18) {
        const rowPlans = plansByRow.get(layout.key) ?? [];
        const direction: -1 | 1 = nextDy > 0 ? 1 : -1;
        const overlapping = rowPlans
          .filter((other) => other.id !== plan.id && other.date_start <= nextEnd && nextStart <= other.date_end)
          .sort((a, b) => currentOrder.indexOf(a.id) - currentOrder.indexOf(b.id));
        if (overlapping.length > 0) {
          const idx = currentOrder.indexOf(plan.id);
          const swapTarget = direction > 0
            ? overlapping.find((other) => currentOrder.indexOf(other.id) > idx)
            : [...overlapping].reverse().find((other) => currentOrder.indexOf(other.id) < idx);
          if (swapTarget) {
            const next = [...currentOrder];
            const targetIdx = next.indexOf(swapTarget.id);
            next.splice(idx, 1);
            next.splice(targetIdx, 0, plan.id);
            verticalOrder = next;
          }
        }
      }
      void commitPlanDrag(plan, layout.row, original, nextStart, nextEnd, verticalOrder, layout.key);
    };
    window.addEventListener("pointermove", move);
    window.addEventListener("pointerup", up);
  };

  /* ---- vertical-only node drag (bind / unbind + same-day Y reorder) ---- */

  const resolveNodeDropTarget = (layout: RowLayout, nodeDay: string, pointerRowY: number) => {
    for (const placement of layout.plans) {
      if (
        nodeDay >= placement.start
        && nodeDay <= placement.end
        && pointerRowY >= placement.top - 4
        && pointerRowY <= placement.top + placement.height + 4
      ) {
        return { targetPlan: placement.plan, overFree: false };
      }
    }
    return { targetPlan: null, overFree: pointerRowY >= layout.freeAreaTop - 6 || layout.plans.length === 0 };
  };

  const beginNodeDrag = (event: ReactPointerEvent<HTMLDivElement>, projectId: string, node: TimelineNode) => {
    if (event.button !== 0) return;
    event.stopPropagation();
    const layout = layoutByKey.get(projectId);
    if (!layout) return;
    const currentPlan = (plansByRow.get(projectId) ?? []).find((plan) => plan.node_ids.includes(node.id)) ?? null;
    const originY = event.clientY;
    let moved = false;
    let dy = 0;
    const edgePad = layout.isHighlighted ? CARD_H / 2 + 4 : 9;

    const move = (moveEvent: PointerEvent) => {
      dy = moveEvent.clientY - originY;
      if (!moved && Math.abs(dy) < DRAG_SLOP) return;
      moved = true;
      const pointerRowY = canvasYOf(moveEvent.clientY) - layout.top;
      const { targetPlan, overFree } = resolveNodeDropTarget(layout, node.day, pointerRowY);
      const destinationPlan = targetPlan ?? (overFree ? null : currentPlan);
      const containerNodes = layout.nodes
        .filter((item) =>
          item.node.day === node.day
          && (destinationPlan ? item.plan?.id === destinationPlan.id : item.plan === null),
        )
        .map((item) => ({ id: item.node.id, y: item.y }));
      const drop = computeNonInterleavingDrop(
        node.id,
        containerNodes,
        layout.forest.componentOf,
        pointerRowY,
        edgePad,
      );
      setDraggingNode({
        projectId,
        nodeId: node.id,
        day: node.day,
        dy,
        targetPlanId: targetPlan?.id ?? null,
        overFree,
        snapY: containerNodes.length > 0 ? drop.snapY : null,
        movingBlockIds: drop.movingBlockIds,
        isTreeMove: drop.isTreeMove,
      });
    };

    const up = (upEvent: PointerEvent) => {
      window.removeEventListener("pointermove", move);
      window.removeEventListener("pointerup", up);
      window.getSelection()?.removeAllRanges();
      setDraggingNode(null);
      if (!moved) {
        if (highlighted === projectId) {
          setSubject({ kind: "node", projectId, nodeId: node.id, from: { kind: "project", projectId } });
        }
        return;
      }
      void commitNodeDrop(projectId, node, upEvent.clientY);
    };
    window.addEventListener("pointermove", move);
    window.addEventListener("pointerup", up);
  };

  const commitNodeDrop = async (projectId: string, node: TimelineNode, clientY: number) => {
    const layout = layoutByKey.get(projectId);
    if (!layout || !layout.row) return;
    const pointerRowY = canvasYOf(clientY) - layout.top;
    const { targetPlan, overFree } = resolveNodeDropTarget(layout, node.day, pointerRowY);
    const currentPlan = (plansByRow.get(projectId) ?? []).find((plan) => plan.node_ids.includes(node.id)) ?? null;
    const destinationPlan = targetPlan ?? (overFree ? null : currentPlan);

    const containerNodes = layout.nodes
      .filter((item) =>
        item.node.day === node.day
        && (destinationPlan ? item.plan?.id === destinationPlan.id : item.plan === null),
      )
      .map((item) => ({ id: item.node.id, y: item.y }));

    const drop = computeNonInterleavingDrop(
      node.id,
      containerNodes,
      layout.forest.componentOf,
      pointerRowY,
      layout.isHighlighted ? CARD_H / 2 + 4 : 9,
    );

    // Rebuild the day's full node_order by splicing the updated destination
    // container in place while keeping every other container's relative order.
    const destSet = new Set(drop.nextIds);
    const orderedContainers: Array<{ planId: string | null; ids: string[] }> = [];
    const sortedPlans = [...layout.plans].sort((a, b) => a.top - b.top);
    for (const p of sortedPlans) {
      const ids = layout.nodes
        .filter((item) => item.node.day === node.day && item.plan?.id === p.plan.id)
        .sort((a, b) => a.y - b.y)
        .map((item) => item.node.id);
      orderedContainers.push({ planId: p.plan.id, ids });
    }
    const freeIds = layout.nodes
      .filter((item) => item.node.day === node.day && item.plan === null)
      .sort((a, b) => a.y - b.y)
      .map((item) => item.node.id);
    orderedContainers.push({ planId: null, ids: freeIds });

    const newOrder: string[] = [];
    for (const bucket of orderedContainers) {
      const isDest = bucket.planId === (destinationPlan?.id ?? null);
      if (isDest) {
        newOrder.push(...drop.nextIds);
      } else {
        for (const id of bucket.ids) {
          if (!destSet.has(id) && id !== node.id) newOrder.push(id);
        }
      }
    }
    const currentOrder = layout.nodes
      .filter((item) => item.node.day === node.day)
      .sort((a, b) => a.y - b.y)
      .map((item) => item.node.id);
    const reordered = newOrder.join("|") !== currentOrder.join("|");

    const needsBind = destinationPlan !== null && destinationPlan.id !== currentPlan?.id;
    const needsUnbind = destinationPlan === null && currentPlan !== null;
    if (!needsBind && !needsUnbind && !reordered) return;

    const ok = await mutate(async () => {
      if (needsBind && destinationPlan) await bindPlanNodes(destinationPlan, [node.id]);
      else if (needsUnbind && currentPlan) await unbindPlanNodes(currentPlan, [node.id]);
      if (reordered) await updateTimelineMeta(projectId, { node_order: { [node.day]: newOrder } });
    }, "移动节点失败");
    if (ok) {
      const label = needsUnbind
        ? "解绑节点"
        : needsBind
          ? "绑定节点"
          : drop.isTreeMove
            ? "调整树顺序"
            : "调整节点顺序";
      const beforePlanId = currentPlan?.id ?? null;
      const afterPlanId = destinationPlan?.id ?? null;
      pushUndo(label, async () => {
        const fresh = await getTimeline();
        const findPlan = (id: string | null) => fresh.plans.find((plan) => plan.id === id) ?? null;
        if (afterPlanId && afterPlanId !== beforePlanId) {
          const after = findPlan(afterPlanId);
          if (after) await unbindPlanNodes(after, [node.id]);
        }
        if (beforePlanId && beforePlanId !== afterPlanId) {
          const before = findPlan(beforePlanId);
          if (before) await bindPlanNodes(before, [node.id]);
        }
        if (reordered) {
          await updateTimelineMeta(projectId, { node_order: { [node.day]: currentOrder } });
        }
      });
    }
  };

  /* ---- plan-to-plan dependency linking (right port = outgoing A -> B) ---- */

  const reachesPlan = (all: Plan[], from: string, target: string): boolean => {
    const byId = new Map(all.map((plan) => [plan.id, plan]));
    const stack = [from];
    const seen = new Set<string>();
    while (stack.length > 0) {
      const current = stack.pop()!;
      if (current === target) return true;
      if (seen.has(current)) continue;
      seen.add(current);
      const plan = byId.get(current);
      if (!plan) continue;
      for (const dep of plan.depends_on) stack.push(dep);
    }
    return false;
  };

  const beginPortLink = (event: ReactPointerEvent<HTMLDivElement>, planId: string, direction: "out" | "in") => {
    if (event.button !== 0) return;
    event.stopPropagation();
    event.preventDefault();
    linkingRef.current = { fromPlanId: planId, direction };
    const origin = { x: event.clientX, y: event.clientY };
    setLinking({ fromPlanId: planId, x1: origin.x, y1: origin.y, x2: origin.x, y2: origin.y });

    const move = (moveEvent: PointerEvent) => {
      setLinking({ fromPlanId: planId, x1: origin.x, y1: origin.y, x2: moveEvent.clientX, y2: moveEvent.clientY });
    };
    const up = (upEvent: PointerEvent) => {
      window.removeEventListener("pointermove", move);
      window.removeEventListener("pointerup", up);
      setLinking(null);
      const source = linkingRef.current;
      linkingRef.current = null;
      if (!source) return;
      const element = document.elementFromPoint(upEvent.clientX, upEvent.clientY);
      const targetId = (element?.closest("[data-plan-id]") as HTMLElement | null)?.getAttribute("data-plan-id");
      if (!targetId || targetId === source.fromPlanId) return;
      const all = snapshot?.plans ?? [];
      const dragged = all.find((plan) => plan.id === source.fromPlanId);
      const dropped = all.find((plan) => plan.id === targetId);
      if (!dragged || !dropped) return;
      // Right ("out") port from A to B => A -> B (B depends on A).
      // Left ("in") port from B to A => A -> B (B depends on A).
      const prerequisite = source.direction === "out" ? dragged : dropped;
      const dependent = source.direction === "out" ? dropped : dragged;
      if (dependent.depends_on.includes(prerequisite.id)) return;
      if (reachesPlan(all, prerequisite.id, dependent.id)) {
        onError("这条依赖会形成环，未连接。");
        return;
      }
      void mutate(() => updatePlan(dependent, { depends_on: [...dependent.depends_on, prerequisite.id] }), "连接计划失败");
    };
    window.addEventListener("pointermove", move);
    window.addEventListener("pointerup", up);
  };

  /* ---- drag-select empty days to create a Plan ---- */

  const beginSelection = (event: ReactPointerEvent<HTMLDivElement>, layout: RowLayout) => {
    if (event.button !== 0) return;
    const target = event.target as HTMLElement;
    if (target.closest("[data-plan-id], [data-node-handle], [data-plan-port], [data-resize-handle], [data-edge]")) return;
    const originDay = axis.dayAt(plotXOf(event.clientX));
    const originX = event.clientX;
    let moved = false;
    let span: { from: string; to: string } | null = null;

    const move = (moveEvent: PointerEvent) => {
      if (!moved && Math.abs(moveEvent.clientX - originX) < DRAG_SLOP) return;
      moved = true;
      const current = axis.dayAt(plotXOf(moveEvent.clientX));
      span = originDay <= current ? { from: originDay, to: current } : { from: current, to: originDay };
      setSelection({ projectKey: layout.key, from: span.from, to: span.to });
    };
    const up = () => {
      window.removeEventListener("pointermove", move);
      window.removeEventListener("pointerup", up);
      setSelection(null);
      if (moved && span) {
        void createPlanOnRange(layout.projectId, span.from, span.to);
      } else {
        setSelectedPlanEdge(null);
        if (subject && subject.kind !== "project") {
          setSubject(highlighted ? { kind: "project", projectId: highlighted } : null);
        } else if (!highlighted) {
          setSubject(null);
        }
      }
    };
    window.addEventListener("pointermove", move);
    window.addEventListener("pointerup", up);
  };

  /* ---- SVG edges (plot-local coordinates 0 .. plotWidth) ---- */

  const planEdgePaths = useMemo(() => {
    const out: Array<{
      from: string;
      to: string;
      fromProject: string | null;
      toProject: string | null;
      path: string;
      midX: number;
      midY: number;
    }> = [];
    for (const targetPlan of plans) {
      for (const depId of targetPlan.depends_on) {
        const sourcePlan = plans.find((plan) => plan.id === depId);
        if (!sourcePlan) continue;
        const sourceLayout = layoutByKey.get(sourcePlan.project_id ?? VIRTUAL_KEY);
        const targetLayout = layoutByKey.get(targetPlan.project_id ?? VIRTUAL_KEY);
        const sourcePlacement = sourceLayout?.plansById.get(sourcePlan.id);
        const targetPlacement = targetLayout?.plansById.get(targetPlan.id);
        if (!sourceLayout || !targetLayout || !sourcePlacement || !targetPlacement) continue;
        const sourceTitleH = sourceLayout.isHighlighted ? PLAN_TITLE_H_HIGHLIGHT : PLAN_TITLE_H;
        const targetTitleH = targetLayout.isHighlighted ? PLAN_TITLE_H_HIGHLIGHT : PLAN_TITLE_H;
        const x1 = sourcePlacement.left + sourcePlacement.width;
        const y1 = sourceLayout.top + sourcePlacement.top + sourceTitleH / 2;
        const x2 = targetPlacement.left;
        const y2 = targetLayout.top + targetPlacement.top + targetTitleH / 2;
        // Skip edges completely outside the horizontal viewport.
        if (Math.max(x1, x2) < -240 || Math.min(x1, x2) > plotWidth + 240) continue;
        const { path, midX, midY } = buildPlanEdgePath(x1, y1, x2, y2);
        out.push({
          from: sourcePlan.id,
          to: targetPlan.id,
          fromProject: sourcePlan.project_id,
          toProject: targetPlan.project_id,
          path,
          midX,
          midY,
        });
      }
    }
    return out;
  }, [layoutByKey, plans, plotWidth]);

  const nodeEdgePaths = useMemo(() => {
    const out: Array<{
      projectId: string;
      from: string;
      to: string;
      key: string;
      path: string;
      kind: "dep" | "resume";
      inHighlightRow: boolean;
    }> = [];
    for (const layout of rowLayouts) {
      if (!layout.projectId) continue;
      // Group same-day node Ys so we know if a vertical same-day arrow is
      // obstructed by an intermediate node.
      const ysByDay = new Map<string, number[]>();
      for (const item of layout.nodes) {
        const list = ysByDay.get(item.node.day) ?? [];
        list.push(layout.top + item.y);
        ysByDay.set(item.node.day, list);
      }
      for (const edge of layout.reducedEdges) {
        const from = nodePlacements.get(`${layout.projectId}:${edge.from}`);
        const to = nodePlacements.get(`${layout.projectId}:${edge.to}`);
        if (!from || !to) continue;
        if (Math.max(from.x, to.x) < -280 || Math.min(from.x, to.x) > plotWidth + 280) continue;
        let sameDayBlocked = false;
        if (from.node.day === to.node.day && to.y > from.y) {
          const dayYs = ysByDay.get(from.node.day) ?? [];
          sameDayBlocked = dayYs.some((y) => y > from.y + 1 && y < to.y - 1);
        }
        const path = buildNodeEdgePath(
          { x: from.x, y: from.y, width: from.w, height: from.h },
          { x: to.x, y: to.y, width: to.w, height: to.h },
          sameDayBlocked,
        );
        out.push({
          projectId: layout.projectId,
          from: edge.from,
          to: edge.to,
          key: `${layout.projectId}:${edge.from}->${edge.to}`,
          path,
          kind: edge.kind,
          inHighlightRow: layout.isHighlighted,
        });
      }
    }
    return out;
  }, [nodePlacements, plotWidth, rowLayouts]);

  const disconnectPlanEdge = async (fromId: string, toId: string) => {
    const dependent = plans.find((plan) => plan.id === toId);
    setSelectedPlanEdge(null);
    if (!dependent) return;
    await mutate(
      () => updatePlan(dependent, { depends_on: dependent.depends_on.filter((id) => id !== fromId) }),
      "断开依赖失败",
    );
  };

  /* ---- toolbar navigation helpers ---- */

  const shiftTimeline = (direction: -1 | 1) => {
    if (isHighlight) {
      setElasticPanX((prev) => prev + direction * Math.round(plotWidth * 0.6));
    } else {
      setPanDays((prev) => prev + direction * Math.max(1, Math.round(windowDays * 0.45)));
    }
  };

  const jumpToday = () => {
    if (elasticTrack) {
      const todayCenter = centerXOfDay(elasticTrack.segments, today);
      setElasticPanX(todayCenter - plotWidth * OVERVIEW_ANCHOR_RATIO);
    } else {
      setPanDays(0);
    }
  };

  const todayX = axis.centerXOf(today);
  const todayVisible = todayX >= -40 && todayX <= plotWidth + 40;

  const hoverCard = hoverNode && hoverNode.projectId !== highlighted
    ? nodePlacements.get(`${hoverNode.projectId}:${hoverNode.nodeId}`) ?? null
    : null;
  const hoverCardPresence = usePresence(Boolean(hoverCard), EXIT_MS.popover);
  const shownHoverCard = useLatest(hoverCard);

  const unwatched = sessions.filter((session) => !session.archived_at && !(watch?.projects ?? []).includes(session.id));

  const panelCallbacks: PanelCallbacks = {
    onClose: () => setSubject(null),
    onBack: goBack,
    onUpdatePlan,
    onDeletePlan,
    onBindNodes,
    onUnbindNodes,
    onSetUserPreview,
    onHideLane: hideLane,
    onShowLane: showLane,
    onOpenCanvas,
    onExitHighlight: exitHighlight,
    onOpenPlan: (planId, from) => setSubject({ kind: "plan", planId, from }),
    onOpenNode: (projectId, nodeId, from) => setSubject({ kind: "node", projectId, nodeId, from }),
  };

  const openMenu = (event: ReactMouseEvent, projectId: string) => {
    event.preventDefault();
    event.stopPropagation();
    setMenu({ x: event.clientX, y: event.clientY, projectId });
  };

  /* ---- render ---- */

  return (
    <div className="relative flex min-h-0 flex-1 flex-col overflow-hidden">
      {/* toolbar */}
      <div className="flex flex-none flex-wrap items-center gap-2 border-b border-line bg-surface px-4 py-2 sm:px-5">
        {!isHighlight && (
          <>
            <div className="inline-flex items-center rounded-[9px] border border-line bg-surface-sunken p-0.5">
              {SCALE_ORDER.map((scale: TimelineScale) => (
                <button
                  key={scale}
                  type="button"
                  aria-pressed={snapped === scale}
                  onClick={() => setWindowDays(SCALE_WINDOW[scale])}
                  className={
                    "relative z-[1] h-7 rounded-[7px] px-2.5 text-[12px] font-medium transition-colors duration-[140ms] "
                    + (snapped === scale ? "bg-surface-raised text-ink-strong shadow-card" : "text-ink-muted hover:text-ink")
                  }
                >
                  {SCALE_LABEL[scale]}
                </button>
              ))}
            </div>
            <label className="flex items-center gap-2" title="拖动调整时间尺度（也支持 ⌘/Ctrl + 滚轮缩放）">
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
                className="mc-range w-[112px] cursor-pointer"
              />
              <span className="w-[46px] text-[11.5px] tabular-nums text-ink-muted">
                {snapped ? SCALE_LABEL[snapped] : `${Math.round(windowDays)} 天`}
              </span>
            </label>
          </>
        )}

        <div className="flex items-center gap-0.5">
          <button type="button" className={TOOL} onClick={() => shiftTimeline(-1)} aria-label="向前">‹</button>
          <button type="button" className={TOOL + " px-2.5"} onClick={jumpToday}>今天</button>
          <button type="button" className={TOOL} onClick={() => shiftTimeline(1)} aria-label="向后">›</button>
        </div>

        <span className="text-[12px] tabular-nums text-ink-muted">
          {formatDay(visibleStartDay)} – {formatDay(visibleEndDay)}
        </span>

        {isHighlight && (
          <button
            type="button"
            onClick={exitHighlight}
            title="点击退出聚焦（或按 Esc）"
            className="inline-flex items-center gap-1.5 rounded-full border border-brand/45 bg-brand-soft px-2.5 py-0.5 text-[11.5px] font-medium text-brand-ink transition hover:border-brand"
          >
            <span>聚焦：{highlightedRow?.name || "未命名"}</span>
            <span className="text-brand-ink/70">· 退出 (Esc)</span>
          </button>
        )}

        <div className="flex-1" />
        <span className="hidden text-[11px] text-ink-subtle xl:inline">
          右键拖动画布平移 · 拖选日期建计划 · 点击项目聚焦展开
        </span>
        <AddProject unwatched={unwatched} disabled={!watch} onAdd={addProject} open={addOpen} onOpenChange={setAddOpen} />
      </div>

      {/* full-viewport infinite map surface */}
      <div
        ref={viewportRef}
        className="relative flex min-h-0 flex-1 flex-col overflow-hidden bg-surface select-none"
        style={{ cursor: panning ? "grabbing" : undefined }}
        onPointerDownCapture={onViewportPointerDownCapture}
        onContextMenu={(event) => {
          if (!(event.target as HTMLElement).closest("[data-row-head]")) event.preventDefault();
        }}
      >
        {/* fixed date axis header (full width, synced 1:1 with plotRef) */}
        <div
          className="z-30 flex flex-none border-b border-line bg-surface/95 backdrop-blur"
          style={{ height: AXIS_HEIGHT }}
        >
          <div
            className="flex flex-none items-center justify-between border-r border-line bg-surface px-3 text-[11px] font-medium text-ink-subtle"
            style={{ width: HEAD_WIDTH }}
          >
            <span>项目</span>
            <span className="tabular-nums text-[10.5px]">{rows.length}</span>
          </div>
          <div className="relative flex-1 overflow-hidden">
            {visibleAxisSegments.map((segment) => {
              if (segment.kind === "collapsed") {
                return (
                  <button
                    key={segment.key}
                    type="button"
                    title={`${formatDay(segment.start)} – ${formatDay(segment.end)}（${segment.days.length} 天无节点）· 点击展开`}
                    onClick={() => setExpandedBlocks((current) => new Set([...current, segment.key]))}
                    className="absolute top-1/2 flex h-[22px] -translate-y-1/2 items-center justify-center rounded-[5px] border border-dashed border-line-strong/80 bg-surface-sunken px-1 text-[10px] tabular-nums text-ink-muted transition hover:border-brand/60 hover:text-ink"
                    style={{ left: segment.x + 2, width: Math.max(segment.width - 4, 24) }}
                  >
                    ⋯ {segment.days.length}天
                  </button>
                );
              }
              const isToday = segment.day === today;
              const isFirst = segment.day.endsWith("-01");
              const dayNum = Number(segment.day.slice(8));
              const dow = weekdayIndex(segment.day);
              const isWeekend = dow === 0 || dow === 6;
              const weekText = weekdayLabel(segment.day);
              const dense = segment.width < 22;
              const showLabel = segment.wide
                || isToday
                || isFirst
                || (!dense && segment.width >= 26)
                || (!dense && dayNum % 2 === 0)
                || (dense && dow === 1 && dayNum > 2);
              if (!showLabel) return null;

              if (segment.wide) {
                return (
                  <span
                    key={segment.day}
                    className={
                      "pointer-events-none absolute top-1/2 -translate-y-1/2 whitespace-nowrap text-[11px] tabular-nums "
                      + (isToday ? "font-semibold text-brand" : "font-medium text-ink-strong")
                    }
                    style={{ left: segment.x + 8 }}
                  >
                    {formatDay(segment.day, true)}
                  </span>
                );
              }

              const dateLabel = isFirst || segment.width >= 46 || dense
                ? shortDay(segment.day)
                : String(dayNum);
              const showWeekday = segment.width >= 24 || isToday || (dense && dow === 1);

              if (dense) {
                return (
                  <span
                    key={segment.day}
                    className={
                      "pointer-events-none absolute top-1/2 flex -translate-y-1/2 flex-col items-start whitespace-nowrap rounded bg-surface/90 px-0.5 leading-[1.15] tabular-nums "
                      + (isToday ? "z-[2] font-semibold text-brand" : isFirst ? "z-[1] font-medium text-ink" : "text-ink-subtle")
                    }
                    style={{ left: segment.x + 2 }}
                  >
                    <span className="text-[10px]">{dateLabel}</span>
                    {showWeekday && (
                      <span className={"text-[9px] " + (isToday ? "text-brand/85" : "text-ink-subtle/80")}>
                        {weekText}
                      </span>
                    )}
                  </span>
                );
              }

              return (
                <span
                  key={segment.day}
                  className={
                    "pointer-events-none absolute inset-y-0 flex flex-col items-center justify-center whitespace-nowrap leading-[1.18] tabular-nums "
                    + (isToday
                      ? "font-semibold text-brand"
                      : isFirst
                        ? "font-medium text-ink"
                        : isWeekend
                          ? "text-ink-muted"
                          : "text-ink-subtle")
                  }
                  style={{ left: segment.x, width: segment.width }}
                >
                  <span className="text-[10.5px]">{dateLabel}</span>
                  {showWeekday && (
                    <span
                      className={
                        "text-[9.5px] "
                        + (isToday
                          ? "text-brand/85"
                          : isWeekend
                            ? "text-ink-muted/85"
                            : "text-ink-subtle/75")
                      }
                    >
                      {weekText}
                    </span>
                  )}
                </span>
              );
            })}
          </div>
        </div>

        {/* vertically scrollable infinite map body */}
        <div ref={vScrollRef} className="relative min-h-0 flex-1 overflow-y-auto overflow-x-hidden">
          <div className="relative flex min-h-full w-full" style={{ minHeight: canvasHeight }}>
            {/* fixed left project column */}
            <div
              className="relative z-20 flex-none border-r border-line bg-surface"
              style={{ width: HEAD_WIDTH, minHeight: canvasHeight }}
            >
              {rowLayouts.map((layout) => {
                const isVirtual = layout.projectId === null;
                const rowPlansCount = layout.plans.length;
                const active = layout.isHighlighted;
                return (
                  <div
                    key={`head-${layout.key}`}
                    data-row-head
                    className={
                      "flex items-start gap-2 border-b border-line/60 px-2.5 pt-2.5 transition-[height,background-color] duration-150 "
                      + (isVirtual
                        ? "bg-surface-sunken/45"
                        : active
                          ? "bg-brand-soft/40"
                          : "bg-surface hover:bg-surface-sunken/40")
                    }
                    style={{ height: layout.height }}
                    onContextMenu={(event) => {
                      if (layout.projectId) openMenu(event, layout.projectId);
                    }}
                  >
                    {layout.row ? (
                      <button
                        type="button"
                        className="flex min-w-0 flex-1 items-start gap-2 text-left"
                        onClick={() => {
                          if (active) exitHighlight();
                          else enterHighlight(layout.projectId!);
                        }}
                        title={active ? "点击退出聚焦（Esc）" : "点击展开聚焦项目"}
                      >
                        <span className="mt-1.5 flex-none text-ink-subtle">
                          {active ? <ChevronDown size={13} className="text-brand" /> : <ChevronRight size={13} />}
                        </span>
                        <ProjectGlyph icon={layout.row.icon} size={28} className={layout.row.bound_here ? "" : "opacity-60"} />
                        <span className="min-w-0 flex-1">
                          <span className={"block truncate text-[13px] font-medium " + (active ? "text-brand-ink" : "text-ink-strong")}>
                            {layout.row.name || "未命名"}
                          </span>
                          <span className="block truncate text-[10.5px] text-ink-muted">
                            {layout.row.nodes.length} 节点
                            {rowPlansCount > 0 ? ` · ${rowPlansCount} 计划` : ""}
                          </span>
                        </span>
                      </button>
                    ) : (
                      <div className="min-w-0 flex-1 pl-1">
                        <span className="block truncate text-[12px] font-medium text-ink-muted">全局 / 未归属计划</span>
                        <span className="block truncate text-[10.5px] text-ink-subtle">
                          {rowPlansCount > 0 ? `${rowPlansCount} 个预规划 · 可在侧栏归属项目` : "未建项目前可在此排计划"}
                        </span>
                      </div>
                    )}
                  </div>
                );
              })}
            </div>

            {/* full-width infinite map plot */}
            <div ref={plotRef} className="relative flex-1 overflow-hidden" style={{ minHeight: canvasHeight }}>
              {/* full-height vertical day dividers & folded idle bands */}
              <div className="pointer-events-none absolute inset-0 z-[1]">
                {visibleAxisSegments.map((segment) => {
                  if (segment.kind === "collapsed") {
                    return (
                      <span
                        key={`band-${segment.key}`}
                        aria-hidden="true"
                        className="absolute inset-y-0 border-x border-dashed border-line/80 bg-surface-sunken/35"
                        style={{ left: segment.x, width: segment.width }}
                      />
                    );
                  }
                  const isToday = segment.day === today;
                  return (
                    <span
                      key={`div-${segment.day}`}
                      aria-hidden="true"
                      className={"absolute inset-y-0 w-px " + (isToday ? "bg-brand/25" : "bg-line/45")}
                      style={{ left: segment.x }}
                    />
                  );
                })}
                {todayVisible && (
                  <span
                    aria-hidden="true"
                    className="absolute inset-y-0 w-[1.5px] bg-brand/55"
                    style={{ left: todayX }}
                  />
                )}
              </div>

              {/* rows: plans, drop targets, nodes */}
              {rowLayouts.map((layout) => {
                const isVirtual = layout.projectId === null;
                const dimmed = isHighlight && !layout.isHighlighted && !isVirtual;
                const selectionHere = selection && selection.projectKey === layout.key ? selection : null;
                const dragFreeHighlight =
                  draggingNode !== null
                  && draggingNode.projectId === layout.projectId
                  && draggingNode.overFree
                  && draggingNode.targetPlanId === null;
                const fallingOut = draggingPlan && draggingPlan.projectKey === layout.key
                  ? itemsOut(layout, draggingPlan)
                  : null;

                return (
                  <div
                    key={layout.key}
                    className={"relative border-b border-line/60 " + (isVirtual ? "bg-surface-sunken/20" : "")}
                    style={{
                      height: layout.height,
                      opacity: dimmed ? 0.42 : 1,
                      transition: panning ? "none" : "height 160ms var(--ease-out), opacity 160ms var(--ease-out)",
                    }}
                    onPointerDown={(event) => beginSelection(event, layout)}
                    onDoubleClick={(event) => {
                      const target = event.target as HTMLElement;
                      if (target.closest("[data-plan-id], [data-node-handle], [data-edge]")) return;
                      const day = axis.dayAt(plotXOf(event.clientX));
                      void createPlanOnRange(layout.projectId, day, day);
                    }}
                  >
                    {/* selection highlight */}
                    {selectionHere && (
                      <span
                        className="pointer-events-none absolute inset-y-1 z-[1] rounded-[6px] border border-brand/65 bg-brand/15"
                        style={{
                          left: axis.xOf(selectionHere.from),
                          width: axis.widthOf(selectionHere.from, selectionHere.to),
                        }}
                      />
                    )}

                    {/* free node drop area */}
                    {!isVirtual && (
                      <div
                        data-free-area
                        className={
                          "pointer-events-none absolute inset-x-0 rounded-[4px] transition-colors "
                          + (dragFreeHighlight ? "bg-brand/10 ring-1 ring-inset ring-brand/40" : "")
                        }
                        style={{
                          top: layout.freeAreaTop,
                          height: Math.max(layout.height - layout.freeAreaTop - ROW_PAD, 12),
                        }}
                      />
                    )}

                    {/* plans (soft pastel bars) */}
                    {layout.plans.map((placement) => {
                      // Skip plans completely off-screen horizontally.
                      if (placement.left + placement.width < -160 || placement.left > plotWidth + 160) return null;
                      const plan = placement.plan;
                      const isDragging = draggingPlan?.planId === plan.id;
                      const selected = subject?.kind === "plan" && subject.planId === plan.id;
                      const isDropTarget =
                        draggingNode !== null
                        && draggingNode.projectId === layout.projectId
                        && draggingNode.targetPlanId === plan.id;
                      const tint = planTintStyle(layout.row?.icon.hue, isVirtual, selected, isDropTarget);
                      const titleH = layout.isHighlighted ? PLAN_TITLE_H_HIGHLIGHT : PLAN_TITLE_H;
                      const dropOutCount = isDragging && fallingOut ? fallingOut.size : 0;

                      return (
                        <div
                          key={plan.id}
                          data-plan-id={plan.id}
                          className={
                            "group absolute z-[2] rounded-[8px] border select-none "
                            + (isVirtual ? "border-dashed " : "")
                            + (selected ? "shadow-[0_0_0_1.5px_rgb(var(--brand))] " : "")
                            + (isDropTarget ? "shadow-[0_0_0_2px_rgb(var(--brand)/0.65)] " : "")
                            + (isDragging ? "z-[25] shadow-[0_8px_22px_rgb(var(--shadow)/0.18)]" : "")
                          }
                          style={{
                            left: placement.left,
                            width: placement.width,
                            top: placement.top + (isDragging ? Math.max(-18, Math.min(18, draggingPlan!.dy * 0.35)) : 0),
                            height: Math.max(placement.height, titleH + 8),
                            background: tint.background,
                            borderColor: tint.borderColor,
                            transition: isDragging || panning
                              ? "none"
                              : "top 160ms var(--ease-out), height 160ms var(--ease-out), border-color 120ms ease",
                          }}
                          onPointerDown={(event) => beginPlanDrag(event, layout, placement, "move")}
                          onClick={(event) => {
                            event.stopPropagation();
                            if (suppressPlanClickRef.current) return;
                            setSelectedPlanEdge(null);
                            setSubject({
                              kind: "plan",
                              planId: plan.id,
                              from: highlighted ? { kind: "project", projectId: highlighted } : undefined,
                            });
                          }}
                          onDoubleClick={(event) => event.stopPropagation()}
                          title={`${plan.title} (${formatDay(plan.date_start)}–${formatDay(plan.date_end)})`}
                        >
                          <div
                            className="flex items-center gap-1.5 pr-2"
                            style={{
                              height: titleH,
                              paddingLeft: placement.left < 0
                                ? Math.min(-placement.left + 8, Math.max(placement.width - 56, 8))
                                : 8,
                            }}
                          >
                            <span className="min-w-0 flex-1 truncate text-[11.5px] font-medium text-ink-strong">
                              {plan.title}
                            </span>
                            {dropOutCount > 0 && (
                              <span className="flex-none rounded-full bg-state-error-soft px-1.5 py-[1px] text-[10px] font-medium text-state-error">
                                将解绑 {dropOutCount}
                              </span>
                            )}
                            {dropOutCount === 0 && plan.node_ids.length > 0 && (
                              <span className="flex-none text-[10px] tabular-nums text-ink-muted">
                                {plan.node_ids.length}
                              </span>
                            )}
                          </div>
                          {/* resize handles */}
                          <div
                            data-resize-handle
                            className="absolute inset-y-0 left-0 z-[3] w-[6px] cursor-ew-resize rounded-l-[8px] hover:bg-brand/20"
                            onPointerDown={(event) => beginPlanDrag(event, layout, placement, "start")}
                            onClick={(event) => event.stopPropagation()}
                          />
                          <div
                            data-resize-handle
                            className="absolute inset-y-0 right-0 z-[3] w-[6px] cursor-ew-resize rounded-r-[8px] hover:bg-brand/20"
                            onPointerDown={(event) => beginPlanDrag(event, layout, placement, "end")}
                            onClick={(event) => event.stopPropagation()}
                          />
                          {/* dependency connection ports */}
                          <div
                            data-plan-port
                            className="absolute -right-[5px] z-[4] h-[10px] w-[10px] cursor-crosshair rounded-full border-2 border-surface-raised opacity-0 transition-opacity duration-100 group-hover:opacity-100"
                            style={{ top: titleH / 2 - 5, background: "rgb(var(--brand))" }}
                            onPointerDown={(event) => beginPortLink(event, plan.id, "out")}
                            onClick={(event) => event.stopPropagation()}
                            title="拖到目标计划：当前计划 → 目标计划"
                          />
                          <div
                            data-plan-port
                            className="absolute -left-[5px] z-[4] h-[10px] w-[10px] cursor-crosshair rounded-full border-2 border-surface-raised opacity-0 transition-opacity duration-100 group-hover:opacity-100"
                            style={{ top: titleH / 2 - 5, background: "rgb(var(--brand))" }}
                            onPointerDown={(event) => beginPortLink(event, plan.id, "in")}
                            onClick={(event) => event.stopPropagation()}
                            title="拖到前置计划：前置计划 → 当前计划"
                          />
                        </div>
                      );
                    })}

                    {/* non-interleaving snap indicator line during vertical node drag */}
                    {draggingNode
                      && draggingNode.projectId === layout.projectId
                      && draggingNode.snapY !== null && (
                        <div
                          aria-hidden="true"
                          className="pointer-events-none absolute z-[28] -translate-x-1/2 -translate-y-1/2"
                          style={{
                            left: axis.centerXOf(draggingNode.day),
                            top: draggingNode.snapY,
                            width: layout.isHighlighted
                              ? Math.max(axis.dayWidthOf(draggingNode.day) - 14, 124)
                              : Math.min(Math.max(axis.dayWidthOf(draggingNode.day) - 8, 22), 44),
                          }}
                        >
                          <div className="h-[2px] w-full rounded-full bg-brand shadow-[0_0_6px_rgb(var(--brand)/0.55)]" />
                        </div>
                      )}

                    {/* nodes: rectangular preview cards ONLY on the highlighted row; compact dots everywhere else */}
                    {layout.nodes.map((item) => {
                      if (item.x + item.w < -160 || item.x - item.w > plotWidth + 160) return null;
                      const node = item.node;
                      const color = laneColorValue(node.lane_color, node.planspace_id);
                      const live = isLiveState(node.state);
                      const waiting = isWaitingState(node.state);
                      const isDragged = draggingNode?.nodeId === node.id && draggingNode?.projectId === layout.projectId;
                      const isTreeSiblingMoving =
                        !isDragged
                        && draggingNode !== null
                        && draggingNode.projectId === layout.projectId
                        && draggingNode.isTreeMove
                        && draggingNode.movingBlockIds.includes(node.id);
                      const isSelected = subject?.kind === "node" && subject.projectId === layout.projectId && subject.nodeId === node.id;
                      const highlightHere = Boolean(chain && chain.projectId === layout.projectId && chain.related.has(node.id));
                      const dimNode = Boolean(chain && chain.projectId === layout.projectId && !chain.related.has(node.id));
                      const fallingOutHere = fallingOut?.has(node.id) ?? false;

                      if (item.isCard) {
                        return (
                          <div
                            key={node.id}
                            data-node-handle
                            className={
                              "tl-chain-card box-border absolute z-[6] flex select-none items-stretch gap-2 rounded-[7px] border bg-surface-raised px-2 py-[7px] shadow-[0_1px_2px_rgb(var(--shadow)/0.10)] "
                              + (isSelected || highlightHere || isTreeSiblingMoving
                                ? "border-brand shadow-[0_0_0_1px_rgb(var(--brand)/0.5)] "
                                : "border-line ")
                              + (fallingOutHere ? "border-dashed border-state-error ring-1 ring-state-error/50 " : "")
                              + (isDragged ? "z-[30] shadow-[0_8px_20px_rgb(var(--shadow)/0.22)] " : "")
                            }
                            style={{
                              left: item.x - item.w / 2,
                              width: item.w,
                              height: item.h,
                              top: item.y - item.h / 2 + (isDragged ? draggingNode!.dy : 0),
                              opacity: fallingOutHere ? 0.65 : dimNode ? 0.32 : 1,
                              pointerEvents: isDragged ? "none" : undefined,
                              cursor: isDragged ? "grabbing" : "pointer",
                              transition: isDragged || panning
                                ? "opacity var(--dur-base) var(--ease-out), border-color var(--dur-base) var(--ease-out), box-shadow var(--dur-base) var(--ease-out)"
                                : "top 160ms var(--ease-out), opacity var(--dur-base) var(--ease-out), border-color var(--dur-base) var(--ease-out), box-shadow var(--dur-base) var(--ease-out)",
                            }}
                            onPointerDown={(event) => beginNodeDrag(event, layout.projectId!, node)}
                            onMouseEnter={() => setHoverNode({ projectId: layout.projectId!, nodeId: node.id })}
                            onMouseLeave={() => setHoverNode(null)}
                            onClick={(event) => event.stopPropagation()}
                            title={node.preview || "（无摘要）"}
                          >
                            <span
                              className="w-[3px] flex-none self-stretch rounded-full"
                              style={{ background: color }}
                            />
                            {/* Inner content clip box strictly bounded inside top/bottom padding
                                so overflowing text clips cleanly (partially showing the overflowing
                                line) without ever encroaching on the bottom padding. */}
                            <div className="h-full min-w-0 flex-1 overflow-hidden">
                              <div className="break-words text-[11px] leading-[1.38] text-ink-strong">
                                {node.preview || "（无摘要）"}
                              </div>
                            </div>
                            {(live || waiting) && (
                              <span
                                className={
                                  "absolute right-1.5 top-1.5 h-2 w-2 rounded-full "
                                  + (waiting ? "animate-pulse bg-state-waiting" : "animate-pulse bg-blue-500")
                                }
                              />
                            )}
                          </div>
                        );
                      }

                      return (
                        <div
                          key={node.id}
                          data-node-handle
                          className={"absolute z-[6] grid -translate-x-1/2 -translate-y-1/2 place-items-center rounded-full " + (isDragged ? "z-[30]" : "")}
                          style={{
                            left: item.x,
                            top: item.y + (isDragged ? draggingNode!.dy : 0),
                            width: 15,
                            height: 15,
                            pointerEvents: isDragged ? "none" : undefined,
                            cursor: isDragged ? "grabbing" : "grab",
                            transition: isDragged || panning ? "none" : "top 160ms var(--ease-out)",
                          }}
                          onPointerDown={(event) => beginNodeDrag(event, layout.projectId!, node)}
                          onMouseEnter={() => setHoverNode({ projectId: layout.projectId!, nodeId: node.id })}
                          onMouseLeave={() => setHoverNode(null)}
                          onClick={(event) => event.stopPropagation()}
                        >
                          <span
                            className="tl-chain-dot block rounded-full"
                            style={{
                              width: 7,
                              height: 7,
                              background: color,
                              transform: highlightHere ? "scale(1.22)" : "scale(1)",
                              opacity: fallingOutHere ? 0.45 : dimNode ? 0.16 : 1,
                              boxShadow: fallingOutHere
                                ? "0 0 0 2px rgb(var(--state-error))"
                                : live
                                  ? (waiting ? "0 0 0 2.5px rgb(198 140 46 / .55)" : "0 0 0 2.5px rgb(59 130 246 / .55)")
                                  : undefined,
                            }}
                          />
                          {(live || waiting) && (
                            <span
                              className={
                                "pointer-events-none absolute inset-0 animate-pulse rounded-full ring-2 "
                                + (waiting ? "ring-state-waiting/55" : "ring-blue-400/55")
                              }
                            />
                          )}
                          <span
                            aria-hidden="true"
                            className="tl-chain-ring pointer-events-none absolute inset-0 rounded-full ring-2 ring-brand/75"
                            style={{
                              opacity: highlightHere || isTreeSiblingMoving ? 1 : 0,
                              transform: highlightHere || isTreeSiblingMoving ? "scale(1)" : "scale(0.72)",
                            }}
                          />
                        </div>
                      );
                    })}
                  </div>
                );
              })}

              {/* Node edges SVG (z-[4], sits cleanly above Plan pastel tint and behind Node dots/cards) */}
              <svg
                className="pointer-events-none absolute inset-0 z-[4]"
                width={plotWidth}
                height={canvasHeight}
              >
                <defs>
                  <marker
                    id="tl-node-arrow"
                    viewBox="0 0 8 8"
                    refX="7"
                    refY="4"
                    markerWidth="5"
                    markerHeight="5"
                    orient="auto-start-reverse"
                  >
                    <path d="M 0 1 L 8 4 L 0 7 z" fill="rgb(var(--ink-subtle, 130 125 118))" fillOpacity="0.65" />
                  </marker>
                  <marker
                    id="tl-node-arrow-active"
                    viewBox="0 0 8 8"
                    refX="7"
                    refY="4"
                    markerWidth="5.5"
                    markerHeight="5.5"
                    orient="auto-start-reverse"
                  >
                    <path d="M 0 1 L 8 4 L 0 7 z" fill="rgb(var(--brand))" fillOpacity="0.95" />
                  </marker>
                </defs>
                {nodeEdgePaths.map((edge) => {
                  const active =
                    chain !== null
                    && chain.projectId === edge.projectId
                    && chain.related.has(edge.from)
                    && chain.related.has(edge.to);
                  const dimmedByOtherChain = chain !== null && chain.projectId === edge.projectId && !active;
                  const dimmedByHighlight = isHighlight && !edge.inHighlightRow;
                  const baseOpacity = edge.inHighlightRow ? 0.52 : 0.24;
                  const restingOpacity = active ? 0 : dimmedByOtherChain ? 0.06 : dimmedByHighlight ? 0.14 : baseOpacity;
                  return (
                    <g key={edge.key}>
                      <path
                        className="tl-chain-edge"
                        d={edge.path}
                        fill="none"
                        stroke="rgb(var(--ink-subtle, 130 125 118))"
                        strokeWidth={edge.inHighlightRow ? 1.25 : 1}
                        strokeDasharray={edge.kind === "resume" ? "3 3" : undefined}
                        markerEnd={edge.inHighlightRow ? "url(#tl-node-arrow)" : undefined}
                        style={{ opacity: restingOpacity }}
                      />
                      {/* Dedicated active-chain overlay path: animating `opacity` smoothly
                          fades BOTH the stroke and its brand arrowhead in and out. */}
                      <path
                        className="tl-chain-edge"
                        d={edge.path}
                        fill="none"
                        stroke="rgb(var(--brand))"
                        strokeWidth={1.65}
                        strokeDasharray={edge.kind === "resume" ? "3 3" : undefined}
                        markerEnd="url(#tl-node-arrow-active)"
                        style={{ opacity: active ? 0.95 : 0 }}
                      />
                    </g>
                  );
                })}
              </svg>

              {/* Plan dependency edges SVG (z-[8], interactive click to disconnect) */}
              <svg
                className="pointer-events-none absolute inset-0 z-[8]"
                width={plotWidth}
                height={canvasHeight}
              >
                <defs>
                  <marker
                    id="tl-plan-arrow"
                    viewBox="0 0 10 10"
                    refX="8.5"
                    refY="5"
                    markerWidth="7"
                    markerHeight="7"
                    orient="auto-start-reverse"
                  >
                    <path d="M 0 1 L 10 5 L 0 9 z" fill="rgb(var(--ink-strong))" fillOpacity="0.65" />
                  </marker>
                  <marker
                    id="tl-plan-arrow-selected"
                    viewBox="0 0 10 10"
                    refX="8.5"
                    refY="5"
                    markerWidth="7.5"
                    markerHeight="7.5"
                    orient="auto-start-reverse"
                  >
                    <path d="M 0 1 L 10 5 L 0 9 z" fill="rgb(var(--state-error))" fillOpacity="0.95" />
                  </marker>
                </defs>
                {planEdgePaths.map((edge) => {
                  const isSel = selectedPlanEdge?.from === edge.from && selectedPlanEdge?.to === edge.to;
                  const touchesHighlight = !isHighlight
                    || edge.fromProject === highlighted
                    || edge.toProject === highlighted
                    || edge.fromProject === null
                    || edge.toProject === null;
                  return (
                    <g key={`${edge.from}->${edge.to}`}>
                      <path
                        data-edge
                        d={edge.path}
                        fill="none"
                        stroke="transparent"
                        strokeWidth={14}
                        style={{ pointerEvents: "stroke", cursor: "pointer" }}
                        onClick={(event) => {
                          event.stopPropagation();
                          setSelectedPlanEdge(isSel ? null : { from: edge.from, to: edge.to });
                        }}
                      />
                      <path
                        d={edge.path}
                        fill="none"
                        stroke={isSel ? "rgb(var(--state-error))" : "rgb(var(--ink-strong))"}
                        strokeOpacity={isSel ? 0.95 : touchesHighlight ? 0.55 : 0.2}
                        strokeWidth={isSel ? 2.1 : 1.5}
                        markerEnd={isSel ? "url(#tl-plan-arrow-selected)" : "url(#tl-plan-arrow)"}
                      />
                    </g>
                  );
                })}
              </svg>

              {/* Plan edge disconnect pill (appears when an edge is clicked) */}
              {selectedPlanEdge && planEdgePaths.map((edge) => {
                if (edge.from !== selectedPlanEdge.from || edge.to !== selectedPlanEdge.to) return null;
                return (
                  <button
                    key={`disconnect-${edge.from}->${edge.to}`}
                    type="button"
                    data-edge
                    title="断开这条计划依赖"
                    aria-label="断开计划依赖"
                    className="absolute z-[12] inline-flex h-6 -translate-x-1/2 -translate-y-1/2 items-center gap-1 rounded-full border border-state-error/60 bg-surface-raised px-2 text-[11px] font-medium text-state-error shadow-card transition hover:bg-state-error-soft"
                    style={{ left: edge.midX, top: edge.midY }}
                    onClick={(event) => {
                      event.stopPropagation();
                      void disconnectPlanEdge(edge.from, edge.to);
                    }}
                  >
                    × 断开
                  </button>
                );
              })}

              {/* Empty state overlay */}
              {loading && !snapshot && (
                <div className="pointer-events-none absolute inset-0 flex items-center justify-center text-[12px] text-ink-muted">
                  Loading…
                </div>
              )}
              {!loading && snapshot && rows.length === 0 && (
                <div className="pointer-events-none absolute inset-x-0 top-24 px-8 text-center text-[13px] text-ink-muted">
                  时间线上还没有项目。用右上角「添加项目」把项目加进来；也可以在顶部虚拟行先排计划。
                </div>
              )}
            </div>
          </div>
        </div>
      </div>

      {/* linking drag preview line */}
      {linking && (
        <svg className="pointer-events-none fixed inset-0 z-[70]" width="100%" height="100%">
          <line
            x1={linking.x1}
            y1={linking.y1}
            x2={linking.x2}
            y2={linking.y2}
            stroke="rgb(var(--brand))"
            strokeWidth={1.8}
            strokeDasharray="4 3"
          />
        </svg>
      )}

      {/* bottom-left hover preview card (overview dots only, fades in & out cleanly) */}
      {hoverCardPresence.mounted && shownHoverCard && (
        <div
          data-phase={hoverCardPresence.phase}
          className="tl-hover-card pointer-events-none absolute bottom-5 left-4 z-[45] w-[290px] rounded-[10px] border border-line bg-surface-raised/95 p-3 text-[12px] shadow-[0_10px_30px_rgb(var(--shadow)/0.18)] backdrop-blur"
        >
          <div className="mb-1 flex items-center gap-1.5">
            <span
              className="inline-block h-2.5 w-2.5 flex-none rounded-full"
              style={{ background: laneColorValue(shownHoverCard.node.lane_color, shownHoverCard.node.planspace_id) }}
            />
            <span className="text-ink-subtle">{formatDay(shownHoverCard.node.day, true)}</span>
            <span className="ml-auto text-ink-muted">{nodeStateText(shownHoverCard.node.state)}</span>
          </div>
          <div className="line-clamp-4 text-[12.5px] leading-snug text-ink-strong">
            {shownHoverCard.node.preview || "（无摘要）"}
          </div>
          {shownHoverCard.plan && (
            <div className="mt-1.5 truncate text-[11px] text-ink-subtle">计划：{shownHoverCard.plan.title}</div>
          )}
        </div>
      )}

      {/* floating undo bar */}
      {undoStack.length > 0 && (
        <div className="absolute bottom-4 left-1/2 z-[35] flex -translate-x-1/2 items-center gap-2 rounded-full border border-line bg-surface-raised/95 px-3 py-1.5 text-[12px] shadow-[0_8px_24px_rgb(var(--shadow)/0.18)] backdrop-blur">
          <span className="text-ink-muted">最近操作：{undoStack[undoStack.length - 1].label}</span>
          <button
            type="button"
            className="inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-ink hover:bg-surface-sunken"
            onClick={() => void runUndo()}
          >
            <Undo2 size={12} /> 撤销 (⌘Z)
          </button>
        </div>
      )}

      {menu && (
        <RowMenu
          menu={menu}
          busy={busy}
          onMove={(direction) => {
            moveProject(menu.projectId, direction);
            setMenu(null);
          }}
          onRemove={() => {
            removeProject(menu.projectId);
            if (highlighted === menu.projectId) exitHighlight();
            setMenu(null);
          }}
          onClose={() => setMenu(null)}
        />
      )}

      <TimelinePanel
        subject={subject}
        snapshot={snapshot}
        busy={busy}
        {...panelCallbacks}
      />
    </div>
  );
}

function itemsOut(layout: RowLayout, drag: { planId: string; start: string; end: string }): Set<string> {
  const placement = layout.plansById.get(drag.planId);
  if (!placement) return new Set();
  const dayOf = new Map((layout.row?.nodes ?? []).map((node) => [node.id, node.day]));
  return new Set(nodesFallingOut({ ...placement.plan, date_start: drag.start, date_end: drag.end }, dayOf));
}

function nodeStateText(state: string): string {
  if (state === "running") return "运行中";
  if (state === "queued") return "排队中";
  if (state === "waiting" || state === "awaiting_human_input") return "等你处理";
  if (state === "done") return "已完成";
  return state;
}

const TOOL =
  "inline-flex h-8 min-w-8 items-center justify-center rounded-[9px] border border-line bg-surface-raised px-2 text-[12.5px] font-medium text-ink-muted transition hover:border-line-strong hover:text-ink disabled:opacity-45";

function AddProject({
  unwatched, disabled, onAdd, open, onOpenChange,
}: {
  unwatched: SessionInfo[];
  disabled: boolean;
  onAdd: (projectId: string) => void;
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  return (
    <div className="relative">
      <button
        type="button"
        className={TOOL + " gap-1 px-2.5"}
        onClick={() => onOpenChange(!open)}
        disabled={disabled}
      >
        <Plus size={14} /> 添加项目
      </button>
      {open && (
        <>
          <div className="fixed inset-0 z-40" onPointerDown={() => onOpenChange(false)} />
          <div className="absolute right-0 top-9 z-50 max-h-[320px] w-[260px] overflow-y-auto rounded-[12px] border border-line bg-surface-raised p-1.5 shadow-[0_12px_32px_rgb(var(--shadow)/0.18)]">
            {unwatched.length === 0 && <div className="px-2 py-3 text-[12px] text-ink-muted">所有项目都已在时间线上。</div>}
            {unwatched.map((session) => (
              <button
                key={session.id}
                type="button"
                onClick={() => {
                  onAdd(session.id);
                  onOpenChange(false);
                }}
                className="flex w-full items-center gap-2 rounded-md px-2 py-1.5 text-left text-[12.5px] text-ink hover:bg-surface-sunken"
              >
                <ProjectGlyph icon={session.icon} size={20} />
                <span className="truncate">{session.name?.trim() || "未命名"}</span>
              </button>
            ))}
          </div>
        </>
      )}
    </div>
  );
}

function RowMenu({
  menu, busy, onMove, onRemove, onClose,
}: {
  menu: { x: number; y: number; projectId: string };
  busy: boolean;
  onMove: (direction: -1 | 1) => void;
  onRemove: () => void;
  onClose: () => void;
}) {
  const item =
    "flex w-full items-center gap-2 rounded-md px-2 py-1.5 text-left text-[12.5px] text-ink transition-colors hover:bg-surface-sunken disabled:opacity-45";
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
        className="fixed z-[61] w-[190px] rounded-[11px] border border-line bg-surface-raised p-1.5 text-[12.5px] shadow-[0_14px_34px_rgb(var(--shadow)/0.22)]"
        style={{ left: Math.min(menu.x, window.innerWidth - 202), top: Math.min(menu.y, window.innerHeight - 160) }}
      >
        <button type="button" className={item} disabled={busy} onClick={() => onMove(-1)}>上移</button>
        <button type="button" className={item} disabled={busy} onClick={() => onMove(1)}>下移</button>
        <button type="button" className={item} disabled={busy} onClick={onRemove}>从时间线移除项目</button>
      </div>
    </>
  );
}
