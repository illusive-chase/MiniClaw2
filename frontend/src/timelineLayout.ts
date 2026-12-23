/* Pure layout math for the timeline canvas: elastic day columns, plan
 * stacking slots, and default per-day node ordering. No React, no DOM, so
 * the rules are unit-testable in isolation. */
import { addDays, dayDiff, type Plan } from "./timeline";

export const WIDE_MIN = 184;
export const WIDE_MAX = 240;
export const NARROW_WIDTH = 36;
export const COLLAPSED_WIDTH = 52;
export const COLLAPSE_MIN_RUN = 3;

export type DaySegment = {
  kind: "day";
  day: string;
  x: number;
  width: number;
  /** A day with nodes gets the wide column in highlight mode. */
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

/** Overview: every day the same width across the plot. */
export function equalColumns(days: string[], plotWidth: number): Segment[] {
  const width = Math.max(plotWidth / Math.max(days.length, 1), 4);
  return days.map((day, index) => ({
    kind: "day", day, x: index * width, width, wide: false,
  }));
}

export function collapsedKey(start: string, end: string): string {
  return `${start}~${end}`;
}

/** Highlight: days with nodes get wide columns (184–240px, stretched to fill
 * the viewport when there is room); days without nodes but covered by a plan
 * or today are narrow; runs of ≥3 idle days fold into one collapsed block. */
export function elasticColumns(
  days: string[],
  options: {
    active: Set<string>;
    covered: Set<string>;
    today: string;
    expanded: Set<string>;
    available: number;
  },
): { segments: Segment[]; width: number } {
  const { active, covered, today, expanded, available } = options;
  type Slot = { kind: "day"; day: string; wide: boolean } | { kind: "collapsed"; start: string; end: string; days: string[] };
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
    let runEnd = index;
    while (runEnd < days.length) {
      const current = days[runEnd];
      if (active.has(current) || covered.has(current) || current === today) break;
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
  const fixed = slots.reduce(
    (sum, slot) => sum
      + (slot.kind === "collapsed" ? COLLAPSED_WIDTH : slot.wide ? 0 : NARROW_WIDTH),
    0,
  );
  let wideWidth = 0;
  if (wideCount > 0) {
    const share = Math.floor((available - fixed) / wideCount);
    wideWidth = Math.max(WIDE_MIN, Math.min(WIDE_MAX, share));
  }
  const segments: Segment[] = [];
  let x = 0;
  for (const slot of slots) {
    if (slot.kind === "collapsed") {
      segments.push({
        kind: "collapsed", key: collapsedKey(slot.start, slot.end),
        start: slot.start, end: slot.end, days: slot.days, x, width: COLLAPSED_WIDTH,
      });
      x += COLLAPSED_WIDTH;
    } else {
      const width = slot.wide ? wideWidth : NARROW_WIDTH;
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

/** The day a plot x lands on; a collapsed block answers with its first day
 * (or its last when `end` is true, for a drag selection's far edge). */
export function dayAtX(segments: Segment[], x: number, end = false): string | null {
  const segment = segmentAt(segments, x);
  if (!segment) return null;
  if (segment.kind === "day") return segment.day;
  return end ? segment.end : segment.start;
}

/** X position of a day's left edge within the given segments. Days hidden
 * inside a collapsed block map to the block's left edge. */
export function xOfDay(segments: Segment[], day: string): number {
  for (const segment of segments) {
    if (segment.kind === "day") {
      if (segment.day === day) return segment.x;
      if (segment.day > day) return segment.x;
    } else {
      if (day <= segment.end) return segment.x;
    }
  }
  const last = segments[segments.length - 1];
  return last ? last.x + last.width : 0;
}

/** Width spanning from `from` through `to` (inclusive) across segments. */
export function spanWidth(segments: Segment[], from: string, to: string): number {
  const start = xOfDay(segments, from);
  const end = xOfDay(segments, to);
  const segment = segmentAt(segments, end);
  const tail = segment && segment.kind === "day" && segment.day === to ? segment.width : 0;
  return Math.max(end + tail - start, 4);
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

/** A node's own order preference: the saved day order first, then the
 * barycenter pass over edges so crossings mostly sort themselves out. */
export function orderDayNodes(
  ids: string[],
  saved: string[] | undefined,
  positionOf: Map<string, number>,
): string[] {
  const known = new Set(ids);
  const base = [...ids];
  if (saved && saved.length > 0) {
    const rank = new Map(saved.map((id, index) => [id, index]));
    base.sort((a, b) => {
      const ra = rank.get(a);
      const rb = rank.get(b);
      if (ra !== undefined && rb !== undefined) return ra - rb;
      if (ra !== undefined) return -1;
      if (rb !== undefined) return 1;
      return 0;
    });
    if (saved.some((id) => known.has(id))) return base;
  }
  const weight = new Map<string, number>();
  for (const id of base) {
    const positions = positionOf.get(id);
    if (positions === undefined) continue;
    weight.set(id, positions);
  }
  if (weight.size === 0) return base;
  return [...base].sort((a, b) => (weight.get(a) ?? 0) - (weight.get(b) ?? 0));
}

/** Mean x-position of each node's visible neighbours, used as the default
 * same-day ordering weight (barycenter heuristic). */
export function neighborBarycenters(
  edges: Array<{ from: string; to: string }>,
  xOf: Map<string, number>,
): Map<string, number> {
  const sums = new Map<string, { total: number; count: number }>();
  const add = (id: string, value: number) => {
    const current = sums.get(id) ?? { total: 0, count: 0 };
    current.total += value;
    current.count += 1;
    sums.set(id, current);
  };
  for (const edge of edges) {
    const fromX = xOf.get(edge.from);
    const toX = xOf.get(edge.to);
    if (fromX !== undefined && toX !== undefined) {
      add(edge.from, toX);
      add(edge.to, fromX);
    }
  }
  const out = new Map<string, number>();
  for (const [id, { total, count }] of sums) out.set(id, total / count);
  return out;
}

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
