/* Pure timeline layout math: elastic columns, plan stacking, node ordering,
 * and the drag-out prediction. No DOM involved. */
import assert from "node:assert/strict";

(globalThis as unknown as { window: unknown }).window = {
  location: { pathname: "/" },
  localStorage: { getItem: () => null, setItem: () => {} },
};

const {
  COLLAPSED_WIDTH,
  NARROW_WIDTH,
  WIDE_MAX,
  WIDE_MIN,
  assignPlanSlots,
  coveredDays,
  dayAtX,
  daysBetween,
  elasticColumns,
  equalColumns,
  neighborBarycenters,
  nodesFallingOut,
  orderDayNodes,
  segmentAt,
  spanWidth,
  xOfDay,
} = await import("../src/timelineLayout");

/* ---- equal columns (overview) ---- */

{
  const days = ["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04"];
  const segments = equalColumns(days, 400);
  assert.equal(segments.length, 4);
  for (const segment of segments) {
    assert.equal(segment.kind, "day");
    if (segment.kind === "day") {
      assert.equal(segment.width, 100);
      assert.equal(segment.wide, false);
    }
  }
  assert.equal(dayAtX(segments, 250), "2026-12-03");
  assert.equal(dayAtX(segments, 9999), "2026-12-04");
  assert.equal(dayAtX(segments, -50), "2026-12-01");
}

/* ---- elastic columns (highlight) ---- */

{
  const days = Array.from({ length: 12 }, (_, index) => `2026-12-${String(index + 1).padStart(2, "0")}`);
  // Active: 12/01, 12/02. Plan covers 12/03. Today is 12/06.
  const active = new Set(["2026-12-01", "2026-12-02"]);
  const covered = new Set(["2026-12-03"]);
  const result = elasticColumns(days, {
    active, covered, today: "2026-12-06", expanded: new Set(),
    available: 2 * WIDE_MAX + 30 + NARROW_WIDTH * 2 + COLLAPSED_WIDTH,
  });
  const kinds = result.segments.map((segment) => (segment.kind === "collapsed" ? `C:${segment.start}..${segment.end}` : `${segment.day}:${segment.wide ? "W" : "N"}`));
  // 12/04–12/05 is a 2-day idle run (below COLLAPSE_MIN_RUN), so it stays narrow.
  // 12/07–12/12 is a 6-day idle run, so it collapses.
  assert.deepEqual(kinds, [
    "2026-12-01:W",
    "2026-12-02:W",
    "2026-12-03:N",
    "2026-12-04:N",
    "2026-12-05:N",
    "2026-12-06:N",
    "C:2026-12-07..2026-12-12",
  ]);
  const first = result.segments[0];
  assert.equal(first.kind, "day");
  if (first.kind === "day") assert.ok(first.width >= WIDE_MIN && first.width <= WIDE_MAX);
  // Total width is the sum of all segment widths.
  const sum = result.segments.reduce((acc, segment) => acc + segment.width, 0);
  assert.equal(result.width, sum);
}

/* Expanded collapsed block renders its days as narrow columns. */
{
  const days = ["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04", "2026-12-05"];
  const collapsed = elasticColumns(days, { active: new Set(), covered: new Set(), today: "2026-12-05", expanded: new Set(), available: 800 });
  assert.equal(collapsed.segments.length, 2);
  assert.equal(collapsed.segments[0].kind, "collapsed");
  const key = collapsed.segments[0].kind === "collapsed" ? collapsed.segments[0].key : "";
  const expanded = elasticColumns(days, { active: new Set(), covered: new Set(), today: "2026-12-05", expanded: new Set([key]), available: 800 });
  assert.equal(expanded.segments.every((segment) => segment.kind === "day"), true);
  assert.equal(expanded.segments.length, 5);
}

/* Minimum wide width wins when the viewport is too narrow. */
{
  const days = ["2026-12-01", "2026-12-02", "2026-12-03"];
  const result = elasticColumns(days, { active: new Set(days), covered: new Set(), today: "2026-12-03", expanded: new Set(), available: 100 });
  for (const segment of result.segments) {
    assert.equal(segment.kind, "day");
    if (segment.kind === "day") assert.equal(segment.width, WIDE_MIN);
  }
}

/* ---- segment lookup / spans ---- */

