/* Binding a principle or skill card to a node by dragging a wire.
 *
 * The rule is shared by the tile highlight, the canvas release, and App's
 * attach handlers, so a drift here would show up as a tile that lights up but
 * refuses the drop (or the reverse). */

import assert from "node:assert/strict";

import {
  bindingRejection,
  canBindContextToNode,
  contextEntryKindOf,
  hasContextEntry,
  normalizeContextEntryId,
} from "../src/canvas/contextWiring";
import type { NodeInfo } from "../src/types";

function node(over: Partial<NodeInfo> = {}): NodeInfo {
  return {
    id: "n1",
    project_id: "p1",
    kind: "agent",
    state: "virtual",
    provider: "claude",
    model_preset_id: "gpt-5.5",
    prompt: "",
    prompt_draft: "do the thing",
    category: "regular",
    planspace_id: "lane-a",
    created_at: 0,
    ...over,
  } as NodeInfo;
}

/* Id spelling: namespaced ids pass through, bare slugs gain their namespace. */
{
  assert.equal(normalizeContextEntryId("principle", "tdd"), "principles.tdd");
  assert.equal(normalizeContextEntryId("principle", "principles.tdd"), "principles.tdd");
  assert.equal(normalizeContextEntryId("skill", "pdf"), "skills.pdf");
  assert.equal(normalizeContextEntryId("skill", "  "), null);
  assert.equal(normalizeContextEntryId("skill", null), null);
  assert.equal(contextEntryKindOf("skills.pdf"), "skill");
  assert.equal(contextEntryKindOf("principles.tdd"), "principle");
  assert.equal(contextEntryKindOf("planspaces.x"), null);
}

/* An editable virtual accepts both kinds. */
{
  const target = node();
  assert.equal(canBindContextToNode("principle", "principles.tdd", target, true), true);
  assert.equal(canBindContextToNode("skill", "skills.pdf", target, true), true);
}

/* The same gates the library drop already enforces. */
{
  const cases: Array<[string, ReturnType<typeof bindingRejection>, Parameters<typeof bindingRejection>]> = [
    ["missing", "target-missing", ["skill", "skills.pdf", undefined, true]],
    ["op", "target-not-agent", ["skill", "skills.pdf", node({ kind: "op" } as Partial<NodeInfo>), true]],
    ["foreign/read-only", "target-locked", ["skill", "skills.pdf", node(), false]],
    ["running", "target-not-virtual", ["skill", "skills.pdf", node({ state: "running" } as Partial<NodeInfo>), true]],
    ["obsolete", "target-obsolete", ["skill", "skills.pdf", node({ obsolete_reason: "x" }), true]],
    [
      "cold start rejects principles",
      "principle-unavailable",
      ["principle", "principles.tdd", node({ agent_op_kind: "cold_start" } as Partial<NodeInfo>), true],
    ],
  ];
  for (const [label, expected, args] of cases) {
    assert.equal(bindingRejection(...args), expected, label);
  }
}

/* Already-bound entries refuse, under either spelling, so a second drag does
 * not light the tile up for a write that would be a no-op. */
{
  const target = node({
    pending_extra_principles: ["tdd"],
    pending_extra_skills: [{ id: "skills.pdf", suggest: false }],
  });
  assert.equal(hasContextEntry(target, "principle", "principles.tdd"), true);
  assert.equal(hasContextEntry(target, "skill", "pdf"), true);
  assert.equal(
    bindingRejection("principle", "principles.tdd", target, true),
    "already-bound",
  );
  assert.equal(bindingRejection("skill", "skills.pdf", target, true), "already-bound");
  assert.equal(bindingRejection("skill", "skills.xlsx", target, true), null);
}

console.log("context-wiring: ok");
