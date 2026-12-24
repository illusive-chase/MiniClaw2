/* Pure layout and graph math for the timeline canvas:
 * - Infinite overview camera projection (day <-> screen X, cursor-anchored zoom)
 * - Elastic highlight columns (wide active days, narrow plan/today days, folded
 *   interior idle gaps, infinite uncollapsed past/future wings)
 * - Transitive reduction of node dependency graphs (drops A->C when A->B->C)
 * - Plan stacking slots, topological + upstream-Y per-day node ordering
 * - Geometry-aware SVG edge routing for both node and plan dependencies
 *
 * Pure TypeScript with no React or DOM, so every rule is unit-testable.
 */
import { addDays, dayDiff, type Plan } from "./timeline";

export const WIDE_MIN = 188;
export const WIDE_MAX = 244;
export const NARROW_WIDTH = 42;
export const WING_DAY_WIDTH = 44;
export const COLLAPSED_WIDTH = 64;
export const COLLAPSE_MIN_RUN = 3;

/** Today sits at 65% from the left edge at rest (past-heavy history view). */
export const OVERVIEW_ANCHOR_RATIO = 0.65;

export type DaySegment = {
  kind: "day";
  day: string;
  x: number;
  width: number;
  /** A day with nodes in the highlighted project gets a wide card column. */
  wide: boolean;
};

export type CollapsedSegment = {
  kind: "collapsed";
  key: string;
  start: string;
  end: string;
  days: string[];
  x: number;
  width: number;
};

export type Segment = DaySegment | CollapsedSegment;

export type ReducedEdge = {
  from: string;
  to: string;
  kind: "dep" | "resume";
};

export type NodeBox = {
  x: number;
  y: number;
  width: number;
  height: number;
};

export type ForestInfo = {
  /** Maps every visible node id to its weakly connected component id. */
  componentOf: Map<string, string>;
  /** Consistent project-wide chronological rank of each component. */
  componentRank: Map<string, number>;
};

export type NonInterleavingDropResult = {
  /** Final non-interleaved node order inside the target container on that day. */
  nextIds: string[];
  /** Visual Y coordinate (relative to row top) of the snap indicator line. */
  snapY: number;
  /** Node ids moving together (single node for intra-tree reorder, or whole
   * tree block when crossing another tree). */
  movingBlockIds: string[];
  /** True when the drop reorders/moves an entire tree block across other trees. */
  isTreeMove: boolean;
};

/* ---- infinite overview camera math ---- */

/** Left edge (in viewport plot px) of `day` under an infinite linear axis.
 * `panDays === 0` centers `today` at `OVERVIEW_ANCHOR_RATIO * viewportWidth`. */
export function overviewDayX(
  day: string,
  today: string,
  panDays: number,
  dayWidth: number,
  viewportWidth: number,
): number {
  const anchorX = viewportWidth * OVERVIEW_ANCHOR_RATIO;
  return anchorX + (dayDiff(today, day) - panDays) * dayWidth - dayWidth / 2;
}

/** Calendar day landing under viewport plot coordinate `x`. */
export function overviewDayAtX(
  x: number,
  today: string,
  panDays: number,
  dayWidth: number,
  viewportWidth: number,
): string {
  const anchorX = viewportWidth * OVERVIEW_ANCHOR_RATIO;
  const offset = Math.floor((x - anchorX) / Math.max(dayWidth, 0.001) + panDays + 0.5);
  return addDays(today, offset);
}

/** Exact visible calendar days covering `[0, viewportWidth]` plus overscan. */
export function overviewVisibleDays(
  today: string,
  panDays: number,
  dayWidth: number,
  viewportWidth: number,
  overscan = 4,
): { start: string; end: string; days: string[] } {
  const safeWidth = Math.max(dayWidth, 1);
  const anchorX = viewportWidth * OVERVIEW_ANCHOR_RATIO;
  const firstOffset = Math.floor((0 - anchorX) / safeWidth + panDays + 0.5) - overscan;
  const lastOffset = Math.ceil((viewportWidth - anchorX) / safeWidth + panDays + 0.5) + overscan;
  const count = Math.max(1, lastOffset - firstOffset + 1);
  const start = addDays(today, firstOffset);
  const days = Array.from({ length: count }, (_, index) => addDays(start, index));
  return { start, end: days[days.length - 1], days };
}

/** Keep the fractional day under `cursorX` stationary across a zoom change. */
export function zoomOverviewAroundX(
  panDays: number,
  oldDayWidth: number,
  newDayWidth: number,
  cursorX: number,
  viewportWidth: number,
): number {
  if (oldDayWidth <= 0 || newDayWidth <= 0) return panDays;
  const anchorX = viewportWidth * OVERVIEW_ANCHOR_RATIO;
  const dayUnderCursor = panDays + (cursorX - anchorX) / oldDayWidth;
  return dayUnderCursor - (cursorX - anchorX) / newDayWidth;
}

/* ---- column layout ---- */

