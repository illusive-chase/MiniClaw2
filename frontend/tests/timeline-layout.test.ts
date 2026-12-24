/* Pure timeline layout and graph math: infinite overview camera, elastic
 * highlight columns, transitive reduction, plan stacking, topological/Y
 * per-day node ordering, geometry-aware edge routing, and drag-out prediction. */
import assert from "node:assert/strict";

(globalThis as unknown as { window: unknown }).window = {
  location: { pathname: "/" },
  localStorage: { getItem: () => null, setItem: () => {} },
};

const {
  COLLAPSED_WIDTH,
  NARROW_WIDTH,
  OVERVIEW_ANCHOR_RATIO,
  WIDE_MAX,
  WIDE_MIN,
  WING_DAY_WIDTH,
  assignPlanSlots,
  buildNodeEdgePath,
  buildPlanEdgePath,
  causalChain,
  centerXOfDay,
  computeForestComponents,
  computeNonInterleavingDrop,
  coveredDays,
  dayAtX,
  daysBetween,
  elasticColumns,
  endXOfDay,
  equalColumns,
  layoutDayStack,
  neighborBarycenters,
  nodesFallingOut,
  orderContainerDayNodes,
  orderDayNodes,
  overviewDayAtX,
  overviewDayX,
  overviewVisibleDays,
  segmentAt,
  spanWidth,
  transitiveReduceNodeEdges,
  xOfDay,
  zoomOverviewAroundX,
} = await import("../src/timelineLayout");

/* ---- infinite overview camera ---- */

{
  const today = "2026-12-23";
  const plotW = 1000;
  const dayW = 50;
  // At panDays=0, today's center sits at OVERVIEW_ANCHOR_RATIO * plotW.
  const todayLeft = overviewDayX(today, today, 0, dayW, plotW);
  assert.equal(todayLeft + dayW / 2, plotW * OVERVIEW_ANCHOR_RATIO);
  assert.equal(overviewDayAtX(todayLeft + 1, today, 0, dayW, plotW), today);
  assert.equal(overviewDayAtX(todayLeft + dayW + 1, today, 0, dayW, plotW), "2026-12-24");
  assert.equal(overviewDayAtX(todayLeft - 1, today, 0, dayW, plotW), "2026-12-22");

  // Panning far into the past or future never hits a wall or clamps.
  assert.equal(overviewDayAtX(plotW * OVERVIEW_ANCHOR_RATIO, today, -120, dayW, plotW), "2026-08-25");
  assert.equal(overviewDayAtX(plotW * OVERVIEW_ANCHOR_RATIO, today, 120, dayW, plotW), "2027-04-22");

  const visible = overviewVisibleDays(today, 0, dayW, plotW, 2);
  assert.ok(visible.days.includes(today));
  assert.ok(visible.start < today && visible.end > today);

  // Cursor-anchored zoom preserves the fractional day under cursorX.
  const cursorX = 320;
  const beforeDay = overviewDayAtX(cursorX, today, 5, 40, plotW);
  const nextPan = zoomOverviewAroundX(5, 40, 80, cursorX, plotW);
  const afterDay = overviewDayAtX(cursorX, today, nextPan, 80, plotW);
  assert.equal(afterDay, beforeDay);
}

/* ---- equal columns ---- */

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
  // Out-of-bounds x extrapolates linearly instead of clamping to day 0 / last.
  assert.equal(dayAtX(segments, 450), "2026-12-05");
  assert.equal(dayAtX(segments, -50), "2026-11-30");
  assert.ok(xOfDay(segments, "2026-11-30") < xOfDay(segments, "2026-12-01"));
  assert.ok(xOfDay(segments, "2026-12-05") > xOfDay(segments, "2026-12-04"));
}

/* ---- elastic columns (highlight) ---- */

{
  const days = Array.from({ length: 12 }, (_, index) => `2026-12-${String(index + 1).padStart(2, "0")}`);
  const active = new Set(["2026-12-01", "2026-12-02"]);
  const covered = new Set(["2026-12-03"]);
  const result = elasticColumns(days, {
    active, covered, today: "2026-12-06", expanded: new Set(),
    available: 2 * WIDE_MAX + 30 + NARROW_WIDTH * 2 + COLLAPSED_WIDTH,
  });
  const kinds = result.segments.map((segment) =>
    segment.kind === "collapsed" ? `C:${segment.start}..${segment.end}` : `${segment.day}:${segment.wide ? "W" : "N"}`,
  );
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
  const sum = result.segments.reduce((acc, segment) => acc + segment.width, 0);
  assert.equal(result.width, sum);
}

