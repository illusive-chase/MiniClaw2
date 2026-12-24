/* Home-screen arrangement as pure functions (design §4.2–§4.3).
 *
 * Every edit the home screen makes — drag reorder, merge into a folder, pull
 * out, dissolve, rename — is a function from one `HomeItem[]` to the next. No
 * DOM, no fetch: that keeps them testable, and lets a 409 from `PUT /home` be
 * resolved by replaying the same edit on the freshly fetched layout.
 */
import type { HomeFolder, HomeItem } from "./types";

export const NEW_FOLDER_NAME = "新建组";
export const UNNAMED_FOLDER = "未命名组";
export const MAX_FOLDER_NAME_LENGTH = 40;

/** Stable key for a home slot, shared by React keys, drag state, and FLIP. */
export type SlotKey = `p:${string}` | `f:${string}`;

export function slotKey(item: HomeItem): SlotKey {
  return "project" in item ? `p:${item.project}` : `f:${item.folder.id}`;
}

export function isFolder(item: HomeItem): item is { folder: HomeFolder } {
  return "folder" in item;
}

export function projectIds(items: readonly HomeItem[]): string[] {
  return items.flatMap((item) => ("project" in item ? [item.project] : item.folder.projects));
}

export function folderOf(items: readonly HomeItem[], projectId: string): HomeFolder | null {
  for (const item of items) {
    if (isFolder(item) && item.folder.projects.includes(projectId)) return item.folder;
  }
  return null;
}

export function findFolder(items: readonly HomeItem[], folderId: string): HomeFolder | null {
  for (const item of items) {
    if (isFolder(item) && item.folder.id === folderId) return item.folder;
  }
  return null;
}

export function indexOfSlot(items: readonly HomeItem[], key: SlotKey): number {
  return items.findIndex((item) => slotKey(item) === key);
}

export function newFolderId(existing: readonly HomeItem[]): string {
  const taken = new Set(existing.filter(isFolder).map((item) => item.folder.id));
  for (;;) {
    const bytes = new Uint8Array(4);
    crypto.getRandomValues(bytes);
    const id = "g_" + [...bytes].map((byte) => byte.toString(16).padStart(2, "0")).join("");
    if (!taken.has(id)) return id;
  }
}

function moveWithin<T>(list: readonly T[], from: number, to: number): T[] {
  const next = [...list];
  const [moved] = next.splice(from, 1);
  next.splice(to, 0, moved);
  return next;
}

/** Move a top-level slot to `to` (clamped). A no-op returns the same array. */
export function moveSlot(items: readonly HomeItem[], key: SlotKey, to: number): HomeItem[] {
  const from = indexOfSlot(items, key);
  const target = Math.max(0, Math.min(items.length - 1, to));
  if (from < 0 || from === target) return items as HomeItem[];
  return moveWithin(items, from, target);
}

/** Reorder a project inside its folder. */
export function moveInFolder(
  items: readonly HomeItem[],
  folderId: string,
  projectId: string,
  to: number,
): HomeItem[] {
  return items.map((item) => {
    if (!isFolder(item) || item.folder.id !== folderId) return item;
    const from = item.folder.projects.indexOf(projectId);
    const target = Math.max(0, Math.min(item.folder.projects.length - 1, to));
    if (from < 0 || from === target) return item;
    return { folder: { ...item.folder, projects: moveWithin(item.folder.projects, from, target) } };
  });
}

/** Drop `projectId` onto a top-level slot: append to a folder, or pair two
 * projects into a new folder in the target's place. Folders never nest, so a
 * folder cannot be the dragged item. */