/** Overview helper: every day the same width across the plot. */
export function equalColumns(days: string[], plotWidth: number): Segment[] {
  const width = Math.max(plotWidth / Math.max(days.length, 1), 4);
  return days.map((day, index) => ({
    kind: "day", day, x: index * width, width, wide: false,
  }));
}

export function collapsedKey(start: string, end: string): string {
  return `${start}~${end}`;
}

/** Highlight: days with nodes in the highlighted project get wide card columns
 * (WIDE_MIN–WIDE_MAX); days without nodes covered by a plan or today are
 * narrow; interior runs of >= COLLAPSE_MIN_RUN idle days fold into one
 * collapsed block.
 *
 * When `collapseWings` is false (infinite-map highlight mode), idle days
 * before the first or after the last active/plan/today day stay as real
 * calendar columns so the track naturally fills the whole viewport and lets
 * the user pan infinitely or drag-create plans on future dates. */
export function elasticColumns(
  days: string[],
  options: {
    active: Set<string>;
    covered: Set<string>;
    today: string;
    expanded: Set<string>;
    available: number;
    collapseWings?: boolean;
  },
): { segments: Segment[]; width: number } {
  const { active, covered, today, expanded, available, collapseWings = true } = options;
  type Slot =
    | { kind: "day"; day: string; wide: boolean; wing?: boolean }
    | { kind: "collapsed"; start: string; end: string; days: string[] };

  let firstContent = -1;
  let lastContent = -1;
  if (!collapseWings) {
    for (let i = 0; i < days.length; i += 1) {
      const d = days[i];
      if (active.has(d) || covered.has(d) || d === today) {
        if (firstContent === -1) firstContent = i;
        lastContent = i;
      }
    }
  }

  const slots: Slot[] = [];
  let index = 0;
  while (index < days.length) {
    const day = days[index];
    if (active.has(day)) {
      slots.push({ kind: "day", day, wide: true });
      index += 1;
      continue;
    }
    if (covered.has(day) || day === today) {
      slots.push({ kind: "day", day, wide: false });
      index += 1;
      continue;
    }
    if (!collapseWings && (firstContent === -1 || index < firstContent || index > lastContent)) {
      slots.push({ kind: "day", day, wide: false, wing: true });
      index += 1;
      continue;
    }
    let runEnd = index;
    while (runEnd < days.length) {
      const current = days[runEnd];
      if (active.has(current) || covered.has(current) || current === today) break;
      if (!collapseWings && (firstContent === -1 || runEnd < firstContent || runEnd > lastContent)) break;
      runEnd += 1;
    }
    const run = days.slice(index, runEnd);
    const key = collapsedKey(run[0], run[run.length - 1]);
    if (run.length >= COLLAPSE_MIN_RUN && !expanded.has(key)) {
      slots.push({ kind: "collapsed", start: run[0], end: run[run.length - 1], days: run });
    } else {
      for (const idle of run) slots.push({ kind: "day", day: idle, wide: false });
    }
    index = runEnd;
  }

  const wideCount = slots.filter((slot) => slot.kind === "day" && slot.wide).length;
  // Only count the interior content span when sizing wide columns so the
  // infinite past/future wings do not starve active days down to WIDE_MIN.
  const interiorFixed = slots.reduce((sum, slot) => {
    if (slot.kind === "collapsed") return sum + COLLAPSED_WIDTH;
    if (slot.wide || slot.wing) return sum;
    return sum + NARROW_WIDTH;
  }, 0);
  let wideWidth = 0;
  if (wideCount > 0) {
    const share = Math.floor((available - interiorFixed) / wideCount);
    wideWidth = Math.max(WIDE_MIN, Math.min(WIDE_MAX, share));
  }

  const segments: Segment[] = [];
  let x = 0;
  for (const slot of slots) {
    if (slot.kind === "collapsed") {
      segments.push({
        kind: "collapsed",
        key: collapsedKey(slot.start, slot.end),
        start: slot.start,
        end: slot.end,
        days: slot.days,
        x,
        width: COLLAPSED_WIDTH,
      });
      x += COLLAPSED_WIDTH;
    } else {
      const width = slot.wide ? wideWidth : slot.wing ? WING_DAY_WIDTH : NARROW_WIDTH;
      segments.push({ kind: "day", day: slot.day, x, width, wide: slot.wide });
      x += width;
    }
  }
  return { segments, width: x };
}

/** The segment covering a plot x coordinate, or the nearest one at the edge. */
export function segmentAt(segments: Segment[], x: number): Segment | null {
  if (segments.length === 0) return null;
  for (const segment of segments) {
    if (x >= segment.x && x < segment.x + segment.width) return segment;
  }
  return x < segments[0].x ? segments[0] : segments[segments.length - 1];
}

function segmentStartDay(segment: Segment): string {
  return segment.kind === "day" ? segment.day : segment.start;
}

function segmentEndDay(segment: Segment): string {
  return segment.kind === "day" ? segment.day : segment.end;
}

/** The day a plot x lands on; extrapolates linearly past either end of the
 * segments array so coordinates never clamp onto day 0. */
