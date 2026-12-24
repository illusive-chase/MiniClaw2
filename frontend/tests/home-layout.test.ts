import assert from "node:assert/strict";
import type { HomeItem } from "../src/types";
import {
  BLOCK,
  BLOCK_TILE,
  GRID,
  NEW_FOLDER_NAME,
  UNNAMED_FOLDER,
  classifyHover,
  commitFolderName,
  dissolve,
  folderBadges,
  folderOf,
  gridPlacement,
  insertionIndex,
  mergeInto,
  moveInFolder,
  moveSlot,
  moveToFolder,
  nearestIndex,
  neighborIndex,
  normalizeForSave,
  projectIds,
  pullOut,
  reconcile,
  renameFolder,
  slotKey,
  tileBox,
  tileCenter,
  wrapInNewFolder,
} from "../src/homeLayout";

const p = (project: string): HomeItem => ({ project });
const f = (id: string, name: string, ...projects: string[]): HomeItem => ({ folder: { id, name, projects } });

// slot keys and lookups
assert.equal(slotKey(p("a")), "p:a");
assert.equal(slotKey(f("g_1", "x", "a")), "f:g_1");
assert.deepEqual(projectIds([p("a"), f("g_1", "x", "b", "c"), p("d")]), ["a", "b", "c", "d"]);
assert.equal(folderOf([p("a"), f("g_1", "x", "b")], "b")?.id, "g_1");
assert.equal(folderOf([p("a")], "a"), null);

// reorder
{
  const items = [p("a"), p("b"), f("g_1", "x", "c"), p("d")];
  assert.deepEqual(moveSlot(items, "p:a", 2).map(slotKey), ["p:b", "f:g_1", "p:a", "p:d"]);
  assert.deepEqual(moveSlot(items, "f:g_1", 0).map(slotKey), ["f:g_1", "p:a", "p:b", "p:d"]);
  assert.deepEqual(moveSlot(items, "p:d", 99).map(slotKey), items.map(slotKey));
  assert.equal(moveSlot(items, "p:a", 0), items, "a no-op keeps identity");
  const inside = moveInFolder([f("g_1", "x", "a", "b", "c")], "g_1", "a", 2);
  assert.deepEqual(inside, [f("g_1", "x", "b", "c", "a")]);
}

// merging creates a folder in the target's place, or appends to one
{
  const created = mergeInto([p("a"), p("b"), p("c")], "p:c", "a", "g_new");
  assert.ok(created);
  assert.equal(created.created, true);
  assert.deepEqual(created.items, [p("b"), f("g_new", NEW_FOLDER_NAME, "c", "a")]);

  const appended = mergeInto([p("a"), f("g_1", "Web", "b"), p("c")], "f:g_1", "c");
  assert.ok(appended);
  assert.equal(appended.created, false);
  assert.equal(appended.folderId, "g_1");
  assert.deepEqual(appended.items, [p("a"), f("g_1", "Web", "b", "c")]);

  assert.equal(mergeInto([p("a")], "p:a", "a"), null, "cannot merge onto itself");
  assert.equal(mergeInto([p("a")], "p:zz", "a"), null, "unknown target");
}

// pulling out places the project after its folder; the last one out removes it
{
  const items = [p("a"), f("g_1", "x", "b", "c"), p("d")];
  assert.deepEqual(pullOut(items, "b"), [p("a"), f("g_1", "x", "c"), p("b"), p("d")]);
  assert.deepEqual(pullOut([f("g_1", "x", "b")], "b"), [p("b")]);
}

// dissolving returns members in order to the folder's place
assert.deepEqual(
  dissolve([p("a"), f("g_1", "x", "c", "b"), p("d")], "g_1"),
  [p("a"), p("c"), p("b"), p("d")],
);