/* Infinite-map highlight mode (`collapseWings: false`): wings stay real days
 * while interior idle stretches >= 3 days still fold cleanly. */
{
  const days = daysBetween("2026-12-01", "2026-12-20");
  // Active: 12/05 and 12/14. Today: 12/15.
  // Left wing: 12/01..12/04 (uncollapsed). Interior idle: 12/06..12/13 (8d -> collapsed).
  // Right wing: 12/16..12/20 (uncollapsed).
  const result = elasticColumns(days, {
    active: new Set(["2026-12-05", "2026-12-14"]),
    covered: new Set(),
    today: "2026-12-15",
    expanded: new Set(),
    available: 900,
    collapseWings: false,
  });
  const collapsed = result.segments.filter((seg) => seg.kind === "collapsed");
  assert.equal(collapsed.length, 1);
  if (collapsed[0].kind === "collapsed") {
    assert.equal(collapsed[0].start, "2026-12-06");
    assert.equal(collapsed[0].end, "2026-12-13");
    assert.equal(collapsed[0].width, COLLAPSED_WIDTH);
  }
  const wingFirst = result.segments[0];
  assert.equal(wingFirst.kind, "day");
  if (wingFirst.kind === "day") assert.equal(wingFirst.width, WING_DAY_WIDTH);
  // Active days are not starved by wings: wide width stays generous.
  const activeSeg = result.segments.find((seg) => seg.kind === "day" && seg.day === "2026-12-05");
  assert.ok(activeSeg && activeSeg.kind === "day" && activeSeg.width === WIDE_MAX);
  // A day inside a collapsed interior block centers inside that block.
  assert.equal(centerXOfDay(result.segments, "2026-12-09"), collapsed[0].x + collapsed[0].width / 2);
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
  assert.equal(segmentAt(segments, 9999)?.kind, "day");
  assert.equal(dayAtX(segments, 5, false), "2026-12-01");
  const wide = segments[0];
  const xInside = wide.x + wide.width + 5;
  assert.equal(dayAtX(segments, xInside, false), "2026-12-02");
  assert.equal(dayAtX(segments, xInside, true), "2026-12-06");
  assert.ok(spanWidth(segments, "2026-12-01", "2026-12-07") > 0);
  assert.ok(endXOfDay(segments, "2026-12-07") > xOfDay(segments, "2026-12-07"));
  assert.ok(xOfDay(segments, "2026-12-07") > xOfDay(segments, "2026-12-01"));
}

/* ---- transitive reduction of node dependencies ---- */

{
  // A -> B, (A, B) -> C  ==>  only A -> B and B -> C survive (A -> C dropped).
  const reduced = transitiveReduceNodeEdges([
    { id: "A", deps: [], resumes: [] },
    { id: "B", deps: ["A"], resumes: [] },
    { id: "C", deps: ["A", "B"], resumes: [] },
  ]);
  assert.deepEqual(
    reduced.map((e) => `${e.from}->${e.to}:${e.kind}`).sort(),
    ["A->B:dep", "B->C:dep"],
  );
  // Full reachability is preserved for hover causal highlighting.
  const chainA = causalChain(reduced, "A");
  assert.deepEqual([...chainA.downstream].sort(), ["B", "C"]);
  const chainC = causalChain(reduced, "C");
  assert.deepEqual([...chainC.upstream].sort(), ["A", "B"]);
}

{
  // Diamond with transitive shortcut: A->B, A->C, B->D, C->D, A->D ==> drop A->D.
  const reduced = transitiveReduceNodeEdges([
    { id: "A", deps: [], resumes: [] },
    { id: "B", deps: ["A"], resumes: [] },
    { id: "C", deps: ["A"], resumes: [] },
    { id: "D", deps: ["A", "B", "C"], resumes: [] },
  ]);
  assert.deepEqual(
    reduced.map((e) => `${e.from}->${e.to}`).sort(),
    ["A->B", "A->C", "B->D", "C->D"],
  );
}

{
  // Full context chain N1..N4 (6 raw edges) collapses to 3 minimal chain edges.
  const reduced = transitiveReduceNodeEdges([
    { id: "1", deps: [], resumes: [] },
    { id: "2", deps: ["1"], resumes: [] },
    { id: "3", deps: ["1", "2"], resumes: [] },
    { id: "4", deps: ["1", "2", "3"], resumes: [] },
  ]);
  assert.deepEqual(
    reduced.map((e) => `${e.from}->${e.to}`).sort(),
    ["1->2", "2->3", "3->4"],
  );
}