export function dayAtX(segments: Segment[], x: number, end = false): string | null {
  if (segments.length === 0) return null;
  const first = segments[0];
  if (x < first.x) {
    const unit = first.kind === "day" ? Math.max(first.width, 1) : WING_DAY_WIDTH;
    const step = Math.floor((x - first.x) / unit);
    return addDays(segmentStartDay(first), step);
  }
  const last = segments[segments.length - 1];
  if (x >= last.x + last.width) {
    const unit = last.kind === "day" ? Math.max(last.width, 1) : WING_DAY_WIDTH;
    const step = Math.floor((x - (last.x + last.width)) / unit) + 1;
    return addDays(segmentEndDay(last), step);
  }
  const segment = segmentAt(segments, x);
  if (!segment) return null;
  if (segment.kind === "day") return segment.day;
  return end ? segment.end : segment.start;
}

/** X position of a day's left edge within the given segments. Days outside
 * the segment range extrapolate cleanly instead of piling onto the edges. */
export function xOfDay(segments: Segment[], day: string): number {
  if (segments.length === 0) return 0;
  const first = segments[0];
  const firstDay = segmentStartDay(first);
  if (day < firstDay) {
    const unit = first.kind === "day" ? Math.max(first.width, 1) : WING_DAY_WIDTH;
    return first.x + dayDiff(firstDay, day) * unit;
  }
  for (const segment of segments) {
    if (segment.kind === "day") {
      if (segment.day === day || segment.day > day) return segment.x;
    } else {
      if (day <= segment.end) return segment.x;
    }
  }
  const last = segments[segments.length - 1];
  const lastDay = segmentEndDay(last);
  const unit = last.kind === "day" ? Math.max(last.width, 1) : WING_DAY_WIDTH;
  return last.x + last.width + Math.max(0, dayDiff(lastDay, day) - 1) * unit;
}

/** Visual center X of a day: centered in its day column or collapsed block,
 * or extrapolated cleanly when beyond the segment range. */
export function centerXOfDay(segments: Segment[], day: string): number {
  if (segments.length === 0) return 0;
  const first = segments[0];
  const firstDay = segmentStartDay(first);
  if (day < firstDay) {
    const unit = first.kind === "day" ? Math.max(first.width, 1) : WING_DAY_WIDTH;
    return first.x + (dayDiff(firstDay, day) + 0.5) * unit;
  }
  for (const segment of segments) {
    if (segment.kind === "day") {
      if (segment.day === day) return segment.x + segment.width / 2;
      if (segment.day > day) return segment.x;
    } else if (day <= segment.end) {
      return segment.x + segment.width / 2;
    }
  }
  const last = segments[segments.length - 1];
  const lastDay = segmentEndDay(last);
  const unit = last.kind === "day" ? Math.max(last.width, 1) : WING_DAY_WIDTH;
  return last.x + last.width + (dayDiff(lastDay, day) - 0.5) * unit;
}

/** Right edge of a single calendar day in segment coordinates. */
export function endXOfDay(segments: Segment[], day: string): number {
  if (segments.length === 0) return 0;
  const first = segments[0];
  const firstDay = segmentStartDay(first);
  if (day < firstDay) {
    const unit = first.kind === "day" ? Math.max(first.width, 1) : WING_DAY_WIDTH;
    return first.x + (dayDiff(firstDay, day) + 1) * unit;
  }
  for (const segment of segments) {
    if (segment.kind === "day") {
      if (segment.day === day) return segment.x + segment.width;
      if (segment.day > day) return segment.x;
    } else if (day <= segment.end) {
      return segment.x + segment.width;
    }
  }
  const last = segments[segments.length - 1];
  const lastDay = segmentEndDay(last);
  const unit = last.kind === "day" ? Math.max(last.width, 1) : WING_DAY_WIDTH;
  return last.x + last.width + dayDiff(lastDay, day) * unit;
}

/** Width spanning from `from` through `to` (inclusive) across segments. */
export function spanWidth(segments: Segment[], from: string, to: string): number {
  const startX = xOfDay(segments, from);
  const endX = endXOfDay(segments, to);
  return Math.max(endX - startX, 4);
}

/* ---- transitive reduction & causal chain ---- */

/** Transitive reduction of a project's visible node graph.
 *
 * If A -> B and (A, B) -> C, the direct edge A -> C exists only for LLM
 * context inheritance and adds visual noise on the timeline without adding
 * temporal/causal structure. Eliminating every edge (u -> v) that already has
 * an alternative path u -> w ->* v preserves 100% of reachability while
 * keeping the diagram clean and readable.
 *
 * Also deduplicates overlapping (dep, resume) pairs on the same (u, v) into
 * one visual edge (preferring `"dep"` when both exist). */