// sidebar "所在组"
{
  const items = [p("a"), f("g_1", "x", "b"), f("g_2", "y", "c")];
  assert.deepEqual(moveToFolder(items, "a", "g_2"), [f("g_1", "x", "b"), f("g_2", "y", "c", "a")]);
  // Leaving g_1 empties it, so it disappears.
  assert.deepEqual(moveToFolder(items, "b", "g_2"), [p("a"), f("g_2", "y", "c", "b")]);
  assert.equal(moveToFolder(items, "b", "g_1"), items);
  assert.deepEqual(wrapInNewFolder(items, "a", "g_n"), [f("g_n", NEW_FOLDER_NAME, "a"), f("g_1", "x", "b"), f("g_2", "y", "c")]);
}

// folder names
assert.deepEqual(renameFolder([f("g_1", "x", "a")], "g_1", "  draft "), [f("g_1", "  draft ", "a")]);
assert.equal(commitFolderName("  模型研究  "), "模型研究");
assert.equal(commitFolderName("   "), UNNAMED_FOLDER);
assert.equal(commitFolderName("x".repeat(60)).length, 40);
assert.deepEqual(normalizeForSave([f("g_1", " ", "a"), p("b")]), [f("g_1", UNNAMED_FOLDER, "a"), p("b")]);

// reconcile mirrors the server: prune, then append in the given order
assert.deepEqual(
  reconcile([p("gone"), f("g_1", "x", "gone2"), f("g_2", "y", "a", "gone3"), p("b")], ["c", "a", "b"]),
  [f("g_2", "y", "a"), p("b"), p("c")],
);

// folder badges sum their members
{
  const byProject = new Map([
    ["a", { waiting: 2, errors: 0, running: 1 }],
    ["b", { waiting: 1, errors: 1, running: 0 }],
  ]);
  const folder = { id: "g_1", name: "x", projects: ["a", "b", "c"] };
  assert.deepEqual(folderBadges(folder, byProject), { waiting: 3, errors: 1, running: 1 });
}


// grid geometry: a project is a 96×96 cell, a folder a 202×202 block with a square tile
{
  const cell = { left: 0, top: 0, width: 96, height: 96 };
  assert.deepEqual(tileBox(cell), { left: 16, top: 4, width: 64, height: 64 });
  assert.deepEqual(tileCenter(cell), { x: 48, y: 36 });
  assert.deepEqual(BLOCK, { width: 202, height: 202 });
  assert.deepEqual(BLOCK_TILE, { left: 16, top: 4, width: 170, height: 170 });
  // column and row pitch match, which is what makes the block's tile square
  assert.equal(GRID.cellW + GRID.gapX, GRID.cellH + GRID.gapY);
  // the block's tile spans exactly the four 64px tiles it replaces
  assert.equal(BLOCK_TILE.left + BLOCK_TILE.width, GRID.cellW + GRID.gapX + 16 + 64);
  assert.equal(BLOCK_TILE.top + BLOCK_TILE.height, GRID.cellH + GRID.gapY + 4 + 64);
}

// hover zones: the tile body merges, the side margins insert, above/below do nothing
{
  const cell = { left: 100, top: 0, width: 96, height: 96 };
  assert.equal(classifyHover({ x: 148, y: 36 }, cell), "merge", "center");
  assert.equal(classifyHover({ x: 117, y: 5 }, cell), "merge", "just inside the tile corner");
  assert.equal(classifyHover({ x: 110, y: 36 }, cell), "before", "left margin");
  assert.equal(classifyHover({ x: 190, y: 36 }, cell), "after", "right margin");
  assert.equal(classifyHover({ x: 148, y: 90 }, cell), null, "label row");
  // a pending merge survives a tremor just past the tile edge
  assert.equal(classifyHover({ x: 110, y: 36 }, cell, true), "merge");
  assert.equal(classifyHover({ x: 104, y: 36 }, cell, true), "before");
  const block = { left: 0, top: 0, width: 202, height: 202 };
  assert.equal(classifyHover({ x: 30, y: 160 }, block), "merge", "a folder's whole tile accepts a drop");
  assert.equal(classifyHover({ x: 100, y: 185 }, block), null, "a folder's label row");
  assert.equal(classifyHover({ x: 8, y: 100 }, block), "before");
}