{
  const days = ["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04", "2026-12-05", "2026-12-06", "2026-12-07"];
  const { segments } = elasticColumns(days, {
    active: new Set(["2026-12-01"]), covered: new Set(), today: "2026-12-07",
    expanded: new Set(), available: 2 * WIDE_MAX + NARROW_WIDTH + COLLAPSED_WIDTH,
  });
  // 12/02..12/06 (5 days) collapses.
  assert.equal(segmentAt(segments, 9999)?.kind, "day");
  assert.equal(dayAtX(segments, 5, false), "2026-12-01");
  // Inside the collapsed block, the start day answers.
  const wide = segments[0];
  const xInside = wide.x + wide.width + 5;
  assert.equal(dayAtX(segments, xInside, false), "2026-12-02");
  assert.equal(dayAtX(segments, xInside, true), "2026-12-06");
  assert.ok(spanWidth(segments, "2026-12-01", "2026-12-07") > 0);
  assert.ok(xOfDay(segments, "2026-12-07") > xOfDay(segments, "2026-12-01"));
}

/* ---- plan stacking ---- */

{
  const plan = (id: string, start: string, end: string) => ({
    id, project_id: "p", title: id, body: "", date_start: start, date_end: end,
    depends_on: [], node_ids: [], created_at: 0, updated_at: 0, origin_machine_id: "",
  });
  const plans = [
    plan("a", "2026-12-01", "2026-12-05"),
    plan("b", "2026-12-03", "2026-12-07"),
    plan("c", "2026-12-02", "2026-12-03"),
    plan("d", "2026-12-01", "2026-12-01"),
  ];
  const { slotOf, slotCount } = assignPlanSlots(plans, []);
  assert.equal(slotCount, 3);
  assert.notEqual(slotOf.get("a"), slotOf.get("b"));
  assert.notEqual(slotOf.get("b"), slotOf.get("c"));
  // The user order decides who takes which slot.
  const ordered = assignPlanSlots(plans, ["d", "c", "b", "a"]);
  const slotsOfA = [...new Set(ordered.slotOf.values())];
  assert.equal(slotsOfA.length, ordered.slotCount);
  // A disjoint plan reuses the first slot.
  const disjoint = assignPlanSlots([plan("a", "2026-12-01", "2026-12-02"), plan("e", "2026-12-05", "2026-12-06")], []);
  assert.equal(disjoint.slotCount, 1);
}

/* ---- default ordering and barycenter ---- */

{
  assert.deepEqual(orderDayNodes(["a", "b", "c"], ["c", "a"], new Map()), ["c", "a", "b"]);
  const weights = new Map([["a", 30], ["b", 10], ["c", 20]]);
  assert.deepEqual(orderDayNodes(["a", "b", "c"], undefined, weights), ["b", "c", "a"]);
}

{
  const bary = neighborBarycenters(
    [{ from: "a", to: "b" }, { from: "a", to: "c" }],
    new Map([["a", 0], ["b", 10], ["c", 20]]),
  );
  assert.equal(bary.get("a"), 15);
  assert.equal(bary.get("b"), 0);
}

/* ---- drag-out prediction ---- */

{
  const dayOf = new Map([["n1", "2026-12-01"], ["n2", "2026-12-04"], ["n3", "2026-12-06"]]);
  const plan = { date_start: "2026-12-01", date_end: "2026-12-03", node_ids: ["n1", "n2", "n3"] };
  assert.deepEqual(nodesFallingOut(plan, dayOf), ["n2", "n3"]);
  // Unknown nodes stay bound (nothing to check).
  assert.deepEqual(nodesFallingOut({ ...plan, node_ids: ["missing"] }, dayOf), []);
}

/* ---- helpers ---- */

assert.deepEqual(daysBetween("2026-12-01", "2026-12-03"), ["2026-12-01", "2026-12-02", "2026-12-03"]);
assert.deepEqual(daysBetween("2026-12-03", "2026-12-01"), ["2026-12-01", "2026-12-02", "2026-12-03"]);
{
  const visible = ["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04"];
  const plans = [
    { id: "x", project_id: null, title: "x", body: "", date_start: "2026-12-02", date_end: "2026-12-03", depends_on: [], node_ids: [], created_at: 0, updated_at: 0, origin_machine_id: "" },
  ];
  assert.deepEqual([...coveredDays(plans, visible)].sort(), ["2026-12-02", "2026-12-03"]);
}
console.log("timeline-layout ok");