export function transitiveReduceNodeEdges(
  nodes: ReadonlyArray<{ id: string; deps: readonly string[]; resumes: readonly string[] }>,
): ReducedEdge[] {
  const visible = new Set(nodes.map((node) => node.id));
  const edgeKind = new Map<string, "dep" | "resume">();
  const rawEdges: ReducedEdge[] = [];
  const out = new Map<string, Set<string>>();

  const add = (from: string, to: string, kind: "dep" | "resume") => {
    if (from === to || !visible.has(from) || !visible.has(to)) return;
    const key = `${from}->${to}`;
    const existing = edgeKind.get(key);
    if (existing !== undefined) {
      if (existing === "resume" && kind === "dep") {
        edgeKind.set(key, "dep");
        const entry = rawEdges.find((edge) => edge.from === from && edge.to === to);
        if (entry) entry.kind = "dep";
      }
      return;
    }
    edgeKind.set(key, kind);
    rawEdges.push({ from, to, kind });
    let targets = out.get(from);
    if (!targets) {
      targets = new Set();
      out.set(from, targets);
    }
    targets.add(to);
  };

  for (const node of nodes) {
    for (const dep of node.deps) add(dep, node.id, "dep");
    for (const res of node.resumes) add(res, node.id, "resume");
  }

  const reaches = (start: string, goal: string, skipDirect?: [string, string]): boolean => {
    const stack = [start];
    const seen = new Set<string>();
    while (stack.length > 0) {
      const current = stack.pop()!;
      if (seen.has(current)) continue;
      seen.add(current);
      const nexts = out.get(current);
      if (!nexts) continue;
      for (const next of nexts) {
        if (skipDirect && current === skipDirect[0] && next === skipDirect[1]) continue;
        if (next === goal) return true;
        if (!seen.has(next)) stack.push(next);
      }
    }
    return false;
  };

  return rawEdges.filter((edge) => {
    // Only drop (u -> v) when another path u -> w ->* v exists AND v does not
    // cycle back to u (guards against destroying edges in pathological cycles).
    const hasAltPath = reaches(edge.from, edge.to, [edge.from, edge.to]);
    if (!hasAltPath) return true;
    const inCycle = reaches(edge.to, edge.from);
    return inCycle;
  });
}

/** Full upstream + downstream causal subgraph around `focusId`. Reachability
 * is identical on raw and transitively reduced graphs. */
export function causalChain(
  edges: ReadonlyArray<{ from: string; to: string }>,
  focusId: string,
): { upstream: Set<string>; downstream: Set<string>; related: Set<string> } {
  const parents = new Map<string, string[]>();
  const children = new Map<string, string[]>();
  for (const edge of edges) {
    const p = parents.get(edge.to) ?? [];
    p.push(edge.from);
    parents.set(edge.to, p);
    const c = children.get(edge.from) ?? [];
    c.push(edge.to);
    children.set(edge.from, c);
  }
  const walk = (adj: Map<string, string[]>): Set<string> => {
    const visited = new Set<string>();
    const stack = [...(adj.get(focusId) ?? [])];
    while (stack.length > 0) {
      const current = stack.pop()!;
      if (current === focusId || visited.has(current)) continue;
      visited.add(current);
      for (const next of adj.get(current) ?? []) {
        if (!visited.has(next)) stack.push(next);
      }
    }
    return visited;
  };
  const upstream = walk(parents);
  const downstream = walk(children);
  return { upstream, downstream, related: new Set([focusId, ...upstream, ...downstream]) };
}

/* ---- plans ---- */

export function plansOverlap(a: Plan, b: Plan): boolean {
  return a.date_start <= b.date_end && b.date_start <= a.date_end;
}

/** Greedy interval packing: plans that overlap in time stack into slots.
 * `order` is the user's stacking preference; unlisted plans follow in date
 * order so the first render already reads cleanly. */
export function assignPlanSlots(
  plans: Plan[],
  order: string[],
): { slotOf: Map<string, number>; slotCount: number } {
  const rank = new Map(order.map((id, index) => [id, index]));
  const sorted = [...plans].sort((a, b) => {
    const ra = rank.get(a.id) ?? Number.MAX_SAFE_INTEGER;
    const rb = rank.get(b.id) ?? Number.MAX_SAFE_INTEGER;
    return ra - rb || a.date_start.localeCompare(b.date_start) || a.id.localeCompare(b.id);
  });
  const slots: Plan[][] = [];
  const slotOf = new Map<string, number>();
  for (const plan of sorted) {
    let slot = slots.findIndex((members) => members.every((other) => !plansOverlap(plan, other)));
    if (slot === -1) {
      slot = slots.length;
      slots.push([]);
    }
    slots[slot].push(plan);
    slotOf.set(plan.id, slot);
  }
  return { slotOf, slotCount: slots.length };
}

/* ---- per-day node ordering ---- */

/** Order a subset of same-day nodes:
 * 1. If the user has saved a manual order touching any of `ids`, respect it.
 * 2. Otherwise, topologically sort along same-day edges (so A -> B on the same
 *    day always stacks A above B) and break ties by upstream Y barycenter so
 *    incoming arrows from earlier days stay untangled. */
