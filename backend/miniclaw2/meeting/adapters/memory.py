"""In-memory workspace port for standalone runs and tests.

Mirrors the registry's real rules that meeting code depends on:

- the only creation entry is a *virtual draft* with a required lane;
- AUTO lanes promote a draft before ``create_draft`` returns;
- virtual nodes carry no revision counter — conflicts are re-read/compare;
- promote returns the registry's machine-readable codes verbatim;
- ``scheduled_deps`` must stay in one lane and acyclic (mirrors
  ``has_cycle`` in ``registry.py``).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from ..models import GateView, LaneInfo, NodeView, ProjectInfo, PromoteOutcome

TERMINAL_STATES = frozenset({"done", "error", "cancelled"})
PROMOTED_STATES = frozenset({"queued", "running", "waiting", "awaiting_human_input", "done", "error", "cancelled"})


@dataclass
class _MemoryNode:
    node_id: str
    project_id: str
    lane_id: str
    kind: Literal["agent", "op", "verifier"] = "agent"
    category: Literal["planning", "regular", "review"] | None = "regular"
    state: str = "virtual"
    prompt_draft: str | None = None
    motivation: str = ""
    scheduled_deps: list[str] = field(default_factory=list)
    proposed_by: str | None = None
    obsolete_reason: str | None = None
    model_preset_id: str | None = None
    # Extra flags used to exercise the rarer promote codes.
    resume_from_node_id: str | None = None
    preview_write_fails: bool = False

    def view(self) -> NodeView:
        label = self.motivation.strip() or (self.prompt_draft or "").strip().split("\n", 1)[0]
        return NodeView(
            node_id=self.node_id,
            lane_id=self.lane_id,
            kind=self.kind,
            category=self.category,
            state=self.state,  # type: ignore[arg-type]
            label=label[:120],
            prompt_draft=self.prompt_draft if self.state == "virtual" else None,
            motivation=self.motivation,
            scheduled_deps=list(self.scheduled_deps),
            proposed_by=self.proposed_by,
            obsolete_reason=self.obsolete_reason,
        )


class MemoryPort:
    """Reference implementation of ``WorkspacePort``."""

    def __init__(self) -> None:
        self._projects: set[str] = set()
        self._project_names: dict[str, str] = {}
        self._project_archived: dict[str, bool] = {}
        self._lanes: dict[str, dict[str, LaneInfo]] = {}
        self._nodes: dict[str, dict[str, _MemoryNode]] = {}
        self._gates: dict[str, dict[str, GateView]] = {}
        self._git_unavailable: dict[str, bool] = {}
        self._counter = 0

    # --- seeding helpers (not part of the port) ---

    def add_project(
        self,
        project_id: str,
        *,
        name: str = "",
        archived: bool = False,
    ) -> None:
        self._projects.add(project_id)
        self._project_names.setdefault(project_id, name or project_id)
        self._project_archived[project_id] = archived
        self._lanes.setdefault(project_id, {})
        self._nodes.setdefault(project_id, {})
        self._gates.setdefault(project_id, {})

    def add_lane(
        self,
        project_id: str,
        lane_id: str,
        *,
        title: str = "",
        mode: Literal["manual", "auto"] = "manual",
        archived: bool = False,
    ) -> LaneInfo:
        self.add_project(project_id)
        lane = LaneInfo(
            lane_id=lane_id,
            title=title or lane_id.rsplit(".", 1)[-1],
            mode=mode,
            archived=archived,
        )
        self._lanes[project_id][lane_id] = lane
        return lane

    def seed_node(self, project_id: str, **fields: Any) -> NodeView:
        self.add_project(project_id)
        node_id = fields.pop("node_id", None) or self._next_id("n")
        node = _MemoryNode(project_id=project_id, node_id=node_id, **fields)
        self._nodes[project_id][node_id] = node
        return node.view()

    def seed_gate(self, project_id: str, gate: GateView) -> None:
        self.add_project(project_id)
        self._gates[project_id][gate.gate_id] = gate

    def mark_git_unavailable(self, project_id: str, unavailable: bool = True) -> None:
        self._git_unavailable[project_id] = unavailable

    # --- WorkspacePort ---

    async def list_projects(self) -> list[ProjectInfo]:
        return [
            ProjectInfo(
                project_id=project_id,
                name=self._project_names.get(project_id, project_id),
                archived=self._project_archived.get(project_id, False),
                lane_count=len(self._lanes.get(project_id, {})),
            )
            for project_id in sorted(self._projects)
        ]

    async def list_lanes(self, project_id: str) -> list[LaneInfo]:
        return list(self._lanes.get(project_id, {}).values())

    async def list_nodes(
        self, project_id: str, lane_id: str | None = None
    ) -> list[NodeView]:
        nodes = self._nodes.get(project_id, {})
        return [
            node.view()
            for node in nodes.values()
            if lane_id is None or node.lane_id == lane_id
        ]

    async def get_node(self, project_id: str, node_id: str) -> NodeView:
        node = self._nodes.get(project_id, {}).get(node_id)
        if node is None:
            raise KeyError(node_id)
        return node.view()

    async def create_draft(
        self,
        project_id: str,
        lane_id: str,
        *,
        prompt_draft: str,
        motivation: str,
        category: Literal["planning", "regular", "review"] = "regular",
        scheduled_deps: list[str] | None = None,
        model_preset_id: str | None = None,
    ) -> NodeView:
        self.add_project(project_id)
        lane = self._lanes[project_id].get(lane_id)
        if lane is None:
            raise ValueError("planspace id is required")
        if lane.archived:
            raise ValueError("planspace is archived")
        deps = list(scheduled_deps or [])
        self._validate_deps(project_id, lane_id, deps, node_id=None)
        node = _MemoryNode(
            node_id=self._next_id("n"),
            project_id=project_id,
            lane_id=lane_id,
            category=category,
            prompt_draft=prompt_draft,
            motivation=motivation,
            scheduled_deps=deps,
            model_preset_id=model_preset_id,
        )
        self._nodes[project_id][node.node_id] = node
        if lane.mode == "auto":
            self._promote(node, force_virtual=True)
        return node.view()

    async def update_draft(
        self,
        project_id: str,
        node_id: str,
        *,
        prompt_draft: str | None = None,
        motivation: str | None = None,
        scheduled_deps: list[str] | None = None,
    ) -> NodeView:
        node = self._nodes.get(project_id, {}).get(node_id)
        if node is None:
            raise KeyError(node_id)
        if node.kind != "agent" or node.state != "virtual":
            raise ValueError("node is not an editable virtual")
        if node.obsolete_reason:
            raise ValueError("obsolete virtual nodes cannot be edited")
        if scheduled_deps is not None:
            self._validate_deps(
                project_id, node.lane_id, list(scheduled_deps), node_id=node_id
            )
            node.scheduled_deps = list(scheduled_deps)
        if prompt_draft is not None:
            node.prompt_draft = prompt_draft
        if motivation is not None:
            node.motivation = motivation
        return node.view()

    async def delete_draft(self, project_id: str, node_id: str) -> None:
        node = self._nodes.get(project_id, {}).get(node_id)
        if node is None:
            raise KeyError(node_id)
        if node.state != "virtual":
            raise ValueError("only virtual nodes can be deleted")
        blockers = [
            other.node_id
            for other in self._nodes.get(project_id, {}).values()
            if other.node_id != node_id
            and not other.obsolete_reason
            and node_id in other.scheduled_deps
        ]
        if blockers:
            raise ValueError(f"virtual node is still referenced by {blockers}")
        del self._nodes[project_id][node_id]
        for other in self._nodes.get(project_id, {}).values():
            if node_id in other.scheduled_deps:
                other.scheduled_deps = [
                    dep for dep in other.scheduled_deps if dep != node_id
                ]
        for gates in list(self._gates.get(project_id, {}).values()):
            if gates.node_id == node_id:
                self._gates[project_id].pop(gates.gate_id, None)

    async def promote_draft(
        self, project_id: str, node_id: str
    ) -> PromoteOutcome:
        if project_id not in self._projects:
            return PromoteOutcome(
                ok=False,
                code="project_unavailable",
                message="Project runtime is unavailable.",
            )
        node = self._nodes.get(project_id, {}).get(node_id)
        if node is None:
            return PromoteOutcome(
                ok=False,
                code="virtual_not_found",
                message="Virtual node was not found.",
            )
        return self._promote(node)

    def _promote(
        self, node: _MemoryNode, *, force_virtual: bool = False
    ) -> PromoteOutcome:
        project_id = node.project_id
        if not force_virtual and node.state != "virtual":
            if node.proposed_by:
                return PromoteOutcome(
                    ok=True,
                    node=node.view(),
                    code="already_promoted",
                    message="Virtual node has already been promoted.",
                )
            return PromoteOutcome(
                ok=False,
                node=node.view(),
                code="node_not_virtual",
                message="Node is not a promotable virtual.",
            )
        if self._git_unavailable.get(project_id):
            return PromoteOutcome(
                ok=False, code="git_unavailable", message="Git is unavailable."
            )
        if node.obsolete_reason:
            return PromoteOutcome(
                ok=False,
                code="virtual_obsolete",
                message="Obsolete virtual nodes cannot be promoted.",
            )
        if not (node.prompt_draft or "").strip():
            return PromoteOutcome(
                ok=False,
                code="prompt_required",
                message="Virtual node needs a prompt before it can be promoted.",
            )
        blockers: list[str] = []
        for dep in node.scheduled_deps:
            parent = self._nodes.get(project_id, {}).get(dep)
            if parent is None:
                continue
            if parent.state in TERMINAL_STATES:
                continue
            if parent.state == "virtual" and parent.obsolete_reason:
                continue
            blockers.append(dep)
        if blockers:
            return PromoteOutcome(
                ok=False,
                code="dependencies_not_terminal",
                message=f"Dependencies are not terminal: {', '.join(blockers)}",
            )
        if node.resume_from_node_id:
            source = self._nodes.get(project_id, {}).get(node.resume_from_node_id)
            if source is None:
                return PromoteOutcome(
                    ok=False,
                    code="resume_source_missing",
                    message="Resume source node is missing.",
                )
            if source.state not in TERMINAL_STATES:
                return PromoteOutcome(
                    ok=False,
                    code="resume_source_not_terminal",
                    message="Resume source node is not terminal.",
                )
            if source.kind != "agent":
                return PromoteOutcome(
                    ok=False,
                    code="resume_session_unavailable",
                    message="Resume source has no resumable session.",
                )
        if node.preview_write_fails:
            return PromoteOutcome(
                ok=False,
                code="preview_write_failed",
                message="Failed to write the node preview.",
            )
        node.state = "queued"
        node.proposed_by = "meeting"
        return PromoteOutcome(
            ok=True, node=node.view(), code=None, message="Promoted."
        )

    async def rerun_node(self, project_id: str, node_id: str) -> NodeView:
        node = self._nodes.get(project_id, {}).get(node_id)
        if node is None:
            raise KeyError(node_id)
        if node.kind != "agent":
            raise ValueError("only agent nodes support rerun")
        if node.state not in {"error", "cancelled"}:
            raise ValueError("only error/cancelled nodes support rerun")
        prompt = (node.prompt_draft or "").strip()
        if not prompt:
            raise ValueError("original node has no prompt to rerun")
        new_id = self._next_id("n")
        draft = _MemoryNode(
            node_id=new_id,
            project_id=project_id,
            lane_id=node.lane_id,
            category=node.category or "regular",
            prompt_draft=prompt,
            motivation=f"rerun of {node.node_id[:8]}",
            scheduled_deps=list(node.scheduled_deps),
            model_preset_id=node.model_preset_id,
        )
        self._nodes[project_id][new_id] = draft
        lane = self._lanes.get(project_id, {}).get(node.lane_id)
        if lane is not None and lane.mode == "auto":
            self._promote(draft, force_virtual=True)
        return draft.view()

    async def interrupt_node(self, project_id: str, node_id: str) -> bool:
        node = self._nodes.get(project_id, {}).get(node_id)
        if node is None:
            return False
        if node.state not in {"queued", "running", "waiting", "awaiting_human_input"}:
            return False
        node.state = "cancelled"
        return True

    async def list_gates(self, project_id: str) -> list[GateView]:
        gates = self._gates.get(project_id, {})
        return [
            gate
            for gate in gates.values()
            if gate.node_id in self._nodes.get(project_id, {})
        ]

    async def resolve_gate(
        self,
        project_id: str,
        gate_id: str,
        *,
        allow: bool,
        message: str = "",
    ) -> None:
        gate = self._gates.get(project_id, {}).get(gate_id)
        if gate is None:
            raise KeyError(gate_id)
        if gate.subtype == "permission" and allow and not message.startswith(
            "voice-confirmed:"
        ):
            raise ValueError(
                "permission gates require explicit confirmation, not bare voice allow"
            )
        self._gates[project_id].pop(gate_id, None)
        node = self._nodes.get(project_id, {}).get(gate.node_id)
        if node is not None and node.state == "awaiting_human_input":
            node.state = "cancelled"
        if node is not None and node.state == "running" and not allow:
            node.state = "cancelled"
        if node is not None and gate.subtype == "ask_user" and node.state == "waiting":
            node.state = "running"

    # --- internals ---

    def _next_id(self, prefix: str) -> str:
        self._counter += 1
        return f"{prefix}{self._counter:07x}"

    def _validate_deps(
        self,
        project_id: str,
        lane_id: str,
        deps: list[str],
        *,
        node_id: str | None,
    ) -> None:
        nodes = self._nodes.get(project_id, {})
        for dep in deps:
            parent = nodes.get(dep)
            if parent is not None and parent.lane_id != lane_id:
                raise ValueError("scheduled_deps must stay within one lane")
        if node_id is None:
            return
        # has_cycle: walk each dep's transitive dependency closure and reject
        # if it reaches back to node_id.
        stack = list(deps)
        seen: set[str] = set()
        while stack:
            current = stack.pop()
            if current == node_id:
                raise ValueError("scheduled_deps would form a cycle")
            if current in seen:
                continue
            seen.add(current)
            parent = nodes.get(current)
            if parent is not None:
                stack.extend(parent.scheduled_deps)