// insertion: "after A" and "before B" land on the same index
{
  assert.equal(insertionIndex(0, 2, "before"), 1);
  assert.equal(insertionIndex(0, 1, "after"), 1);
  assert.equal(insertionIndex(3, 1, "before"), 1);
  assert.equal(insertionIndex(3, 0, "after"), 1);
  assert.equal(insertionIndex(1, 0, "after"), 1, "the gap the slot already sits in is a no-op");
  assert.equal(insertionIndex(1, 2, "before"), 1);
  const items = [p("a"), p("b"), p("c"), p("d")];
  assert.deepEqual(moveSlot(items, "p:d", insertionIndex(3, 0, "after")).map(slotKey), ["p:a", "p:d", "p:b", "p:c"]);
}

// placement mirrors CSS sparse auto-placement: strict order, holes allowed
{
  const items = [p("a"), p("b"), p("c"), f("g_1", "x", "d"), p("e"), p("f"), p("g")];
  const at = gridPlacement(items, 4).map(({ col, row }) => `${col},${row}`);
  // the folder does not fit after c (one column left), so it wraps and leaves a hole at 3,0
  assert.deepEqual(at, ["0,0", "1,0", "2,0", "0,1", "2,1", "3,1", "2,2"]);
  assert.deepEqual(gridPlacement([f("g_1", "x", "a"), f("g_2", "y", "b")], 4).map(({ col, row }) => `${col},${row}`), ["0,0", "2,0"]);
  assert.equal(gridPlacement(items, 4)[3].span, 2);
}

// dragging a folder block: the index whose layout puts it nearest the ghost
{
  const pitch = { x: 106, y: 106 };
  const items = [f("g_1", "x", "a"), p("b"), p("c"), p("d"), p("e"), p("f")];
  assert.equal(nearestIndex(items, "f:g_1", 4, { x: 0, y: 0 }), 0);
  // ghost over columns 2–3 of the first row: b and c go first
  assert.equal(nearestIndex(items, "f:g_1", 4, { x: 2 * pitch.x, y: 0 }), 2);
  // hysteresis keeps it put while the ghost is only a little closer elsewhere
  assert.equal(nearestIndex(items, "f:g_1", 4, { x: 60, y: 0 }), 1);
  assert.equal(nearestIndex(items, "f:g_1", 4, { x: 60, y: 0 }, 24), 0);
  assert.equal(nearestIndex(items, "f:g_1", 4, { x: 2 * pitch.x, y: 0 }, 24), 2);
  assert.equal(nearestIndex(items, "f:zz", 4, { x: 0, y: 0 }), -1);
}

// arrow keys: a 2×2 block is one stop, never skipped
{
  const box = (col: number, row: number, span = 1) => ({
    left: col * 106,
    top: row * 106,
    width: span === 2 ? 202 : 96,
    height: span === 2 ? 202 : 96,
  });
  // 4 columns:  a b c .  /  F F e f  /  F F g .
  const boxes = [box(0, 0), box(1, 0), box(2, 0), box(0, 1, 2), box(2, 1), box(3, 1), box(2, 2)];
  assert.equal(neighborIndex(boxes, 0, "down"), 3, "down from a lands on the folder");
  assert.equal(neighborIndex(boxes, 1, "down"), 3, "and so does down from b");
  assert.equal(neighborIndex(boxes, 3, "up"), 0, "up from the folder picks the nearest by x");
  assert.equal(neighborIndex(boxes, 3, "down"), -1, "nothing below the folder in its columns' rows");
  assert.equal(neighborIndex(boxes, 6, "up"), 4);
  assert.equal(neighborIndex(boxes, 4, "left"), 3);
  assert.equal(neighborIndex(boxes, 0, "left"), -1);
  assert.equal(neighborIndex(boxes, 6, "right"), -1);
}

console.log("主屏排列纯函数测试通过：重排、建组、移出、解散、所在组、组名、对账、角标汇总，以及网格几何（悬停分区、插入位、2×2 摆放、方向键邻居）");