export function mergeInto(
  items: readonly HomeItem[],
  targetKey: SlotKey,
  projectId: string,
  folderId: string = newFolderId(items),
): { items: HomeItem[]; folderId: string; created: boolean } | null {
  if (targetKey === `p:${projectId}`) return null;
  const without = items.filter((item) => !("project" in item && item.project === projectId));
  const index = indexOfSlot(without, targetKey);
  if (index < 0) return null;
  const target = without[index];
  const next = [...without];
  if (isFolder(target)) {
    next[index] = { folder: { ...target.folder, projects: [...target.folder.projects, projectId] } };
    return { items: next, folderId: target.folder.id, created: false };
  }
  next[index] = { folder: { id: folderId, name: NEW_FOLDER_NAME, projects: [target.project, projectId] } };
  return { items: next, folderId, created: true };
}

/** Take a project out of its folder and place it right after that folder. The
 * folder disappears when its last member leaves. */
export function pullOut(items: readonly HomeItem[], projectId: string): HomeItem[] {
  const next: HomeItem[] = [];
  for (const item of items) {
    if (!isFolder(item) || !item.folder.projects.includes(projectId)) {
      next.push(item);
      continue;
    }
    const rest = item.folder.projects.filter((id) => id !== projectId);
    if (rest.length) next.push({ folder: { ...item.folder, projects: rest } });
    next.push({ project: projectId });
  }
  return next;
}

/** Members return to the folder's place, in folder order. */
export function dissolve(items: readonly HomeItem[], folderId: string): HomeItem[] {
  return items.flatMap((item) =>
    isFolder(item) && item.folder.id === folderId
      ? item.folder.projects.map((project) => ({ project }))
      : [item],
  );
}

/** Move a project into an existing folder (sidebar "所在组"), from anywhere. */
export function moveToFolder(items: readonly HomeItem[], projectId: string, folderId: string): HomeItem[] {
  const current = folderOf(items, projectId);
  if (current?.id === folderId) return items as HomeItem[];
  const detached = current ? pullOut(items, projectId) : (items as HomeItem[]);
  const merged = mergeInto(detached, `f:${folderId}`, projectId);
  return merged ? merged.items : (items as HomeItem[]);
}

/** Wrap a project in a brand-new single-member folder, in place. */
export function wrapInNewFolder(
  items: readonly HomeItem[],
  projectId: string,
  folderId: string = newFolderId(items),
): HomeItem[] {
  const detached = folderOf(items, projectId) ? pullOut(items, projectId) : (items as HomeItem[]);
  return detached.map((item) =>
    "project" in item && item.project === projectId
      ? { folder: { id: folderId, name: NEW_FOLDER_NAME, projects: [projectId] } }
      : item,
  );
}

/** Rename keeps whatever the user typed; trimming and the empty-name fallback
 * happen on commit (`commitFolderName`) so the input does not fight the caret. */
export function renameFolder(items: readonly HomeItem[], folderId: string, name: string): HomeItem[] {
  return items.map((item) =>
    isFolder(item) && item.folder.id === folderId ? { folder: { ...item.folder, name } } : item,
  );
}

export function commitFolderName(name: string): string {
  const trimmed = name.trim().slice(0, MAX_FOLDER_NAME_LENGTH);
  return trimmed || UNNAMED_FOLDER;
}

/** Client-side mirror of the server's read-time convergence: drop ids that are
 * gone, then append unlisted projects in the given order. Used for optimistic
 * updates after create/archive so the grid never waits for a refetch. */
export function reconcile(items: readonly HomeItem[], activeIds: readonly string[]): HomeItem[] {
  const active = new Set(activeIds);
  const next: HomeItem[] = [];
  for (const item of items) {
    if ("project" in item) {
      if (active.has(item.project)) next.push(item);
      continue;
    }
    const kept = item.folder.projects.filter((id) => active.has(id));
    if (kept.length) next.push({ folder: { ...item.folder, projects: kept } });
  }
  const listed = new Set(projectIds(next));
  for (const id of activeIds) {
    if (!listed.has(id)) {
      next.push({ project: id });
      listed.add(id);
    }
  }
  return next;
}

