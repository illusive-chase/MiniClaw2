/* Rules for binding a principle or a skill card to a node by dragging.
 *
 * Same gesture and same write as the two attach paths that already exist —
 * dropping a library chip on a virtual tile (`Canvas`'s HTML5 drop handler) and
 * the library preview modal's attach button — this is only a third way to say
 * it. So the eligibility rule lives here once, and all three read it.
 *
 * Kept free of React and React Flow types so it can be tested as a function.
 */

import type { NodeInfo } from "../types";
import { extraPrinciplesAvailable, nodeClassification } from "../nodeUtil";

export type ContextEntryKind = "principle" | "skill";

/** Prefix each library namespace uses in plug and selection ids. */
const PREFIX: Record<ContextEntryKind, string> = {
  principle: "principles.",
  skill: "skills.",
};

/** Ids are stored with their namespace (`principles.<slug>`) from the library,
 * while older records and hand-edited manifests carry the bare slug. Writes use
 * the namespaced form either way; this only reads. */
export function normalizeContextEntryId(
  kind: ContextEntryKind,
  raw: string | null | undefined,
): string | null {
  const value = (raw ?? "").trim();
  if (!value) return null;
  return value.includes(".")
    ? value
    : `${PREFIX[kind]}${value}`;
}

export function contextEntryKindOf(entryId: string): ContextEntryKind | null {
  if (entryId.startsWith(PREFIX.principle)) return "principle";
  if (entryId.startsWith(PREFIX.skill)) return "skill";
  return null;
}

/** Whether `target` already carries `entryId` in the field a drop would append
 * to, under either spelling. */
export function hasContextEntry(
  target: NodeInfo,
  kind: ContextEntryKind,
  entryId: string,
): boolean {
  if (kind === "principle") {
    const wanted = normalizeContextEntryId("principle", entryId);
    return (target.pending_extra_principles ?? []).some(
      (raw) => normalizeContextEntryId("principle", raw) === wanted,
    );
  }
  return (target.pending_extra_skills ?? []).some(
    (selection) => normalizeContextEntryId("skill", selection?.id) ===
      normalizeContextEntryId("skill", entryId),
  );
}

/** Why a binding cannot land, or null when it can. Mirrors the gates in
 * `handleAttachPrincipleToVirtual` / `handleAttachSkillToVirtual`. */
export type BindingRejection =
  | "target-missing"
  | "target-not-agent"
  | "target-not-virtual"
  | "target-obsolete"
  | "target-locked"
  | "principle-unavailable"
  | "already-bound";

export function bindingRejection(
  kind: ContextEntryKind,
  entryId: string,
  target: NodeInfo | undefined,
  canMutate: boolean,
): BindingRejection | null {
  if (!target) return "target-missing";
  if (target.kind !== "agent") return "target-not-agent";
  if (!canMutate) return "target-locked";
  if (target.state !== "virtual") return "target-not-virtual";
  if (target.obsolete_reason) return "target-obsolete";
  if (
    kind === "principle" &&
    !extraPrinciplesAvailable(nodeClassification(target))
  ) {
    return "principle-unavailable";
  }
  if (hasContextEntry(target, kind, entryId)) return "already-bound";
  return null;
}

export function canBindContextToNode(
  kind: ContextEntryKind,
  entryId: string,
  target: NodeInfo | undefined,
  canMutate: boolean,
): boolean {
  return bindingRejection(kind, entryId, target, canMutate) === null;
}