export function orderDayNodes(
  ids: string[],
  saved: string[] | undefined,
  weightOf: Map<string, number>,
  sameDayEdges: ReadonlyArray<{ from: string; to: string }> = [],
): string[] {
  if (ids.length <= 1) return [...ids];
  const known = new Set(ids);
  const indexOf = new Map(ids.map((id, index) => [id, index]));

  if (saved && saved.some((id) => known.has(id))) {
    const rank = new Map(saved.map((id, index) => [id, index]));
    return [...ids].sort((a, b) => {
      const ra = rank.get(a);
      const rb = rank.get(b);
      if (ra !== undefined && rb !== undefined) return ra - rb;
      if (ra !== undefined) return -1;
      if (rb !== undefined) return 1;
      return (indexOf.get(a) ?? 0) - (indexOf.get(b) ?? 0);
    });
  }

  const cmpWeight = (a: string, b: string) => {
    const wa = weightOf.get(a);
    const wb = weightOf.get(b);
    if (wa !== undefined && wb !== undefined && wa !== wb) return wa - wb;
    if (wa !== undefined && wb === undefined) return -1;
    if (wa === undefined && wb !== undefined) return 1;
    return (indexOf.get(a) ?? 0) - (indexOf.get(b) ?? 0);
  };

  // Filter edges strictly within this subset.
  const localOut = new Map<string, string[]>();
  const inDegree = new Map<string, number>(ids.map((id) => [id, 0]));
  for (const edge of sameDayEdges) {
    if (!known.has(edge.from) || !known.has(edge.to) || edge.from === edge.to) continue;
    const list = localOut.get(edge.from) ?? [];
    if (!list.includes(edge.to)) {
      list.push(edge.to);
      localOut.set(edge.from, list);
      inDegree.set(edge.to, (inDegree.get(edge.to) ?? 0) + 1);
    }
  }

  // Kahn topological sort with priority queue ordered by barycenter weight.
  const ready = ids.filter((id) => (inDegree.get(id) ?? 0) === 0).sort(cmpWeight);
  const out: string[] = [];
  while (ready.length > 0) {
    const current = ready.shift()!;
    out.push(current);
    for (const next of localOut.get(current) ?? []) {
      const deg = (inDegree.get(next) ?? 1) - 1;
      inDegree.set(next, deg);
      if (deg === 0) {
        ready.push(next);
        ready.sort(cmpWeight);
      }
    }
  }
  if (out.length < ids.length) {
    // Fallback for any pathological cycle: append remaining deterministically.
    const placed = new Set(out);
    for (const id of [...ids].sort(cmpWeight)) {
      if (!placed.has(id)) out.push(id);
    }
  }
  return out;
}

/** Mean position of each node's neighbours along a coordinate map (used for
 * upstream Y barycenter sweeping across days). */
export function neighborBarycenters(
  edges: Array<{ from: string; to: string }>,
  posOf: Map<string, number>,
): Map<string, number> {
  const sums = new Map<string, { total: number; count: number }>();
  const add = (id: string, value: number) => {
    const current = sums.get(id) ?? { total: 0, count: 0 };
    current.total += value;
    current.count += 1;
    sums.set(id, current);
  };
  for (const edge of edges) {
    const fromP = posOf.get(edge.from);
    const toP = posOf.get(edge.to);
    if (fromP !== undefined && toP !== undefined) {
      add(edge.from, toP);
      add(edge.to, fromP);
    } else if (fromP !== undefined) {
      add(edge.to, fromP);
    }
  }
  const out = new Map<string, number>();
  for (const [id, { total, count }] of sums) out.set(id, total / count);
  return out;
}

/* ---- forest connected-component grouping & non-interleaving snap ---- */

/** Partition a project's visible nodes into weakly connected components
 * ("trees" in the dependency forest). Every isolated node forms its own
 * size-1 component. Components receive a stable chronological project-wide
 * rank `(earliestDay, earliestCreatedAt, minId)` so the same tree stays in a
 * consistent vertical band across days. */
export function computeForestComponents(
  nodes: ReadonlyArray<{ id: string; day: string; created_at: number | null }>,
  edges: ReadonlyArray<{ from: string; to: string }>,
): ForestInfo {
  const byId = new Map(nodes.map((node) => [node.id, node]));
  const adj = new Map<string, string[]>();
  for (const node of nodes) adj.set(node.id, []);
  for (const edge of edges) {
    if (!byId.has(edge.from) || !byId.has(edge.to) || edge.from === edge.to) continue;
    adj.get(edge.from)!.push(edge.to);
    adj.get(edge.to)!.push(edge.from);
  }

  const componentOf = new Map<string, string>();
  const components: Array<{
    compId: string;
    minDay: string;
    minCreated: number;
    minId: string;
  }> = [];

  for (const node of nodes) {
    if (componentOf.has(node.id)) continue;
    const members: string[] = [];
    const stack = [node.id];
    componentOf.set(node.id, ""); // placeholder while walking
    while (stack.length > 0) {
      const current = stack.pop()!;
      members.push(current);
      for (const next of adj.get(current) ?? []) {
        if (!componentOf.has(next)) {
          componentOf.set(next, "");
          stack.push(next);
        }
      }
    }
    members.sort();
    const compId = members[0];
    let minDay = "";
    let minCreated = Number.POSITIVE_INFINITY;
    for (const id of members) {
      componentOf.set(id, compId);
      const item = byId.get(id)!;
      if (!minDay || item.day < minDay) minDay = item.day;
      const stamp = item.created_at ?? Number.POSITIVE_INFINITY;
      if (stamp < minCreated) minCreated = stamp;
    }
    components.push({ compId, minDay, minCreated, minId: compId });
  }

  components.sort((a, b) =>
    a.minDay.localeCompare(b.minDay)
    || (a.minCreated - b.minCreated)
    || a.minId.localeCompare(b.minId),
  );
  const componentRank = new Map<string, number>();
  components.forEach((comp, index) => componentRank.set(comp.compId, index));
  return { componentOf, componentRank };
}

