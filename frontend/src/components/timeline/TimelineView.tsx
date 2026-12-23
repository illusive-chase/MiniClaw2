import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type MouseEvent as ReactMouseEvent,
  type PointerEvent as ReactPointerEvent,
} from "react";
import { Plus, Undo2 } from "lucide-react";

import { ApiError } from "../../api";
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
  putTimelineWatch,
  windowShape,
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
  dayAtX,
  elasticColumns,
  equalColumns,
  neighborBarycenters,
  nodesFallingOut,
  orderDayNodes,
  segmentAt,
  spanWidth,
  xOfDay,
  type Segment,
} from "../../timelineLayout";
import type { ActiveNodeEntry, SessionInfo } from "../../types";
import { ProjectGlyph } from "../ProjectGlyph";
import { TimelinePanel, type PanelCallbacks } from "./TimelinePanel";

const HEAD_WIDTH = 216;
const ROW_PAD = 8;
const PLAN_TITLE_H = 22;
const PLAN_GAP = 3;
const FREE_MIN = 18;
const DRAG_SLOP = 4;
const REFRESH_MS = 30_000;
const VIRTUAL_KEY = "virtual";
const AXIS_HEIGHT = 30;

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
  x: number;
  y: number; // relative to row top
  plan: Plan | null;
  w: number;
};

type PlanPlacement = {
  plan: Plan;
  start: string;
  end: string;
  left: number;
  width: number;
  top: number;
  height: number;
  slot: number;
};

type RowLayout = {
  key: RowKey;
  row: ProjectRow | null;
  projectId: string | null;
  top: number;
  height: number;
  planAreaHeight: number;
  plans: PlanPlacement[];
  nodes: NodePlacement[];
  plansById: Map<string, PlanPlacement>;
  nodesById: Map<string, NodePlacement>;
};

type UndoEntry = { label: string; run: () => Promise<void> };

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