{
  // Mixed resume + dep: A --resume--> B --dep--> C and A --dep--> C drops A->C;
  // overlapping dep + resume on the same pair deduplicates to one dep edge.
  const reduced = transitiveReduceNodeEdges([
    { id: "A", deps: [], resumes: [] },
    { id: "B", deps: [], resumes: ["A"] },
    { id: "C", deps: ["A", "B"], resumes: ["B"] },
  ]);
  assert.deepEqual(
    reduced.map((e) => `${e.from}->${e.to}:${e.kind}`).sort(),
    ["A->B:resume", "B->C:dep"],
  );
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
  const ordered = assignPlanSlots(plans, ["d", "c", "b", "a"]);
  const slotsOfA = [...new Set(ordered.slotOf.values())];
  assert.equal(slotsOfA.length, ordered.slotCount);
  const disjoint = assignPlanSlots([plan("a", "2026-12-01", "2026-12-02"), plan("e", "2026-12-05", "2026-12-06")], []);
  assert.equal(disjoint.slotCount, 1);
}

/* ---- default ordering: topological same-day + Y barycenter ---- */

{
  assert.deepEqual(orderDayNodes(["a", "b", "c"], ["c", "a"], new Map()), ["c", "a", "b"]);
  const weights = new Map([["a", 30], ["b", 10], ["c", 20]]);
  assert.deepEqual(orderDayNodes(["a", "b", "c"], undefined, weights), ["b", "c", "a"]);
  // Same-day dependency c -> a -> b forces topological order top-to-bottom.
  assert.deepEqual(
    orderDayNodes(["a", "b", "c"], undefined, new Map(), [
      { from: "c", to: "a" },
      { from: "a", to: "b" },
    ]),
    ["c", "a", "b"],
  );
}

{
  const bary = neighborBarycenters(
    [{ from: "a", to: "b" }, { from: "a", to: "c" }],
    new Map([["a", 0], ["b", 10], ["c", 20]]),
  );
  assert.equal(bary.get("a"), 15);
  assert.equal(bary.get("b"), 0);
}

/* ---- forest connected-component grouping, tree gaps & non-interleaving snap ---- */

{
  // Forest with:
  // - Tree A: a0 (day 1) -> a1 (day 2), a0 -> a2 (day 2)
  // - Tree B: b1 (day 2) -> b2 (day 2)
  // - Isolated singletons: s1 (day 2), s2 (day 2) — each its own component!
  const nodes = [
    { id: "a0", day: "2026-12-01", created_at: 10 },
    { id: "b1", day: "2026-12-02", created_at: 20 },
    { id: "a1", day: "2026-12-02", created_at: 30 },
    { id: "s1", day: "2026-12-02", created_at: 40 },
    { id: "b2", day: "2026-12-02", created_at: 50 },
    { id: "a2", day: "2026-12-02", created_at: 60 },
    { id: "s2", day: "2026-12-02", created_at: 70 },
  ];
  const edges = [
    { from: "a0", to: "a1" },
    { from: "a0", to: "a2" },
    { from: "b1", to: "b2" },
  ];
  const forest = computeForestComponents(nodes, edges);
  assert.equal(forest.componentOf.get("a1"), forest.componentOf.get("a2"));
  assert.equal(forest.componentOf.get("b1"), forest.componentOf.get("b2"));
  assert.notEqual(forest.componentOf.get("a1"), forest.componentOf.get("b1"));
  // Strictly by connected component: two isolated singletons have distinct component ids.
  assert.notEqual(forest.componentOf.get("s1"), forest.componentOf.get("s2"));

  // Default ordering groups each tree contiguously in chronological component order.
  const ordered = orderContainerDayNodes(
    ["b1", "a1", "s1", "b2", "a2", "s2"],
    undefined,
    forest,
    new Map(),
    [{ from: "b1", to: "b2" }],
  );
  assert.deepEqual(ordered, ["a1", "a2", "b1", "b2", "s1", "s2"]);

  // Extra treeGap is inserted between EVERY pair of distinct components,
  // including between isolated singletons s1 and s2.
  const stack = layoutDayStack(ordered, forest.componentOf, 60, 16);
  // a1 -> a2 (same tree): +60
  assert.equal(stack.centers[1] - stack.centers[0], 60);
  // a2 -> b1 (different tree): +60 + 16 = 76
  assert.equal(stack.centers[2] - stack.centers[1], 76);
  // b1 -> b2 (same tree): +60
  assert.equal(stack.centers[3] - stack.centers[2], 60);
  // b2 -> s1 (different tree): +76
  assert.equal(stack.centers[4] - stack.centers[3], 76);
  // s1 -> s2 (two isolated singletons -> distinct components!): +76
  assert.equal(stack.centers[5] - stack.centers[4], 76);
  // Exact total height = 6 * 60 + 3 * 16 = 408
  assert.equal(stack.height, 6 * 60 + 3 * 16);

  // Even a legacy interleaved saved order [a1, b1, a2, b2] is normalized so
  // Tree A stays contiguous (never [A, B, A]).
  const repaired = orderContainerDayNodes(
    ["a1", "b1", "a2", "b2"],
    ["a1", "b1", "a2", "b2"],
    forest,
    new Map(),
  );
  assert.deepEqual(repaired, ["a1", "a2", "b1", "b2"]);

  // Non-interleaving drag & snap tests:
  // Layout: Tree A = [a1(y=30), a2(y=90)], Tree B = [b1(y=166), b2(y=226)], Singleton s1(y=302)
  const container = [
    { id: "a1", y: 30 },
    { id: "a2", y: 90 },
    { id: "b1", y: 166 },
    { id: "b2", y: 226 },
    { id: "s1", y: 302 },
  ];

  // 1) Drag a1 slightly below a2 (y=110, still above Tree B midpoint 196): intra-tree reorder!
  const intra = computeNonInterleavingDrop("a1", container, forest.componentOf, 110);
  assert.deepEqual(intra.nextIds, ["a2", "a1", "b1", "b2", "s1"]);
  assert.equal(intra.isTreeMove, false);

  // 2) Drag a1 past Tree B midpoint (y=210, below 196, above s1 302): whole Tree A moves past Tree B!
  const crossTree = computeNonInterleavingDrop("a1", container, forest.componentOf, 210);
  assert.deepEqual(crossTree.nextIds, ["b1", "b2", "a1", "a2", "s1"]);
  assert.equal(crossTree.isTreeMove, true);
  assert.deepEqual(crossTree.movingBlockIds, ["a1", "a2"]);

  // 3) Drag singleton s1 onto the upper half of Tree B (y=180 < midY 196):
  //    snaps ABOVE b1 (between Tree A and Tree B), NEVER splitting [b1, b2]!
  const snapAboveB = computeNonInterleavingDrop("s1", container, forest.componentOf, 180);
  assert.deepEqual(snapAboveB.nextIds, ["a1", "a2", "s1", "b1", "b2"]);

  // 4) Drag singleton s1 onto the lower half of Tree B (y=205 > midY 196):
  //    snaps BELOW b2, NEVER splitting [b1, b2]!
  const snapBelowB = computeNonInterleavingDrop("s1", container, forest.componentOf, 205);
  assert.deepEqual(snapBelowB.nextIds, ["a1", "a2", "b1", "b2", "s1"]);

  // 5) Drag an external node a3 (belonging to Tree A) into container at y=250 (below Tree B):
  //    Tree A stays contiguous — never interleaved with Tree B!
  const compWithA3 = new Map(forest.componentOf);
  compWithA3.set("a3", forest.componentOf.get("a1")!);
  const joinTree = computeNonInterleavingDrop("a3", container, compWithA3, 250);
  const aIndices = joinTree.nextIds
    .map((id, i) => (compWithA3.get(id) === compWithA3.get("a1") ? i : -1))
    .filter((i) => i >= 0);
  assert.deepEqual(aIndices, [aIndices[0], aIndices[0] + 1, aIndices[0] + 2]);
}