/** Order nodes within a single container (one Plan or the Free Area) on a day,
 * strictly enforcing the forest non-interleaving invariant:
 * - Every connected component present in `ids` forms a single contiguous block
 *   (never `[Tree A, Tree B, Tree A]`), even if a legacy `saved` list had them
 *   interleaved.
 * - Without saved positions: components are ordered by mean upstream-Y weight
 *   (when connected to earlier placed days), falling back to project-wide
 *   chronological `componentRank`; inside each component, nodes follow
 *   same-day topological order + upstream-Y barycenter.
 * - With saved positions: component blocks follow the earliest saved rank of
 *   their members, and members inside each component follow their saved rank. */
export function orderContainerDayNodes(
  ids: string[],
  saved: string[] | undefined,
  forest: ForestInfo,
  weightOf: Map<string, number>,
  sameDayEdges: ReadonlyArray<{ from: string; to: string }> = [],
): string[] {
  if (ids.length <= 1) return [...ids];
  const compOf = (id: string) => forest.componentOf.get(id) ?? id;
  const rankOf = (comp: string) => forest.componentRank.get(comp) ?? Number.MAX_SAFE_INTEGER;
  const savedRank = saved && saved.length > 0 ? new Map(saved.map((id, i) => [id, i])) : null;

  // Group nodes by connected component.
  const groups = new Map<string, string[]>();
  for (const id of ids) {
    const comp = compOf(id);
    const list = groups.get(comp) ?? [];
    list.push(id);
    groups.set(comp, list);
  }

  // Order nodes inside each component independently.
  const orderedGroups = new Map<string, string[]>();
  for (const [comp, members] of groups) {
    orderedGroups.set(comp, orderDayNodes(members, saved, weightOf, sameDayEdges));
  }

  // Compute each component's sorting key.
  const compSavedRank = (comp: string): number => {
    if (!savedRank) return Number.MAX_SAFE_INTEGER;
    let best = Number.MAX_SAFE_INTEGER;
    for (const id of groups.get(comp) ?? []) {
      const r = savedRank.get(id);
      if (r !== undefined && r < best) best = r;
    }
    return best;
  };
  const compWeight = (comp: string): number | undefined => {
    let total = 0;
    let count = 0;
    for (const id of groups.get(comp) ?? []) {
      const w = weightOf.get(id);
      if (w !== undefined) {
        total += w;
        count += 1;
      }
    }
    return count > 0 ? total / count : undefined;
  };

  const comps = [...groups.keys()].sort((a, b) => {
    const sa = compSavedRank(a);
    const sb = compSavedRank(b);
    if (sa !== sb) return sa - sb;
    const wa = compWeight(a);
    const wb = compWeight(b);
    if (wa !== undefined && wb !== undefined && wa !== wb) return wa - wb;
    if (wa !== undefined && wb === undefined) return -1;
    if (wa === undefined && wb !== undefined) return 1;
    return rankOf(a) - rankOf(b);
  });

  const out: string[] = [];
  for (const comp of comps) {
    out.push(...(orderedGroups.get(comp) ?? []));
  }
  return out;
}

/** Exact vertical center offsets and total stacked height for a container's
 * ordered day nodes, inserting `treeGap` extra pixels between every pair of
 * adjacent nodes belonging to different connected components (including
 * between isolated singleton nodes). */
export function layoutDayStack(
  orderedIds: readonly string[],
  componentOf: ReadonlyMap<string, string>,
  slotH: number,
  treeGap: number,
): { centers: number[]; height: number } {
  if (orderedIds.length === 0) return { centers: [], height: 0 };
  const centers: number[] = [];
  let cursor = 0;
  let prevComp: string | null = null;
  for (const id of orderedIds) {
    const comp = componentOf.get(id) ?? id;
    if (prevComp !== null && comp !== prevComp) {
      cursor += treeGap;
    }
    centers.push(cursor + slotH / 2);
    cursor += slotH;
    prevComp = comp;
  }
  return { centers, height: cursor };
}

/** Non-interleaving drag-and-snap calculation for dropping `draggedId` at
 * `pointerY` inside a container whose current sorted nodes are `containerNodes`.
 *
 * Guarantees that no tree block is ever split across another tree:
 * - Dragging within own tree's territory reorders siblings inside that tree.
 * - Dragging past another tree's midpoint snaps the entire own tree block
 *   cleanly across to an inter-tree boundary.
 * - Dragging a node from a tree not present in `containerNodes` (or a
 *   singleton) only snaps to inter-tree boundaries, never splitting a multi-node
 *   tree in half. */