/** Make every folder name storable before a `PUT`. */
export function normalizeForSave(items: readonly HomeItem[]): HomeItem[] {
  return items.map((item) =>
    isFolder(item) ? { folder: { ...item.folder, name: commitFolderName(item.folder.name) } } : item,
  );
}

export type SlotBadges = {
  /** Nodes blocked on a human. */
  waiting: number;
  /** Unread error nodes. */
  errors: number;
  running: number;
};

export const NO_BADGES: SlotBadges = { waiting: 0, errors: 0, running: 0 };

/** A folder's badge sums its members. */
export function folderBadges(
  folder: HomeFolder,
  byProject: ReadonlyMap<string, SlotBadges>,
): SlotBadges {
  const total = { waiting: 0, errors: 0, running: 0 };
  for (const id of folder.projects) {
    const badges = byProject.get(id);
    if (!badges) continue;
    total.waiting += badges.waiting;
    total.errors += badges.errors;
    total.running += badges.running;
  }
  return total;
}

/* ---- grid geometry ----
 *
 * Plain boxes in viewport pixels, fed measured cell rects by the gesture hook
 * and keyboard navigation. A project fills one 96×96 cell; a folder spans a
 * 2×2 block of them, gaps included. Either way the tile sits 16px in from the
 * sides and 4px down, and the bottom 28px hold the label row — so a block's
 * tile covers exactly the four tiles it replaces, and its label lines up with
 * the labels of its second row.
 *
 * A block's tile is one pitch plus one tile on each axis, so it is square
 * exactly when the row and column pitches match. Square cells with one gap on
 * both axes (96 + 10) give that at the original column density: the block's
 * tile comes out 170×170 with all four edges on the grid's lines. */

export type Box = { left: number; top: number; width: number; height: number };
export type Point = { x: number; y: number };

export const GRID = { cellW: 96, cellH: 96, gapX: 10, gapY: 10 } as const;
const PITCH_X = GRID.cellW + GRID.gapX;
const PITCH_Y = GRID.cellH + GRID.gapY;
export const TILE_INSET = { x: 16, top: 4, bottom: 28 } as const;

export function tileBox(cell: Box): Box {
  return {
    left: cell.left + TILE_INSET.x,
    top: cell.top + TILE_INSET.top,
    width: cell.width - 2 * TILE_INSET.x,
    height: cell.height - TILE_INSET.top - TILE_INSET.bottom,
  };
}

export function tileCenter(cell: Box): Point {
  const tile = tileBox(cell);
  return { x: tile.left + tile.width / 2, y: tile.top + tile.height / 2 };
}

/** A folder's 2×2 block (202×202) and the square tile inside it (170×170). */
export const BLOCK = { width: GRID.cellW * 2 + GRID.gapX, height: GRID.cellH * 2 + GRID.gapY } as const;
export const BLOCK_TILE = tileBox({ left: 0, top: 0, ...BLOCK });

/** Once a merge on a tile is pending, its zone reaches this far past the
 * tile's edge: a tremor at the edge must not flip it into a reorder. */
export const MERGE_HOLD_PX = 10;

/** What resting the dragged tile's center over a root cell proposes:
 * `merge` on the tile itself; `before`/`after` in the bands to its left and
 * right (the gaps between tiles); nothing above or below it.
 *
 * The side bands insert *next to* the target rather than taking its place,
 * so approaching a tile from the side never pushes it away from the pointer —
 * which is what made merging nearly impossible before. */
export type Hover = "merge" | "before" | "after" | null;

export function classifyHover(probe: Point, cell: Box, holding = false): Hover {
  const tile = tileBox(cell);
  const grow = holding ? MERGE_HOLD_PX : 0;
  if (
    probe.x >= tile.left - grow
    && probe.x <= tile.left + tile.width + grow
    && probe.y >= tile.top - grow
    && probe.y <= tile.top + tile.height + grow
  ) {
    return "merge";
  }
  if (probe.x < tile.left) return "before";
  if (probe.x > tile.left + tile.width) return "after";
  return null;
}

