/* The timeline's scale math and the canvas deep link, isolated from React.
 *
 * These are the rules that are easy to get subtly wrong and impossible to see:
 * which window sizes count as a named stop, that the slider maps geometrically
 * so a drag near "周" moves in small steps, and that the canvas route round
 * trips a session and an optional node.
 */

import assert from "node:assert/strict";

/* The modules read `window.localStorage` (toleration for private mode) and
 * `window.location.pathname` (the route's base); node has neither. */
(globalThis as unknown as { window: unknown }).window = {
  location: { pathname: "/" },
  localStorage: {
    getItem: () => null,
    setItem: () => {},
  },
};

const {
  MAX_WINDOW,
  MIN_WINDOW,
  SCALE_ORDER,
  SCALE_WINDOW,
  scaleOf,
  sliderToWindow,
  snapWindow,
  windowShape,
  windowToSlider,
} = await import("../src/timeline");
const { canvasRouteUrl, canvasWindowName, parseCanvasRoute } = await import("../src/canvasRoute");

/* ---- named stops ---- */

for (const scale of SCALE_ORDER) {
  const days = SCALE_WINDOW[scale];
  assert.equal(scaleOf(days), scale);
  /* A free value a couple of days off still reads as that stop, and settles
   * onto it: that is what "click uses the preset, drag is free" means. */
  assert.equal(scaleOf(days + 2), scale);
  assert.equal(snapWindow(days + 2), days);
  assert.equal(snapWindow(days - 2), days);
}
assert.equal(scaleOf(50), null);
assert.equal(snapWindow(50), 50, "a value far from every stop keeps its free size");

/* Ordering is the slider's left-to-right order. */
assert.deepEqual(SCALE_ORDER, ["week", "biweek", "month", "quarter"]);
assert.ok(SCALE_WINDOW.week < SCALE_WINDOW.biweek);
assert.ok(SCALE_WINDOW.biweek < SCALE_WINDOW.month);
assert.ok(SCALE_WINDOW.month < SCALE_WINDOW.quarter);

/* ---- slider ↔ days ---- */

assert.equal(windowToSlider(MIN_WINDOW), 0);
assert.equal(windowToSlider(MAX_WINDOW), 1);
assert.equal(sliderToWindow(0), MIN_WINDOW);
assert.equal(sliderToWindow(1), MAX_WINDOW);
/* Clamped at both ends rather than extrapolating off the rail. */
assert.equal(sliderToWindow(-0.5), MIN_WINDOW);
assert.equal(sliderToWindow(1.5), MAX_WINDOW);
assert.equal(windowToSlider(0), 0);
assert.equal(windowToSlider(10_000), 1);

/* Round trip stays within a day — the slider stores days, not floats. */
for (const days of [MIN_WINDOW, 9, 21, 32, 91, MAX_WINDOW]) {
  const back = sliderToWindow(windowToSlider(days));
  assert.ok(Math.abs(back - days) <= 1, `${days} round tripped to ${back}`);
}

/* Geometric, not linear: the step from the smallest stop is finer than the
 * step from the largest, so dragging near 「周」 is not a jump per pixel. */
const nearSmall = sliderToWindow(windowToSlider(MIN_WINDOW) + 0.02) - MIN_WINDOW;
const nearLarge = MAX_WINDOW - sliderToWindow(windowToSlider(MAX_WINDOW) - 0.02);
assert.ok(nearLarge > nearSmall, "a fixed slider step covers fewer days at the small end");

/* ---- window shape ---- */

assert.deepEqual(windowShape(21), { past: 14, future: 7 });
for (const days of [MIN_WINDOW, 21, 32, MAX_WINDOW]) {
  const { past, future } = windowShape(days);
  assert.ok(past >= 0 && future >= 0, "neither side is negative");
  assert.equal(past + future, Math.max(MIN_WINDOW, Math.min(MAX_WINDOW, days)));
  assert.ok(past >= future, "the window stays past-heavy");
}
/* Out-of-range input is clamped, never zero-width. */
assert.equal(windowShape(1).past + windowShape(1).future, MIN_WINDOW);
assert.equal(windowShape(9_999).past + windowShape(9_999).future, MAX_WINDOW);

/* ---- canvas route ---- */

assert.deepEqual(parseCanvasRoute("#/canvas?session=p1"), { sessionId: "p1", nodeId: null });
assert.deepEqual(parseCanvasRoute("#/canvas?session=p1&node=n1"), { sessionId: "p1", nodeId: "n1" });
assert.deepEqual(parseCanvasRoute("/canvas?session=a%20b"), { sessionId: "a b", nodeId: null });
assert.equal(parseCanvasRoute("#/canvas"), null);
assert.equal(parseCanvasRoute("#/canvas?session="), null);
assert.equal(parseCanvasRoute("#/canvasx?session=p1"), null);
assert.equal(parseCanvasRoute("#/code?session=p1"), null);
assert.equal(parseCanvasRoute(""), null);
/* An empty node is "no node", not the empty string. */
assert.equal(parseCanvasRoute("#/canvas?session=p1&node=")?.nodeId, null);

const withNode = canvasRouteUrl("p 1", "n 2");
assert.equal(parseCanvasRoute(withNode.slice(withNode.indexOf("#")))?.sessionId, "p 1");
assert.equal(canvasRouteUrl("p1"), "/#/canvas?session=p1");
assert.equal(canvasWindowName("p1"), "miniclaw2-canvas-p1");

console.log("timeline-scale ok");