export function computeNonInterleavingDrop(
  draggedId: string,
  containerNodes: ReadonlyArray<{ id: string; y: number }>,
  componentOf: ReadonlyMap<string, string>,
  pointerY: number,
  edgePad = 14,
): NonInterleavingDropResult {
  const compOf = (id: string) => componentOf.get(id) ?? id;
  const dragComp = compOf(draggedId);
  const sorted = [...containerNodes].sort((a, b) => a.y - b.y);

  // Build contiguous tree blocks (preserving current visual order).
  type Block = {
    comp: string;
    items: Array<{ id: string; y: number }>;
    minY: number;
    maxY: number;
    midY: number;
  };
  const blocks: Block[] = [];
  for (const item of sorted) {
    const comp = compOf(item.id);
    const last = blocks[blocks.length - 1];
    if (last && last.comp === comp) {
      last.items.push(item);
      last.maxY = item.y;
      last.midY = (last.minY + last.maxY) / 2;
    } else {
      blocks.push({ comp, items: [item], minY: item.y, maxY: item.y, midY: item.y });
    }
  }

  if (blocks.length === 0) {
    return { nextIds: [draggedId], snapY: pointerY, movingBlockIds: [draggedId], isTreeMove: false };
  }

  const ownIdx = blocks.findIndex((block) => block.comp === dragComp);
  const ownBlock = ownIdx >= 0 ? blocks[ownIdx] : null;
  const ownSiblings = ownBlock ? ownBlock.items.filter((item) => item.id !== draggedId) : [];

  // Helper: snap a block of IDs to an inter-tree boundary among `otherBlocks`.
  const snapAmongOtherBlocks = (movingIds: string[], isTreeMove: boolean): NonInterleavingDropResult => {
    const others = blocks.filter((block) => block.comp !== dragComp);
    if (others.length === 0) {
      return { nextIds: movingIds, snapY: pointerY, movingBlockIds: movingIds, isTreeMove };
    }
    let insertIdx = others.findIndex((block) => block.midY > pointerY);
    if (insertIdx === -1) insertIdx = others.length;

    let snapY: number;
    if (insertIdx === 0) {
      snapY = others[0].minY - edgePad;
    } else if (insertIdx === others.length) {
      snapY = others[others.length - 1].maxY + edgePad;
    } else {
      snapY = (others[insertIdx - 1].maxY + others[insertIdx].minY) / 2;
    }

    const nextIds: string[] = [];
    for (let i = 0; i < others.length; i += 1) {
      if (i === insertIdx) nextIds.push(...movingIds);
      nextIds.push(...others[i].items.map((item) => item.id));
    }
    if (insertIdx === others.length) nextIds.push(...movingIds);
    return { nextIds, snapY, movingBlockIds: movingIds, isTreeMove };
  };

  // Case 1: Container already holds sibling(s) of the dragged node's tree.
  if (ownBlock && ownSiblings.length > 0) {
    const prevOther = ownIdx > 0 ? blocks[ownIdx - 1] : null;
    const nextOther = ownIdx < blocks.length - 1 ? blocks[ownIdx + 1] : null;
    const upperBound = prevOther ? prevOther.midY : Number.NEGATIVE_INFINITY;
    const lowerBound = nextOther ? nextOther.midY : Number.POSITIVE_INFINITY;

    if (pointerY >= upperBound && pointerY <= lowerBound) {
      // Intra-tree sibling reorder (keeps tree contiguous in place).
      let idx = ownSiblings.findIndex((item) => item.y > pointerY);
      if (idx === -1) idx = ownSiblings.length;
      const nextOwn = [...ownSiblings.map((item) => item.id)];
      nextOwn.splice(idx, 0, draggedId);

      let snapY: number;
      if (idx === 0) {
        snapY = ownSiblings[0].y - edgePad;
      } else if (idx === ownSiblings.length) {
        snapY = ownSiblings[ownSiblings.length - 1].y + edgePad;
      } else {
        snapY = (ownSiblings[idx - 1].y + ownSiblings[idx].y) / 2;
      }

      const nextIds: string[] = [];
      for (let i = 0; i < blocks.length; i += 1) {
        if (i === ownIdx) nextIds.push(...nextOwn);
        else nextIds.push(...blocks[i].items.map((item) => item.id));
      }
      return { nextIds, snapY, movingBlockIds: [draggedId], isTreeMove: false };
    }

    // Pointer crossed past another tree's midpoint: move the ENTIRE tree block
    // together so trees never interleave.
    const alreadyInBlock = ownBlock.items.some((item) => item.id === draggedId);
    const movingIds = alreadyInBlock
      ? ownBlock.items.map((item) => item.id)
      : pointerY < upperBound
        ? [draggedId, ...ownSiblings.map((item) => item.id)]
        : [...ownSiblings.map((item) => item.id), draggedId];
    return snapAmongOtherBlocks(movingIds, true);
  }

  // Case 2: Sole node of its tree in this container -> strictly snap to
  // inter-tree boundaries (never splits another tree).
  return snapAmongOtherBlocks([draggedId], false);
}