/** Final index for the item at `from` so it lands on `side` of the item now
 * at `target` — the index `moveSlot` takes. */
export function insertionIndex(from: number, target: number, side: "before" | "after"): number {
  const to = side === "before" ? target : target + 1;
  return from < to ? to - 1 : to;
}

export type Placement = { col: number; row: number; span: 1 | 2 };

export function spanOf(item: HomeItem): 1 | 2 {
  return isFolder(item) ? 2 : 1;
}

/** Mirror of CSS grid's sparse row auto-placement for 1×1 projects and 2×2
 * folders: strict order, and a folder that does not fit at the end of a row
 * moves to the next one, leaving the hole behind it. */
export function gridPlacement(items: readonly HomeItem[], columns: number): Placement[] {
  const cols = Math.max(1, Math.floor(columns));
  const taken = new Set<number>();
  const free = (row: number, col: number, size: number) => {
    for (let r = row; r < row + size; r += 1) {
      for (let c = col; c < col + size; c += 1) if (taken.has(r * cols + c)) return false;
    }
    return true;
  };
  let row = 0;
  let col = 0;
  return items.map((item) => {
    const span = spanOf(item);
    const size = Math.min(span, cols);
    for (;;) {
      if (col + size > cols) {
        row += 1;
        col = 0;
        continue;
      }
      if (free(row, col, size)) break;
      col += 1;
    }
    for (let r = row; r < row + size; r += 1) {
      for (let c = col; c < col + size; c += 1) taken.add(r * cols + c);
    }
    const placed = { col, row, span };
    col += size;
    return placed;
  });
}

/** The index to move `key` to so its cell lands nearest `goal` (its ghost's
 * top-left, relative to the first cell). Staying put wins unless another
 * index is closer by more than `hysteresis` px. Used for dragging a 2×2
 * folder, where "the cell under the pointer" does not say where it fits. */
export function nearestIndex(
  items: readonly HomeItem[],
  key: SlotKey,
  columns: number,
  goal: Point,
  hysteresis = 0,
): number {
  const from = indexOfSlot(items, key);
  if (from < 0) return -1;
  const distance = (index: number) => {
    const arranged = index === from ? items : moveSlot(items, key, index);
    const cell = gridPlacement(arranged, columns)[index];
    return Math.hypot(cell.col * PITCH_X - goal.x, cell.row * PITCH_Y - goal.y);
  };
  let best = from;
  let bestDistance = distance(from) - hysteresis;
  for (let index = 0; index < items.length; index += 1) {
    if (index === from) continue;
    const d = distance(index);
    if (d < bestDistance) {
      best = index;
      bestDistance = d;
    }
  }
  return best;
}

export type Direction = "left" | "right" | "up" | "down";

/** Arrow-key neighbour among laid-out slots. Left and right follow reading
 * order; up and down pick the nearest row wholly above or below, then the slot
 * closest in x — so a 2×2 block is one stop, not two, and is never skipped. */
export function neighborIndex(boxes: readonly Box[], from: number, direction: Direction): number {
  const here = boxes[from];
  if (!here) return -1;
  if (direction === "left") return from > 0 ? from - 1 : -1;
  if (direction === "right") return from < boxes.length - 1 ? from + 1 : -1;
  const centerX = (box: Box) => box.left + box.width / 2;
  let best = -1;
  let bestGap = Infinity;
  let bestDx = Infinity;
  boxes.forEach((box, index) => {
    if (index === from) return;
    const gap = direction === "down"
      ? box.top - (here.top + here.height)
      : here.top - (box.top + box.height);
    if (gap < -0.5) return;
    const dx = Math.abs(centerX(box) - centerX(here));
    if (gap < bestGap - 0.5 || (Math.abs(gap - bestGap) <= 0.5 && dx < bestDx)) {
      best = index;
      bestGap = gap;
      bestDx = dx;
    }
  });
  return best;
}