/* ---- edge routing ---- */

{
  // Same-day unobstructed downward edge draws a straight vertical line (L).
  const direct = buildNodeEdgePath(
    { x: 100, y: 20, width: 8, height: 8 },
    { x: 100, y: 60, width: 8, height: 8 },
    false,
  );
  assert.ok(direct.includes(" L "), `expected straight vertical line, got ${direct}`);

  // Same-day obstructed edge arcs to the right (C) so it clears middle nodes.
  const bowed = buildNodeEdgePath(
    { x: 100, y: 20, width: 8, height: 8 },
    { x: 100, y: 100, width: 8, height: 8 },
    true,
  );
  assert.ok(bowed.includes(" C "), `expected right-gutter curve, got ${bowed}`);

  // Cross-day forward edge connects right edge of source to left edge of target.
  const cross = buildNodeEdgePath(
    { x: 100, y: 40, width: 160, height: 48 },
    { x: 320, y: 90, width: 160, height: 48 },
    false,
  );
  assert.ok(cross.startsWith("M 180 40 C "), `expected start at right edge 180, got ${cross}`);
  assert.ok(cross.endsWith(" 240 90"), `expected end at left edge 240, got ${cross}`);

  // Reverse/overlapping plan edge produces an S-curve with two cubic segments.
  const rev = buildPlanEdgePath(300, 40, 120, 90);
  assert.equal(rev.path.split(" C ").length - 1, 2);
}

/* ---- drag-out prediction & helpers ---- */

{
  const dayOf = new Map([["n1", "2026-12-01"], ["n2", "2026-12-04"], ["n3", "2026-12-06"]]);
  const plan = { date_start: "2026-12-01", date_end: "2026-12-03", node_ids: ["n1", "n2", "n3"] };
  assert.deepEqual(nodesFallingOut(plan, dayOf), ["n2", "n3"]);
  assert.deepEqual(nodesFallingOut({ ...plan, node_ids: ["missing"] }, dayOf), []);
}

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