/* ---- geometry-aware edge routing ---- */

/** Clean SVG path between two placed node boxes (dots or cards).
 * - Forward across days: right edge -> left edge horizontal cubic Bezier.
 * - Same day, unobstructed downward: crisp vertical line bottom -> top.
 * - Same day, obstructed or upward: right-gutter bow arc so edges never slash
 *   through intermediate dots or card text.
 * - Backward across days: subtle arched curve. */
export function buildNodeEdgePath(
  from: NodeBox,
  to: NodeBox,
  sameDayBlocked = false,
): string {
  const dx = to.x - from.x;
  const dy = to.y - from.y;
  const fromHalfW = from.width / 2;
  const fromHalfH = from.height / 2;
  const toHalfW = to.width / 2;
  const toHalfH = to.height / 2;

  if (Math.abs(dx) <= 1) {
    if (dy > 0 && !sameDayBlocked) {
      const y1 = from.y + fromHalfH;
      const y2 = to.y - toHalfH;
      if (y2 > y1 + 1) {
        return `M ${from.x} ${y1} L ${to.x} ${y2}`;
      }
      return `M ${from.x} ${from.y} L ${to.x} ${to.y}`;
    }
    // Curve along the right margin outside the dot or card.
    const x1 = from.x + fromHalfW;
    const x2 = to.x + toHalfW;
    const bow = Math.min(26, (from.width > 20 ? 14 : 11) + Math.abs(dy) * 0.06);
    const cx = Math.max(x1, x2) + bow;
    return `M ${x1} ${from.y} C ${cx} ${from.y}, ${cx} ${to.y}, ${x2} ${to.y}`;
  }

  if (dx > 0) {
    const x1 = from.x + fromHalfW;
    const x2 = to.x - toHalfW;
    const gap = Math.max(x2 - x1, 0);
    const bend = Math.min(Math.max(gap * 0.42, 16), 96);
    return `M ${x1} ${from.y} C ${x1 + bend} ${from.y}, ${x2 - bend} ${to.y}, ${x2} ${to.y}`;
  }

  // Backward across days (rare, e.g. active today -> earlier finished or vice versa).
  const x1 = from.x - fromHalfW;
  const x2 = to.x + toHalfW;
  const arch = (dy >= 0 ? 1 : -1) * Math.min(36, Math.max(18, Math.abs(dx) * 0.14));
  const midX = (x1 + x2) / 2;
  return `M ${x1} ${from.y} C ${midX} ${from.y + arch}, ${midX} ${to.y + arch}, ${x2} ${to.y}`;
}

/** Clean SVG path between a source Plan's right port and a target Plan's left port. */
export function buildPlanEdgePath(
  x1: number,
  y1: number,
  x2: number,
  y2: number,
): { path: string; midX: number; midY: number } {
  if (x2 >= x1 - 4) {
    const bend = Math.min(Math.max(Math.abs(x2 - x1) * 0.42, 24), 120);
    const path = `M ${x1} ${y1} C ${x1 + bend} ${y1}, ${x2 - bend} ${y2}, ${x2} ${y2}`;
    return { path, midX: (x1 + x2) / 2, midY: (y1 + y2) / 2 };
  }
  // Overlapping or reverse-date dependency: route smoothly out right, step
  // vertically between tracks, and enter target's left port.
  const stub = 26;
  const midY = Math.abs(y2 - y1) < 12 ? y1 + 26 : (y1 + y2) / 2;
  const path =
    `M ${x1} ${y1} `
    + `C ${x1 + stub} ${y1}, ${x1 + stub} ${midY}, ${(x1 + x2) / 2} ${midY} `
    + `C ${x2 - stub} ${midY}, ${x2 - stub} ${y2}, ${x2} ${y2}`;
  return { path, midX: (x1 + x2) / 2, midY };
}

/* ---- drag-out prediction & helpers ---- */

/** Nodes bound to a plan whose day falls outside its range after a move —
 * the ones the drag preview highlights as about to be unbound. */
export function nodesFallingOut(
  plan: Pick<Plan, "date_start" | "date_end" | "node_ids">,
  dayOf: Map<string, string>,
): string[] {
  return plan.node_ids.filter((id) => {
    const day = dayOf.get(id);
    return day !== undefined && (day < plan.date_start || day > plan.date_end);
  });
}

/** Expand a drag selection across day keys, inclusive and ordered. */
export function daysBetween(from: string, to: string): string[] {
  const [start, end] = from <= to ? [from, to] : [to, from];
  const count = dayDiff(start, end) + 1;
  return Array.from({ length: count }, (_, index) => addDays(start, index));
}

/** Days covered by any of the given plans, clipped to the visible window. */
export function coveredDays(plans: Plan[], visible: string[]): Set<string> {
  const out = new Set<string>();
  for (const day of visible) {
    if (plans.some((plan) => plan.date_start <= day && day <= plan.date_end)) out.add(day);
  }
  return out;
}