export function TimelineView({ sessions, activeEntries, onOpenCanvas, onError, onToast }: Props) {
  const [windowDays, setWindowDays] = useState<number>(() => readWindow());
  const [focus, setFocus] = useState<string>(() => todayKey());
  const [snapshot, setSnapshot] = useState<TimelineSnapshot | null>(null);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [highlighted, setHighlighted] = useState<string | null>(null);
  const [subject, setSubject] = useState<PanelSubject>(null);
  const [expandedBlocks, setExpandedBlocks] = useState<Set<string>>(new Set());
  const [hoverNode, setHoverNode] = useState<{ projectId: string; nodeId: string } | null>(null);
  const [addOpen, setAddOpen] = useState(false);
  const [menu, setMenu] = useState<{ x: number; y: number; projectId: string } | null>(null);
  const [undoStack, setUndoStack] = useState<UndoEntry[]>([]);
  const [selection, setSelection] = useState<{ projectKey: string; from: string; to: string } | null>(null);
  const bodyRef = useRef<HTMLDivElement | null>(null);
  const [bodyWidth, setBodyWidth] = useState(960);
  const requestRef = useRef(0);
  const [draggingPlan, setDraggingPlan] = useState<{
    planId: string;
    projectKey: string;
    start: string;
    end: string;
    dy: number;
  } | null>(null);
  const [draggingNode, setDraggingNode] = useState<{ projectId: string; nodeId: string; dy: number } | null>(null);
  const [linking, setLinking] = useState<{ fromPlanId: string; x1: number; y1: number; x2: number; y2: number } | null>(null);
  const linkingRef = useRef<{ fromPlanId: string; direction: "up" | "down" } | null>(null);
  const [edgeMenu, setEdgeMenu] = useState<{ from: string; to: string; x: number; y: number } | null>(null);

  const today = snapshot?.today ?? todayKey();
  const shape = windowShape(windowDays);
  const start = addDays(focus, -shape.past);
  const end = addDays(focus, shape.future);
  const dayCount = dayDiff(start, end) + 1;
  const days = useMemo(() => Array.from({ length: dayCount }, (_, index) => addDays(start, index)), [start, dayCount]);
  const snapped = scaleOf(windowDays);

  /* ---- data ---- */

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
  useEffect(() => {
    const element = bodyRef.current;
    if (!element) return;
    const observer = new ResizeObserver(() => setBodyWidth(element.clientWidth));
    observer.observe(element);
    setBodyWidth(element.clientWidth);
    return () => observer.disconnect();
  }, []);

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
    await mutate(last.run, "撤销失败");
    onToast(`已撤销：${last.label}`);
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
  const hideLane = (projectId: string, planspaceId: string) => {
    if (!watch || watch.hidden_lanes.includes(planspaceId)) return;
    void saveWatch(watch.projects, watch.auto_ordered, [...watch.hidden_lanes, planspaceId]);
    if (highlighted === projectId) void load(true);
  };
  const showLane = (projectId: string, planspaceId: string) => {
    if (!watch) return;
    void saveWatch(watch.projects, watch.auto_ordered, watch.hidden_lanes.filter((id) => id !== planspaceId));
    if (highlighted === projectId) void load(true);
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

  /* ---- keyboard ---- */

  const goBack = useCallback(() => {
    setSubject((current) => {
      if (current?.kind === "node" && current.from) return current.from;
      if (current?.kind === "plan" && current.from) return current.from;
      return null;
    });
  }, []);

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
        if (edgeMenu) setEdgeMenu(null);
        else if (menu) setMenu(null);
        else if (draggingPlan || draggingNode) return;
        else if (subject?.kind === "node" || (subject?.kind === "plan" && subject.from)) goBack();
        else if (highlighted) {
          setHighlighted(null);
          setSubject(null);
        } else setSubject(null);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [draggingNode, draggingPlan, edgeMenu, goBack, highlighted, menu, runUndo, subject, undoStack.length]);

  /* ---- segments ---- */

  const rowKeys = useMemo<RowKey[]>(() => [...rows.map((row) => row.project_id), VIRTUAL_KEY], [rows]);
  const highlightedRow = highlighted ? rows.find((row) => row.project_id === highlighted) ?? null : null;
  const isHighlight = highlightedRow !== null;

  const activeDays = useMemo(() => {
    const out = new Set<string>();
    if (!highlightedRow) return out;
    // The highlighted project decides the wide columns; any other row's node
    // day also stays expanded so a collapsed block never hides visible work.
    for (const row of rows) {
      for (const node of row.nodes) out.add(node.day);
    }
    return out;
  }, [highlightedRow, rows]);

  const coveredDays = useMemo(() => {
    const out = new Set<string>();
    if (!highlighted) return out;
    for (const plan of plansByRow.get(highlighted) ?? []) {
      for (const day of days) {
        if (plan.date_start <= day && day <= plan.date_end) out.add(day);
      }
    }
    return out;
  }, [days, highlighted, plansByRow]);

  const availablePlot = Math.max(bodyWidth - HEAD_WIDTH, 240);
  const layoutResult = useMemo(() => {
    if (isHighlight) {
      return elasticColumns(days, {
        active: activeDays,
        covered: coveredDays,
        today,
        expanded: expandedBlocks,
        available: availablePlot,
      });
    }
    const equal = equalColumns(days, availablePlot);
    return { segments: equal, width: availablePlot };
  }, [activeDays, availablePlot, coveredDays, days, expandedBlocks, isHighlight, today]);
  const segments = layoutResult.segments;
  const plotWidth = Math.max(layoutResult.width, isHighlight ? 120 : availablePlot);

  const daySegment = useMemo(() => {
    const map = new Map<string, Extract<Segment, { kind: "day" }>>();
    for (const segment of segments) {
      if (segment.kind === "day") map.set(segment.day, segment);
    }
    return map;
  }, [segments]);

  const segmentOfDay = (day: string): Extract<Segment, { kind: "day" }> | null => {
    const hit = daySegment.get(day);
    if (hit) return hit;
    // A day inside a collapsed block maps to the block's start position.
    const segment = segmentAt(segments, xOfDay(segments, day));
    return segment && segment.kind === "day" ? segment : null;
  };

  const nodeWidthFor = (segment: Extract<Segment, { kind: "day" }> | null): number => {
    if (!segment) return 7;
    return isHighlight ? Math.max(segment.width - 20, 70) : 7;
  };

  /* ---- layout ---- */

  const slotHeight = isHighlight ? 52 : 15;
  const cardHeight = 48;

  const rowLayouts = useMemo<RowLayout[]>(() => {
    const out: RowLayout[] = [];
    let yCursor = 0;
    for (const key of rowKeys) {
      const row = key === VIRTUAL_KEY ? null : rows.find((item) => item.project_id === key) ?? null;
      const projectId = row ? row.project_id : null;
      const projectKey = projectId ?? VIRTUAL_KEY;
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
      const boundOwner = new Map<string, Plan>();
      for (const plan of rowPlans) {
        for (const nodeId of plan.node_ids) boundOwner.set(nodeId, plan);
      }
      const nodeCounts = new Map<string, number>();
      for (const plan of rowPlans) {
        let maxPerDay = 0;
        const perDay = new Map<string, number>();
        for (const nodeId of plan.node_ids) {
          const node = nodes.find((item) => item.id === nodeId);
          if (!node) continue;
          if (node.day < plan.date_start || node.day > plan.date_end) continue;
          const count = (perDay.get(node.day) ?? 0) + 1;
          perDay.set(node.day, count);
          if (count > maxPerDay) maxPerDay = count;
        }
        nodeCounts.set(plan.id, maxPerDay);
      }
      const slotHeights: number[] = Array.from({ length: slotCount }, () => PLAN_TITLE_H + 4);
      for (const plan of rowPlans) {
        const slot = slotOf.get(plan.id) ?? 0;
        const height = PLAN_TITLE_H + 4 + (nodeCounts.get(plan.id) ?? 0) * slotHeight;
        if (height > slotHeights[slot]) slotHeights[slot] = height;
      }
      const slotTop: number[] = [];
      let acc = ROW_PAD;
      for (const height of slotHeights) {
        slotTop.push(acc);
        acc += height + PLAN_GAP;
      }
      const planAreaHeight = slotCount > 0 ? acc - ROW_PAD : 0;
      const freeByDay = new Map<string, TimelineNode[]>();
      for (const node of nodes) {
        if (boundOwner.has(node.id)) continue;
        const list = freeByDay.get(node.day) ?? [];
        list.push(node);
        freeByDay.set(node.day, list);
      }
      let maxFree = 0;
      for (const list of freeByDay.values()) maxFree = Math.max(maxFree, list.length);
      const freeAreaTop = ROW_PAD + planAreaHeight;
      const freeAreaHeight = Math.max(FREE_MIN, maxFree * slotHeight + 6);
      const height = freeAreaTop + freeAreaHeight + ROW_PAD;

      const planPlacements: PlanPlacement[] = rowPlans.map((plan) => {
        const left = xOfDay(segments, plan.date_start) + 1;
        const width = Math.max(spanWidth(segments, plan.date_start, plan.date_end) - 2, 16);
        const slot = slotOf.get(plan.id) ?? 0;
        return {
          plan,
          start: plan.date_start,
          end: plan.date_end,
          left,
          width,
          top: slotTop[slot] ?? ROW_PAD,
          height: PLAN_TITLE_H + 4 + (nodeCounts.get(plan.id) ?? 0) * slotHeight,
          slot,
        };
      });
      const plansById = new Map(planPlacements.map((item) => [item.plan.id, item]));

      // Barycenter ordering weights across the whole row.
      const xCenter = new Map<string, number>();
      for (const node of nodes) {
        const segment = segmentOfDay(node.day);
        if (segment) xCenter.set(node.id, segment.x + segment.width / 2);
      }
      const edges: Array<{ from: string; to: string }> = [];
      for (const node of nodes) {
        for (const dep of [...node.deps, ...node.resumes]) {
          if (xCenter.has(dep)) edges.push({ from: dep, to: node.id });
        }
      }
      const weights = neighborBarycenters(edges, xCenter);
      const savedOrder = snapshot?.meta?.[projectKey]?.node_order ?? {};

      const placements: NodePlacement[] = [];
      const planDayIndex = new Map<string, { planId: string; index: number }>();
      const freeDayIndex = new Map<string, number>();
      const sortedDays = [...new Set(nodes.map((node) => node.day))].sort();
      for (const day of sortedDays) {
        const dayNodes = nodes.filter((node) => node.day === day);
        const segment = segmentOfDay(day);
        if (!segment) continue;
        const x = segment.x + segment.width / 2;
        const w = nodeWidthFor(segment);
        const saved = savedOrder[day]?.ids;
        for (const plan of rowPlans) {
          const bound = dayNodes.filter((node) => boundOwner.get(node.id)?.id === plan.id);
          if (bound.length === 0) continue;
          const ordered = orderDayNodes(bound.map((node) => node.id), saved, new Map(bound.map((node) => [node.id, weights.get(node.id) ?? xCenter.get(node.id) ?? 0])));
          const placement = plansById.get(plan.id);
          if (!placement) continue;
          ordered.forEach((nodeId, index) => {
            const node = bound.find((item) => item.id === nodeId);
            if (!node) return;
            placements.push({
              node,
              x,
              y: placement.top + PLAN_TITLE_H + index * slotHeight + slotHeight / 2,
              plan,
              w,
            });
            planDayIndex.set(node.id, { planId: plan.id, index });
          });
        }
        const free = dayNodes.filter((node) => !boundOwner.has(node.id));
        if (free.length > 0) {
          const ordered = orderDayNodes(free.map((node) => node.id), saved, new Map(free.map((node) => [node.id, weights.get(node.id) ?? xCenter.get(node.id) ?? 0])));
          ordered.forEach((nodeId, index) => {
            const node = free.find((item) => item.id === nodeId);
            if (!node) return;
            placements.push({
              node,
              x,
              y: freeAreaTop + 3 + index * slotHeight + slotHeight / 2,
              plan: null,
              w,
            });
            freeDayIndex.set(node.id, index);
          });
        }
      }
      const nodesById = new Map(placements.map((item) => [item.node.id, item]));
      out.push({
        key,
        row,
        projectId,
        top: yCursor,
        height,
        planAreaHeight,
        plans: planPlacements,
        nodes: placements,
        plansById,
        nodesById,
      });
      yCursor += height;
    }
    return out;
  }, [draggingPlan, isHighlight, plansByRow, rowKeys, rows, segments, slotHeight, snapshot]);

  const totalHeight = rowLayouts.reduce((sum, layout) => sum + layout.height, 0);
  const layoutByKey = useMemo(() => new Map(rowLayouts.map((layout) => [layout.key, layout])), [rowLayouts]);
  const nodePlacements = useMemo(() => {
    const map = new Map<string, { projectId: string; node: TimelineNode; x: number; y: number; w: number; plan: Plan | null }>();
    for (const layout of rowLayouts) {
      if (!layout.projectId) continue;
      for (const item of layout.nodes) {
        map.set(`${layout.projectId}:${item.node.id}`, {
          projectId: layout.projectId, node: item.node, x: item.x, y: layout.top + item.y, w: item.w, plan: item.plan,
        });
      }
    }
    return map;
  }, [rowLayouts]);

  /* Nodes with an upstream ancestor before the visible window get a lead-in
   * stub on their left edge, so a chain that starts off-screen still reads
   * as connected to something earlier. */
  const earlierUpstream = useMemo(() => {
    const out = new Set<string>();
    for (const layout of rowLayouts) {
      if (!layout.projectId) continue;
      const dayOf = new Map((layout.row?.nodes ?? []).map((node) => [node.id, node.day]));
      for (const item of layout.nodes) {
        const upstream = [...item.node.deps, ...item.node.resumes];
        if (upstream.some((id) => {
          const day = dayOf.get(id);
          return day !== undefined && day < start;
        })) {
          out.add(`${layout.projectId}:${item.node.id}`);
        }
      }
    }
    return out;
  }, [rowLayouts, start]);

  const todayX = xOfDay(segments, today);
  const todayVisible = today >= start && today <= end;

  /* ---- chain highlight ---- */

  const chain = useMemo(() => {
    if (!hoverNode) return null;
    const row = rows.find((item) => item.project_id === hoverNode.projectId);
    if (!row) return null;
    const byId = new Map(row.nodes.map((node) => [node.id, node]));
    const upstream = new Set<string>();
    const stack = [hoverNode.nodeId];
    while (stack.length > 0) {
      const current = stack.pop()!;
      const node = byId.get(current);
      if (!node) continue;
      for (const dep of [...node.deps, ...node.resumes]) {
        if (!upstream.has(dep)) {
          upstream.add(dep);
          stack.push(dep);
        }
      }
    }
    const downstream = new Set<string>();
    const queue = [hoverNode.nodeId];
    while (queue.length > 0) {
      const current = queue.pop()!;
      for (const node of row.nodes) {
        if (current === hoverNode.nodeId && node.id === hoverNode.nodeId) continue;
        if ([...node.deps, ...node.resumes].includes(current) && !downstream.has(node.id)) {
          downstream.add(node.id);
          queue.push(node.id);
        }
      }
    }
    upstream.delete(hoverNode.nodeId);
    return {
      projectId: hoverNode.projectId,
      focus: hoverNode.nodeId,
      related: new Set([hoverNode.nodeId, ...upstream, ...downstream]),
    };
  }, [hoverNode, rows]);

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
    original: { date_start: string; date_end: string; node_ids: string[] },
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
        await updatePlan(plan, {
          date_start: original.date_start,
          date_end: original.date_end,
          node_ids: original.node_ids,
        });
        if (verticalOrder) {
          await updateTimelineMeta(projectKey, { plan_order: fillPlanOrder(snapshot, projectKey, plansByRow.get(projectKey) ?? []) });
        }
      });
      if (removed.length > 0) onToast(`计划已移动，${removed.length} 个越界节点已自动解绑`);
    }
  };

  /* ---- pointer interactions ---- */

  const plotXOf = (clientX: number): number => {
    const body = bodyRef.current;
    if (!body) return 0;
    const rect = body.getBoundingClientRect();
    return clientX - rect.left - HEAD_WIDTH + (scrollRef.current?.scrollLeft ?? 0);
  };
  const scrollRef = useRef<HTMLDivElement | null>(null);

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
    const grabDay = dayAtX(segments, plotXOf(event.clientX)) ?? plan.date_start;
    const original = { date_start: plan.date_start, date_end: plan.date_end, node_ids: [...plan.node_ids] };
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
        const currentDay = dayAtX(segments, plotXOf(moveEvent.clientX)) ?? grabDay;
        const delta = dayDiff(grabDay, currentDay);
        nextStart = addDays(original.date_start, delta);
        nextEnd = addDays(original.date_end, delta);
        nextDy = dy;
      } else if (mode === "start") {
        const currentDay = dayAtX(segments, plotXOf(moveEvent.clientX)) ?? plan.date_start;
        nextStart = currentDay > original.date_end ? original.date_end : currentDay;
        nextEnd = original.date_end;
      } else {
        const currentDay = dayAtX(segments, plotXOf(moveEvent.clientX), true) ?? plan.date_end;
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
      let verticalOrder: string[] | null = null;
      if (mode === "move" && Math.abs(nextDy) > slotHeight * 0.9) {
        const rowPlans = plansByRow.get(layout.key) ?? [];
        const order = fillPlanOrder(snapshot, layout.key, rowPlans);
        const direction: -1 | 1 = nextDy > 0 ? 1 : -1;
        const index = order.indexOf(plan.id);
        const candidate = order[index + direction];
        if (candidate) {
          const candidatePlan = rowPlans.find((item) => item.id === candidate);
          if (candidatePlan && candidatePlan.date_start <= nextEnd && nextStart <= candidatePlan.date_end) {
            verticalOrder = moveInOrder(order, plan.id, direction);
          }
        }
      }
      void commitPlanDrag(plan, layout.row, original, nextStart, nextEnd, verticalOrder, layout.key);
    };
    window.addEventListener("pointermove", move);
    window.addEventListener("pointerup", up);
  };

  const beginResize = (event: ReactPointerEvent<HTMLDivElement>, layout: RowLayout, placement: PlanPlacement, mode: "start" | "end") =>
    beginPlanDrag(event, layout, placement, mode);

  const beginNodeDrag = (event: ReactPointerEvent<HTMLDivElement>, projectId: string, node: TimelineNode) => {
    if (event.button !== 0) return;
    event.stopPropagation();
    const originY = event.clientY;
    let moved = false;
    let dy = 0;
    const move = (moveEvent: PointerEvent) => {
      dy = moveEvent.clientY - originY;
      if (!moved && Math.abs(dy) < DRAG_SLOP) return;
      moved = true;
      setDraggingNode({ projectId, nodeId: node.id, dy });
    };
    const up = (upEvent: PointerEvent) => {
      window.removeEventListener("pointermove", move);
      window.removeEventListener("pointerup", up);
      window.getSelection()?.removeAllRanges();
      setDraggingNode(null);
      if (!moved) {
        if (highlighted === projectId) setSubject({ kind: "node", projectId, nodeId: node.id });
        return;
      }
      void commitNodeDrop(projectId, node, upEvent.clientX, upEvent.clientY);
    };
    window.addEventListener("pointermove", move);
    window.addEventListener("pointerup", up);
  };

  const commitNodeDrop = async (projectId: string, node: TimelineNode, clientX: number, clientY: number) => {
    const layout = layoutByKey.get(projectId);
    const row = rows.find((item) => item.project_id === projectId);
    if (!layout || !row) return;
    const element = document.elementFromPoint(clientX, clientY);
    const planEl = element?.closest("[data-plan-id]") as HTMLElement | null;
    const freeEl = element?.closest("[data-free-area]");
    const targetPlanId = planEl?.getAttribute("data-plan-id") ?? null;
    const targetPlan = targetPlanId ? plansByRow.get(projectId)?.find((plan) => plan.id === targetPlanId) ?? null : null;
    const isFree = targetPlan === null && !!freeEl;
    const currentPlan = (plansByRow.get(projectId) ?? []).find((plan) => plan.node_ids.includes(node.id)) ?? null;

    // Where the pointer sits, relative to the row's plot top.
    const plotRect = bodyRef.current?.getBoundingClientRect();
    const pointerY = plotRect ? clientY - plotRect.top + (scrollRef.current?.scrollTop ?? 0) - layout.top : 0;
    const siblings = layout.nodes.filter((item) =>
      item.node.day === node.day
      && item.node.id !== node.id
      && ((targetPlan && item.plan?.id === targetPlan.id) || (isFree && item.plan === null)),
    ).sort((a, b) => a.y - b.y);
    const anchor = siblings.find((item) => item.y > pointerY) ?? null;
    const dayIds = layout.nodes
      .filter((item) => item.node.day === node.day && item.node.id !== node.id)
      .sort((a, b) => a.y - b.y)
      .map((item) => item.node.id);
    let newOrder: string[] = [...dayIds];
    if (anchor) {
      newOrder.splice(dayIds.indexOf(anchor.node.id), 0, node.id);
    } else if (siblings.length > 0) {
      newOrder.splice(dayIds.indexOf(siblings[siblings.length - 1].node.id) + 1, 0, node.id);
    } else {
      newOrder.push(node.id);
    }
    const currentOrder = layout.nodes
      .filter((item) => item.node.day === node.day)
      .sort((a, b) => a.y - b.y)
      .map((item) => item.node.id);
    const reordered = newOrder.join("|") !== currentOrder.join("|");

    const needsBind = targetPlan && targetPlan.id !== currentPlan?.id;
    const needsUnbind = isFree && currentPlan !== null;
    if (!needsBind && !needsUnbind && !reordered) return;
    const ok = await mutate(async () => {
      if (needsBind && targetPlan) await bindPlanNodes(targetPlan, [node.id]);
      else if (needsUnbind && currentPlan) await unbindPlanNodes(currentPlan, [node.id]);
      if (reordered) await updateTimelineMeta(projectId, { node_order: { [node.day]: newOrder } });
    }, "移动节点失败");
    if (ok) {
      const label = needsUnbind ? "解绑节点" : needsBind ? "绑定节点" : "调整节点顺序";
      const beforePlanId = currentPlan?.id ?? null;
      const afterPlanId = targetPlan?.id ?? (needsUnbind ? null : currentPlan?.id ?? null);
      pushUndo(label, async () => {
        const fresh = await getTimeline();
        const findPlan = (id: string | null) => fresh.plans.find((plan) => plan.id === id) ?? null;
        if (afterPlanId && afterPlanId !== beforePlanId) {
          const after = findPlan(afterPlanId);
          if (after) await unbindPlanNodes(after, [node.id]);
        }
        if (beforePlanId) {
          const before = findPlan(beforePlanId);
          if (before) await bindPlanNodes(before, [node.id]);
        }
        if (reordered) {
          await updateTimelineMeta(projectId, { node_order: { [node.day]: currentOrder } });
        }
      });
    }
  };

  const beginPortLink = (event: ReactPointerEvent<HTMLDivElement>, planId: string, direction: "up" | "down") => {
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
      const from = all.find((plan) => plan.id === source.fromPlanId);
      const to = all.find((plan) => plan.id === targetId);
      if (!from || !to) return;
      // Drag right→left port: source depends on target. Left→right port: target depends on source.
      const dependent = source.direction === "down" ? from : to;
      const prerequisite = source.direction === "down" ? to : from;
      if (dependent.depends_on.includes(prerequisite.id)) return;
      if (reaches(all, prerequisite.id, dependent.id)) {
        onError("这条依赖会形成环，未连接。");
        return;
      }
      void mutate(() => updatePlan(dependent, { depends_on: [...dependent.depends_on, prerequisite.id] }), "连接计划失败");
    };
    window.addEventListener("pointermove", move);
    window.addEventListener("pointerup", up);
  };

  const reaches = (all: Plan[], from: string, target: string): boolean => {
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

  const beginSelection = (event: ReactPointerEvent<HTMLDivElement>, layout: RowLayout) => {
    if (event.button !== 0) return;
    const target = event.target as HTMLElement;
    if (target.closest("[data-plan-id], [data-node-handle], [data-plan-port], [data-resize-handle], [data-edge]")) return;
    const pointerX = plotXOf(event.clientX);
    const originDay = dayAtX(segments, pointerX);
    if (!originDay) return;
    const originX = event.clientX;
    let moved = false;
    let span: { from: string; to: string } | null = null;
    const move = (moveEvent: PointerEvent) => {
      if (!moved && Math.abs(moveEvent.clientX - originX) < DRAG_SLOP) return;
      moved = true;
      const current = dayAtX(segments, plotXOf(moveEvent.clientX)) ?? originDay;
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
        setSubject(null);
      }
    };
    window.addEventListener("pointermove", move);
    window.addEventListener("pointerup", up);
  };

  /* ---- rendering helpers ---- */

  const openMenu = (event: ReactMouseEvent, projectId: string) => {
    event.preventDefault();
    event.stopPropagation();
    setMenu({ x: event.clientX, y: event.clientY, projectId });
  };

  const openPortLinkMenu = (event: ReactMouseEvent, from: string, to: string) => {
    event.preventDefault();
    event.stopPropagation();
    setEdgeMenu({ from, to, x: event.clientX, y: event.clientY });
  };

  const disconnected = async () => {
    if (!edgeMenu) return;
    const dependent = plans.find((plan) => plan.id === edgeMenu.to);
    setEdgeMenu(null);
    if (!dependent) return;
    await mutate(
      () => updatePlan(dependent, { depends_on: dependent.depends_on.filter((id) => id !== edgeMenu.from) }),
      "断开依赖失败",
    );
  };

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
    onExitHighlight: () => {
      setHighlighted(null);
      setSubject(null);
    },
    onOpenPlan: (planId, from) => setSubject({ kind: "plan", planId, from }),
    onOpenNode: (projectId, nodeId, from) => setSubject({ kind: "node", projectId, nodeId, from }),
  };

  const unwatched = sessions.filter((session) => !session.archived_at && !(watch?.projects ?? []).includes(session.id));

  /* plan dependency edges (positions in the plot coordinate space) */
  const planEdgePaths = useMemo(() => {
    const out: Array<{ from: string; to: string; path: string; midX: number; midY: number }> = [];
    for (const targetPlan of plans) {
      for (const depId of targetPlan.depends_on) {
        const sourcePlan = plans.find((plan) => plan.id === depId);
        if (!sourcePlan) continue;
        const sourceLayout = layoutByKey.get(sourcePlan.project_id ?? VIRTUAL_KEY);
        const targetLayout = layoutByKey.get(targetPlan.project_id ?? VIRTUAL_KEY);
        const sourcePlacement = sourceLayout?.plansById.get(sourcePlan.id);
        const targetPlacement = targetLayout?.plansById.get(targetPlan.id);
        if (!sourceLayout || !targetLayout || !sourcePlacement || !targetPlacement) continue;
        const x1 = HEAD_WIDTH + sourcePlacement.left + sourcePlacement.width;
        const y1 = sourceLayout.top + sourcePlacement.top + PLAN_TITLE_H / 2;
        const x2 = HEAD_WIDTH + targetPlacement.left;
        const y2 = targetLayout.top + targetPlacement.top + PLAN_TITLE_H / 2;
        const bend = Math.max(24, Math.abs(x2 - x1) * 0.4);
        const path = `M ${x1} ${y1} C ${x1 + bend} ${y1}, ${x2 - bend} ${y2}, ${x2} ${y2}`;
        out.push({ from: sourcePlan.id, to: targetPlan.id, path, midX: (x1 + x2) / 2, midY: (y1 + y2) / 2 });
      }
    }
    return out;
  }, [layoutByKey, plans]);

  /* node edges (static thin layer) */
  const nodeEdgePaths = useMemo(() => {
    const out: Array<{ from: string; to: string; key: string; path: string; kind: "dep" | "resume" }> = [];
    for (const layout of rowLayouts) {
      if (!layout.projectId) continue;
      for (const item of layout.nodes) {
        const to = nodePlacements.get(`${layout.projectId}:${item.node.id}`);
        if (!to) continue;
        for (const dep of item.node.deps) {
          const from = nodePlacements.get(`${layout.projectId}:${dep}`);
          if (!from) continue;
          const x1 = HEAD_WIDTH + from.x;
          const y1 = from.y;
          const x2 = HEAD_WIDTH + to.x;
          const y2 = to.y;
          const bend = Math.max(10, Math.abs(x2 - x1) * 0.35);
          out.push({
            from: dep, to: item.node.id, kind: "dep", key: `${dep}->${item.node.id}`,
            path: `M ${x1} ${y1} C ${x1 + bend} ${y1}, ${x2 - bend} ${y2}, ${x2} ${y2}`,
          });
        }
        for (const dep of item.node.resumes) {
          const from = nodePlacements.get(`${layout.projectId}:${dep}`);
          if (!from) continue;
          const x1 = HEAD_WIDTH + from.x;
          const y1 = from.y;
          const x2 = HEAD_WIDTH + to.x;
          const y2 = to.y;
          const bend = Math.max(10, Math.abs(x2 - x1) * 0.35);
          out.push({
            from: dep, to: item.node.id, kind: "resume", key: `r:${dep}->${item.node.id}`,
            path: `M ${x1} ${y1} C ${x1 + bend} ${y1}, ${x2 - bend} ${y2}, ${x2} ${y2}`,
          });
        }
      }
    }
    return out;
  }, [nodePlacements, rowLayouts]);

  const hoverCard = hoverNode && !isHighlight
    ? nodePlacements.get(`${hoverNode.projectId}:${hoverNode.nodeId}`)
    : null;

  /* ---- render ---- */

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
                + (snapped === scale ? "bg-surface-raised text-ink-strong shadow-card" : "text-ink-muted hover:text-ink")
              }
            >
              {SCALE_LABEL[scale]}
            </button>
          ))}
        </div>
        <label className="flex items-center gap-2" title="拖动调整可见天数">
          <input
            type="range" min={0} max={1} step={0.001}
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
        {isHighlight && (
          <span className="rounded-full border border-brand/50 bg-brand-soft px-2 py-0.5 text-[11.5px] font-medium text-brand-ink">
            聚焦：{highlightedRow?.name || "未命名"} · Esc 退出
          </span>
        )}
        <div className="flex-1" />
        <AddProject unwatched={unwatched} disabled={!watch} onAdd={addProject} open={addOpen} onOpenChange={setAddOpen} />
      </div>

      <div
        ref={scrollRef}
        className="relative min-h-0 flex-1 overflow-auto"
        style={{ paddingRight: subject ? "min(360px, 100vw)" : 0, transition: "padding-right var(--dur-modal) var(--ease-out)" }}
        onContextMenu={(event) => {
          if (!(event.target as HTMLElement).closest("[data-row-head]")) event.preventDefault();
        }}
      >
        <div ref={bodyRef} className="relative min-w-max" style={{ width: HEAD_WIDTH + plotWidth }}>
          {/* axis */}
          <div className="sticky top-0 z-30 flex border-b border-line bg-surface/95 backdrop-blur" style={{ height: AXIS_HEIGHT }}>
            <div className="sticky left-0 z-40 flex-none border-r border-line bg-surface" style={{ width: HEAD_WIDTH }} />
            <div className="relative" style={{ width: plotWidth }}>
              {segments.map((segment) => {
                if (segment.kind === "collapsed") {
                  return (
                    <button
                      key={segment.key}
                      type="button"
                      title={`${formatDay(segment.start)} – ${formatDay(segment.end)} · 点击展开`}
                      onClick={() => setExpandedBlocks((current) => new Set([...current, segment.key]))}
                      className="absolute top-1/2 flex h-[20px] -translate-y-1/2 items-center justify-center gap-1 rounded-[5px] border border-dashed border-line-strong bg-surface-sunken text-[10px] text-ink-muted hover:text-ink"
                      style={{ left: segment.x + 2, width: segment.width - 4 }}
                    >
                      ⋯
                    </button>
                  );
                }
                const showLabel = segment.width >= 28 || segment.day === today || segment.day.endsWith("-01");
                return (
                  <span
                    key={segment.day}
                    className={
                      "absolute top-1/2 z-[1] -translate-y-1/2 whitespace-nowrap text-[10.5px] "
                      + (segment.day === today ? "font-semibold text-brand" : segment.day.endsWith("-01") ? "font-medium text-ink" : "text-ink-subtle")
                    }
                    style={{ left: segment.x + 3 }}
                  >
                    {showLabel ? (segment.day.endsWith("-01") ? shortDay(segment.day) : segment.day.slice(8).replace(/^0/, "")) : ""}
                  </span>
                );
              })}
              {activeDays && isHighlight && (
                <span className="pointer-events-none absolute inset-y-0" style={{ left: 0, width: plotWidth }} />
              )}
            </div>
          </div>

          {/* rows */}
          <div className="relative" style={{ minHeight: totalHeight }}>
            {rowLayouts.map((layout) => {
              const isVirtual = layout.projectId === null;
              const dimmed = isHighlight && highlighted !== layout.projectId && !isVirtual;
              const rowPlans = layout.plans;
              const selectionHere = selection && selection.projectKey === layout.key ? selection : null;
              return (
                <div
                  key={layout.key}
                  className="relative border-b border-line/60"
                  style={{ height: layout.height }}
                >
                  <div className="flex h-full">
                    <div
                      data-row-head
                      className={
                        "sticky left-0 z-20 flex h-full flex-none items-start gap-2 border-r border-line bg-surface pl-3 pr-2 pt-2 select-none "
                        + (isVirtual ? "bg-surface-sunken/60" : "")
                      }
                      style={{ width: HEAD_WIDTH }}
                      onContextMenu={(event) => {
                        if (layout.projectId) openMenu(event, layout.projectId);
                      }}
                    >
                      {layout.row ? (
                        <button
                          type="button"
                          className="flex min-w-0 flex-1 items-center gap-2 text-left"
                          onClick={() => {
                            if (highlighted === layout.projectId) {
                              setHighlighted(null);
                              setSubject(null);
                            } else {
                              setHighlighted(layout.projectId);
                              setSubject({ kind: "project", projectId: layout.projectId! });
                            }
                          }}
                          title="点击展开聚焦，再点或按 Esc 退出"
                        >
                          <ProjectGlyph icon={layout.row.icon} size={28} className={layout.row.bound_here ? "" : "opacity-60"} />
                          <span className="min-w-0">
                            <span className="block truncate text-[13px] font-medium text-ink-strong">{layout.row.name || "未命名"}</span>
                            <span className="block truncate text-[10.5px] text-ink-muted">
                              {layout.row.nodes.length} 个节点{(layout.row.lanes.length + layout.row.hidden_lanes.length) > 0 ? ` · ${layout.row.lanes.length + layout.row.hidden_lanes.length} 个方向` : ""}
                              {rowPlans.length > 0 ? ` · ${rowPlans.length} 个计划` : ""}
                            </span>
                          </span>
                        </button>
                      ) : (
                        <div className="min-w-0 flex-1 pt-0.5">
                          <span className="block truncate text-[13px] font-medium text-ink-muted">全局 / 未归属计划</span>
                          <span className="block truncate text-[10.5px] text-ink-subtle">无项目 · 可稍后归属</span>
                        </div>
                      )}
                    </div>

                    <div
                      className={"relative" + (dimmed ? " opacity-45" : "")}
                      style={{ width: plotWidth, transition: "opacity var(--dur-base) var(--ease-out)" }}
                      onPointerDown={(event) => beginSelection(event, layout)}
                      onDoubleClick={(event) => {
                        const target = event.target as HTMLElement;
                        if (target.closest("[data-plan-id], [data-node-handle]")) return;
                        const day = dayAtX(segments, plotXOf(event.clientX));
                        if (day) void createPlanOnRange(layout.projectId, day, day);
                      }}
                    >
                      {/* day dividers */}
                      {segments.filter((segment) => segment.kind === "day").map((segment) => (
                        <span
                          key={`div-${segment.day}`}
                          aria-hidden="true"
                          className={"pointer-events-none absolute inset-y-0 w-px " + ((segment as Extract<Segment, { kind: "day" }>).day === today ? "bg-brand/40" : "bg-line/60")}
                          style={{ left: (segment as Extract<Segment, { kind: "day" }>).x }}
                        />
                      ))}
                      {segments.filter((segment) => segment.kind === "collapsed").map((segment) => (
                        <span
                          key={`band-${segment.key}`}
                          aria-hidden="true"
                          className="pointer-events-none absolute inset-y-0 border-x border-dashed border-line bg-surface-sunken/40"
                          style={{ left: segment.x, width: segment.width }}
                        />
                      ))}

                      {/* selection highlight */}
                      {selectionHere && (
                        <span
                          className="pointer-events-none absolute inset-y-1 z-[1] rounded-[4px] border border-brand/60 bg-brand/15"
                          style={{
                            left: xOfDay(segments, selectionHere.from),
                            width: spanWidth(segments, selectionHere.from, selectionHere.to),
                          }}
                        />
                      )}

                      {/* free node area (drop target) */}
                      <div
                        data-free-area
                        className="absolute left-0"
                        style={{ top: ROW_PAD + layout.planAreaHeight, height: layout.height - ROW_PAD - layout.planAreaHeight - ROW_PAD, width: plotWidth }}
                      />

                      {/* plans */}
                      {rowPlans.map((placement) => {
                        const plan = placement.plan;
                        const isDragging = draggingPlan?.planId === plan.id;
                        const selected = subject?.kind === "plan" && subject.planId === plan.id;
                        return (
                          <div
                            key={plan.id}
                            data-plan-id={plan.id}
                            className={
                              "group absolute z-[2] rounded-[7px] border bg-surface-raised/80 select-none "
                              + (selected ? "border-brand shadow-[0_0_0_1px_rgb(var(--brand))] " : "border-line-strong/40 ")
                              + (plan.project_id === null ? "border-dashed " : "")
                              + (isDragging ? "shadow-[0_8px_20px_rgb(var(--shadow)/0.18)]" : "")
                            }
                            style={{
                              left: placement.left,
                              width: placement.width,
                              top: placement.top,
                              height: Math.max(placement.height, PLAN_TITLE_H + 4),
                              transition: isDragging ? "none" : "left 160ms var(--ease-out), width 160ms var(--ease-out), top 160ms var(--ease-out), height 160ms var(--ease-out)",
                            }}
                            onPointerDown={(event) => {
                              event.stopPropagation();
                              beginPlanDrag(event, layout, placement, "move");
                            }}
                            onClick={(event) => {
                              event.stopPropagation();
                              setSubject({ kind: "plan", planId: plan.id });
                            }}
                            onDoubleClick={(event) => event.stopPropagation()}
                            title={plan.title}
                          >
                            <div className="flex items-center gap-1 px-1.5 pt-[3px]">
                              <span className="min-w-0 flex-1 truncate text-[11px] font-medium text-ink-strong">{plan.title}</span>
                              {plan.node_ids.length > 0 && (
                                <span className="flex-none text-[10px] tabular-nums text-ink-subtle">{plan.node_ids.length}</span>
                              )}
                            </div>
                            {/* resize handles */}
                            <div
                              data-resize-handle
                              className="absolute inset-y-0 left-0 z-[3] w-[5px] cursor-ew-resize"
                              onPointerDown={(event) => beginResize(event, layout, placement, "start")}
                              onClick={(event) => event.stopPropagation()}
                            />
                            <div
                              data-resize-handle
                              className="absolute inset-y-0 right-0 z-[3] w-[5px] cursor-ew-resize"
                              onPointerDown={(event) => beginResize(event, layout, placement, "end")}
                              onClick={(event) => event.stopPropagation()}
                            />
                            {/* ports */}
                            <div
                              data-plan-port
                              className="absolute -right-[5px] top-[7px] z-[4] h-[10px] w-[10px] cursor-crosshair rounded-full border-2 border-surface-raised opacity-0 transition-opacity duration-100 group-hover:opacity-100"
                              style={{ background: "rgb(var(--brand))" }}
                              onPointerDown={(event) => beginPortLink(event, plan.id, "down")}
                              onClick={(event) => event.stopPropagation()}
                              title="拖到另一个计划，建立依赖"
                            />
                            <div
                              data-plan-port
                              className="absolute -left-[5px] top-[7px] z-[4] h-[10px] w-[10px] cursor-crosshair rounded-full border-2 border-surface-raised opacity-0 transition-opacity duration-100 group-hover:opacity-100"
                              style={{ background: "rgb(var(--brand))" }}
                              onPointerDown={(event) => beginPortLink(event, plan.id, "up")}
                              onClick={(event) => event.stopPropagation()}
                              title="从另一个计划连到这里"
                            />
                          </div>
                        );
                      })}

                      {/* nodes */}
                      {layout.nodes.map((item) => {
                        const node = item.node;
                        const color = laneColorValue(node.lane_color, node.planspace_id);
                        const live = isLiveState(node.state);
                        const waiting = isWaitingState(node.state);
                        const isDragged = draggingNode?.nodeId === node.id;
                        const highlightHere = chain && chain.projectId === layout.projectId && chain.related.has(node.id);
                        const dimNode = chain && chain.projectId === layout.projectId && !chain.related.has(node.id);
                        const inOutId = !!draggingPlan && draggingPlan.projectKey === layout.key && itemsOut(layout, draggingPlan).has(node.id);
                        const nodeKey = layout.projectId ? `${layout.projectId}:${node.id}` : node.id;
                        if (isHighlight) {
                          return (
                            <div
                              key={node.id}
                              data-node-handle
                              className={
                                "absolute z-[5] flex cursor-pointer select-none gap-1.5 overflow-hidden rounded-[7px] border bg-surface-raised px-1.5 py-[5px] shadow-[0_1px_2px_rgb(var(--shadow)/0.10)] transition-[border-color,box-shadow] duration-100 "
                                + (highlightHere ? "border-brand " : "border-line ")
                                + (dimNode ? "opacity-40 " : "")
                                + (inOutId ? "ring-2 ring-state-error " : "")
                              }
                              style={{
                                left: item.x - item.w / 2,
                                width: item.w,
                                height: cardHeight,
                                top: item.y - cardHeight / 2 + (isDragged ? draggingNode!.dy : 0),
                                transition: isDragged ? "none" : undefined,
                                pointerEvents: isDragged ? "none" : undefined,
                                cursor: isDragged ? "grabbing" : "grab",
                              }}
                              onPointerDown={(event) => beginNodeDrag(event, layout.projectId!, node)}
                              onMouseEnter={() => setHoverNode({ projectId: layout.projectId!, nodeId: node.id })}
                              onMouseLeave={() => setHoverNode(null)}
                              onClick={(event) => event.stopPropagation()}
                              title={node.preview || "（无摘要）"}
                            >
                              {earlierUpstream.has(`${layout.projectId}:${node.id}`) && (
                                <span
                                  title="有更早的上游"
                                  className="pointer-events-none absolute -left-[14px] top-1/2 h-[2px] w-[12px] -translate-y-1/2 rounded-full bg-ink/30"
                                />
                              )}
                              <span className="mt-[2px] h-[calc(100%-4px)] w-[3px] flex-none rounded-full" style={{ background: color }} />
                              <span className="min-w-0 flex-1">
                                <span className="line-clamp-3 text-[11px] leading-[1.35] text-ink-strong">{node.preview || "（无摘要）"}</span>
                              </span>
                              {(live || waiting) && (
                                <span className={"absolute right-1.5 top-1.5 h-1.5 w-1.5 rounded-full " + (waiting ? "bg-state-waiting" : "bg-blue-500")} />
                              )}
                            </div>
                          );
                        }
                        return (
                          <div
                            key={nodeKey}
                            data-node-handle
                            className={
                              "absolute z-[5] -translate-x-1/2 -translate-y-1/2 cursor-pointer rounded-full "
                              + (isDragged ? "z-30" : "")
                            }
                            style={{
                              left: item.x,
                              width: 14,
                              height: 14,
                              display: "grid",
                              placeItems: "center",
                              top: item.y + (isDragged ? draggingNode!.dy : 0),
                              transition: isDragged ? "none" : "left 160ms var(--ease-out), top 160ms var(--ease-out)",
                              cursor: isDragged ? "grabbing" : "grab",
                            }}
                            onPointerDown={(event) => beginNodeDrag(event, layout.projectId!, node)}
                            onMouseEnter={() => setHoverNode({ projectId: layout.projectId!, nodeId: node.id })}
                            onMouseLeave={() => setHoverNode(null)}
                            title={node.preview || "（无摘要）"}
                          >
                            {earlierUpstream.has(`${layout.projectId}:${node.id}`) && (
                              <span
                                title="有更早的上游"
                                className="pointer-events-none absolute right-[11px] top-1/2 h-[1.5px] w-[8px] -translate-y-1/2 rounded-full bg-ink/30"
                              />
                            )}
                            <span
                              className="block rounded-full"
                              style={{
                                width: 7,
                                height: 7,
                                background: color,
                                opacity: dimNode ? 0.18 : 1,
                                boxShadow: inOutId
                                  ? "0 0 0 2px rgb(var(--state-error, 180 50 40))"
                                  : live
                                    ? (waiting ? "0 0 0 2.5px rgb(198 140 46 / .55)" : "0 0 0 2.5px rgb(59 130 246 / .55)")
                                    : undefined,
                              }}
                            />
                            {(live || waiting) && (
                              <span
                                className={"pointer-events-none absolute inset-0 animate-pulse rounded-full ring-2 " + (waiting ? "ring-state-waiting/50" : "ring-blue-400/50")}
                              />
                            )}
                            {highlightHere && (
                              <span className="pointer-events-none absolute inset-0 rounded-full ring-2 ring-brand/70" />
                            )}
                          </div>
                        );
                      })}

                      {/* drag preview hint: nodes that fall out */}
                      {draggingPlan && draggingPlan.projectKey === layout.key && (
                        <div className="pointer-events-none absolute inset-x-0 top-0 h-full" />
                      )}
                    </div>
                  </div>
                </div>
              );
            })}

            {/* plan dependency edges + node edges overlay */}
            <svg
              className="pointer-events-none absolute left-0 top-0 z-[10]"
              width={HEAD_WIDTH + plotWidth}
              height={Math.max(totalHeight, 1)}
              style={{ overflow: "visible" }}
            >
              {nodeEdgePaths.map((edge) => {
                const active = chain && chain.projectId && (edge.from === chain.focus || edge.to === chain.focus || (chain.related.has(edge.from) && chain.related.has(edge.to)));
                return (
                  <path
                    key={edge.key}
                    d={edge.path}
                    fill="none"
                    stroke={active ? "rgb(var(--brand))" : "rgb(var(--ink-subtle, 140 135 128))"}
                    strokeWidth={active ? 1.6 : 1}
                    strokeOpacity={active ? 0.95 : chain ? 0.08 : 0.28}
                    strokeDasharray={edge.kind === "resume" ? "3 3" : undefined}
                  />
                );
              })}
              {planEdgePaths.map((edge) => (
                <path
                  key={`${edge.from}->${edge.to}`}
                  d={edge.path}
                  fill="none"
                  stroke="rgb(var(--ink-strong))"
                  strokeOpacity={0.55}
                  strokeWidth={1.5}
                  markerEnd="url(#tl-arrow)"
                />
              ))}
              <defs>
                <marker id="tl-arrow" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
                  <path d="M 0 0 L 10 5 L 0 10 z" fill="rgb(var(--ink-strong))" fillOpacity="0.65" />
                </marker>
              </defs>
            </svg>

            {/* plan edge hit targets + disconnect × */}
            {planEdgePaths.map((edge) => (
              <button
                key={`hit-${edge.from}->${edge.to}`}
                type="button"
                data-edge
                title="点击断开这条依赖"
                aria-label="断开计划依赖"
                className="absolute z-[12] grid h-5 w-5 -translate-x-1/2 -translate-y-1/2 place-items-center rounded-full border border-line bg-surface-raised text-[11px] text-ink-muted opacity-0 shadow-card transition-opacity duration-100 hover:opacity-100"
                style={{ left: edge.midX, top: edge.midY }}
                onContextMenu={(event) => openPortLinkMenu(event, edge.from, edge.to)}
                onClick={(event) => {
                  event.stopPropagation();
                  const dependent = plans.find((plan) => plan.id === edge.to);
                  if (!dependent) return;
                  void mutate(
                    () => updatePlan(dependent, { depends_on: dependent.depends_on.filter((id) => id !== edge.from) }),
                    "断开依赖失败",
                  );
                }}
              >
                ×
              </button>
            ))}

            {/* today line */}
            {todayVisible && (
              <span
                className="pointer-events-none absolute top-0 z-[6] w-px bg-brand/60"
                style={{ left: HEAD_WIDTH + todayX + (daySegment.get(today)?.width ?? 36) / 2, height: totalHeight }}
              />
            )}

            {/* linking preview line */}
            {linking && (
              <svg className="pointer-events-none fixed inset-0 z-[70]" width="100%" height="100%">
                <line
                  x1={linking.x1} y1={linking.y1}
                  x2={linking.x2} y2={linking.y2}
                  stroke="rgb(var(--brand))" strokeWidth={1.6} strokeDasharray="4 3"
                />
              </svg>
            )}
          </div>
        </div>

        {loading && !snapshot && <div className="py-16 text-center text-[12px] text-ink-muted">Loading…</div>}
        {!loading && snapshot && rows.length === 0 && (
          <div className="px-8 py-16 text-center text-[13px] text-ink-muted">
            时间线上还没有项目。用右上角「添加项目」把项目加进来；也可以在底部虚拟行先排计划。
          </div>
        )}

        <div className="px-6 py-3 text-[11px] text-ink-subtle">
          行内空白处拖动框选日期新建计划 · 双击空白建单日计划 · 点击项目名聚焦/退出聚焦 ·
          拖计划边缘改日期、拖主体平移，上下拖交换叠放 · 拖节点（仅纵向）绑定到计划或拖回自由区 · 右键项目名移除/排序
        </div>
      </div>

      {/* hover preview card (overview) */}
      {hoverCard && chain && (
        <div className="pointer-events-none absolute bottom-14 left-4 z-[45] w-[280px] rounded-[10px] border border-line bg-surface-raised p-3 text-[12px] shadow-[0_10px_30px_rgb(var(--shadow)/0.18)]">
          <div className="mb-1 flex items-center gap-1.5">
            <span className="inline-block h-2.5 w-2.5 rounded-full" style={{ background: laneColorValue(hoverCard.node.lane_color, hoverCard.node.planspace_id) }} />
            <span className="text-ink-subtle">{formatDay(hoverCard.node.day, true)}</span>
            <span className="ml-auto text-ink-muted">{nodeStateText(hoverCard.node.state)}</span>
          </div>
          <div className="line-clamp-4 text-[12.5px] leading-snug text-ink-strong">{hoverCard.node.preview || "（无摘要）"}</div>
          {hoverCard.plan && (
            <div className="mt-1.5 text-[11px] text-ink-subtle">计划：{hoverCard.plan.title}</div>
          )}
        </div>
      )}

      {/* undo bar */}
      {undoStack.length > 0 && (
        <div className="absolute bottom-4 left-1/2 z-[35] flex -translate-x-1/2 items-center gap-2 rounded-full border border-line bg-surface-raised px-3 py-1.5 text-[12px] shadow-[0_8px_24px_rgb(var(--shadow)/0.18)]">
          <span className="text-ink-muted">最近操作：{undoStack[undoStack.length - 1].label}</span>
          <button type="button" className="inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-ink hover:bg-surface-sunken" onClick={() => void runUndo()}>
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
            if (highlighted === menu.projectId) {
              setHighlighted(null);
              setSubject(null);
            }
            setMenu(null);
          }}
          onClose={() => setMenu(null)}
        />
      )}
      {edgeMenu && (
        <div className="fixed inset-0 z-[60]" onPointerDown={() => setEdgeMenu(null)}>
          <button
            type="button"
            className="absolute rounded-[9px] border border-line bg-surface-raised px-3 py-1.5 text-[12px] text-ink shadow-card hover:border-line-strong"
            style={{ left: Math.min(edgeMenu.x, window.innerWidth - 160), top: Math.min(edgeMenu.y, window.innerHeight - 60) }}
            onClick={() => void disconnected()}
          >
            断开这条依赖
          </button>
        </div>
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
      <button type="button" className={TOOL + " gap-1 px-2.5"} onClick={() => onOpenChange(!open)} disabled={disabled}>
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
