/* The canvas page's hash route: `#/canvas?session=<sid>&node=<nid>`.
 *
 * Every canvas jump from the timeline opens one of these in a new tab, so the
 * timeline itself is never torn down by a look at the graph. The hash, not a
 * path, for the same reason as the code-reading page (see `codeRoute.ts`):
 * production serves `dist/` without SPA fallback, so a path route would 404.
 */

export type CanvasRoute = { sessionId: string; nodeId: string | null };

export function parseCanvasRoute(hash: string): CanvasRoute | null {
  const raw = hash.startsWith("#") ? hash.slice(1) : hash;
  if (raw !== "/canvas" && !raw.startsWith("/canvas?")) return null;
  const query = raw.includes("?") ? raw.slice(raw.indexOf("?") + 1) : "";
  const params = new URLSearchParams(query);
  const session = params.get("session") ?? "";
  if (!session) return null;
  const node = params.get("node") ?? "";
  return { sessionId: session, nodeId: node || null };
}

export function canvasRouteUrl(sessionId: string, nodeId?: string | null): string {
  const params = new URLSearchParams({ session: sessionId });
  if (nodeId) params.set("node", nodeId);
  return `${window.location.pathname}#/canvas?${params.toString()}`;
}

/** One canvas tab per project: a second jump focuses the existing one. */
export function canvasWindowName(sessionId: string): string {
  return `miniclaw2-canvas-${sessionId}`;
}

/**
 * Open a project (optionally focused on one node) in its own tab.
 *
 * Returns the resolved URL, or `null` when the browser blocked the popup —
 * the caller decides how to say so, since only it knows the surrounding UI.
 * The window name, not `noopener`, is what lets a second jump reuse the first
 * tab; the opener is cut by hand instead.
 */
export function openCanvasTab(sessionId: string, nodeId?: string | null): string | null {
  const url = new URL(canvasRouteUrl(sessionId, nodeId), window.location.href).href;
  let tab: Window | null = null;
  try {
    tab = window.open(url, canvasWindowName(sessionId));
  } catch {
    tab = null;
  }
  if (!tab) return null;
  tab.opener = null;
  tab.focus();
  return url;
}
