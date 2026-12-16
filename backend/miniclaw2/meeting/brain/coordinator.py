"""The seven coarse-grained tools exposed to the voice brain.

The coordinator is the policy layer: lane guard, AUTO acknowledgement,
mandatory confirmation before promote/delete/rerun, category defaulting and
the permission-gate rule all live here rather than in prompt text.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any, Literal

from ..models import LaneInfo, NodeView
from ..ports import WorkspacePort

CategoryName = Literal["planning", "regular", "review"]


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]


TOOL_SPECS: tuple[ToolSpec, ...] = (
    ToolSpec(
        "describe_context",
        "Return the current project, lane, lane mode, selected nodes and gate count.",
        {"type": "object", "properties": {}, "additionalProperties": False},
    ),
    ToolSpec(
        "inspect_nodes",
        "Read the canvas snapshot. Fast reads return completed synchronously; slow "
        "ones return accepted with a task id.",
        {
            "type": "object",
            "properties": {
                "intent": {"type": "string"},
                "lane_hint": {"type": "string"},
                "include_visual": {"type": "boolean"},
            },
            "required": ["intent"],
            "additionalProperties": False,
        },
    ),
    ToolSpec(
        "draft_change",
        "Hand a spoken request to the execution brain, producing or editing a draft.",
        {
            "type": "object",
            "properties": {
                "intent": {"type": "string"},
                "lane_hint": {"type": "string"},
                "category": {"type": "string", "enum": ["regular", "planning", "review"]},
                "include_visual": {"type": "boolean"},
                "confirmed_auto": {"type": "boolean"},
            },
            "required": ["intent"],
            "additionalProperties": False,
        },
    ),
    ToolSpec(
        "promote_draft",
        "Promote a draft into execution. Requires explicit user confirmation.",
        {
            "type": "object",
            "properties": {
                "node_id": {"type": "string"},
                "confirmed": {"type": "boolean"},
            },
            "required": ["node_id"],
            "additionalProperties": False,
        },
    ),
    ToolSpec(
        "rerun_node",
        "Create a fresh rerun draft from an error/cancelled node.",
        {
            "type": "object",
            "properties": {"node_id": {"type": "string"}},
            "required": ["node_id"],
            "additionalProperties": False,
        },
    ),
    ToolSpec(
        "stop_node",
        "Interrupt a running/queued node.",
        {
            "type": "object",
            "properties": {"node_id": {"type": "string"}},
            "required": ["node_id"],
            "additionalProperties": False,
        },
    ),
    ToolSpec(
        "get_tasks",
        "List background tasks started by this meeting, or cancel one with cancel_task.",
        {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "cancel": {"type": "boolean"},
            },
            "additionalProperties": False,
        },
    ),
)


@dataclass
class _Task:
    task_id: str
    label: str
    status: str = "running"
    result: dict[str, Any] | None = None
    task: asyncio.Task[Any] | None = None


@dataclass
class MeetingContext:
    project_id: str
    lane_id: str
    selected_node_ids: list[str] = field(default_factory=list)
    viewport: dict[str, float] = field(default_factory=dict)


class _SimpleInjector:
    """Turns injectable rows into a list the voice brain can be poked with."""

    def __init__(self) -> None:
        self.rows: list[str] = []

    def add(self, text: str) -> None:
        self.rows.append(text)


class MeetingCoordinator:
    """Policy layer behind the voice brain's tools."""

    def __init__(
        self,
        port: WorkspacePort,
        *,
        default_category: CategoryName = "regular",
        allow_voice_permission_approval: bool = False,
    ) -> None:
        self.port = port
        self.default_category = default_category
        self.allow_voice_permission_approval = allow_voice_permission_approval
        self._tasks: dict[str, _Task] = {}
        self._task_seq = 0
        self._context: MeetingContext | None = None
        self.injector = _SimpleInjector()
        # Pluggable hook: the executor brain's ``draft_change`` implementation.
        self.draft_executor: Any | None = None
        self.inspect_timeout: float = 1.5

    # --- context ---

    def bind(self, context: MeetingContext) -> None:
        self._context = context

    def update_focus(
        self,
        *,
        lane_id: str | None = None,
        selected_node_ids: list[str] | None = None,
        viewport: dict[str, float] | None = None,
    ) -> None:
        if self._context is None:
            raise RuntimeError("meeting context is not bound")
        if lane_id is not None:
            self._context.lane_id = lane_id
        if selected_node_ids is not None:
            self._context.selected_node_ids = list(selected_node_ids)
        if viewport is not None:
            self._context.viewport = dict(viewport)

    @property
    def context(self) -> MeetingContext:
        if self._context is None:
            raise RuntimeError("meeting context is not bound")
        return self._context

    # --- tool schemas ---

    @staticmethod
    def tool_specs() -> list[dict[str, Any]]:
        return [
            {
                "name": spec.name,
                "description": spec.description,
                "parameters": spec.parameters,
            }
            for spec in TOOL_SPECS
        ]

    # --- tools ---

    async def describe_context(self) -> dict[str, Any]:
        ctx = self.context
        lanes = await self.port.list_lanes(ctx.project_id)
        lane: LaneInfo | None = next(
            (item for item in lanes if item.lane_id == ctx.lane_id), None
        )
        gates = await self.port.list_gates(ctx.project_id)
        return {
            "project_id": ctx.project_id,
            "lane_id": ctx.lane_id,
            "lane_title": lane.title if lane else ctx.lane_id,
            "lane_mode": lane.mode if lane else "manual",
            "selected_node_ids": list(ctx.selected_node_ids),
            "gate_count": len(gates),
        }

    async def inspect_nodes(
        self,
        intent: str,
        lane_hint: str | None = None,
        include_visual: bool = False,
    ) -> dict[str, Any]:
        ctx = self.context
        lane_id = lane_hint or ctx.lane_id
        try:
            nodes = await asyncio.wait_for(
                self.port.list_nodes(ctx.project_id, lane_id), self.inspect_timeout
            )
        except asyncio.TimeoutError:
            return self._start_task(
                f"inspect: {intent}",
                self._inspect_slow(ctx.project_id, lane_id, intent),
            )
        return {
            "status": "completed",
            "summary": self._summarize_nodes(nodes),
            "nodes": [node.model_dump() for node in nodes[:20]],
        }

    async def _inspect_slow(
        self, project_id: str, lane_id: str, intent: str
    ) -> dict[str, Any]:
        nodes = await self.port.list_nodes(project_id, lane_id)
        return {"summary": self._summarize_nodes(nodes)}

    async def draft_change(
        self,
        intent: str,
        lane_hint: str | None = None,
        category: CategoryName | None = None,
        include_visual: bool = False,
        confirmed_auto: bool = False,
    ) -> dict[str, Any]:
        ctx = self.context
        lane_id = lane_hint or ctx.lane_id
        lanes = await self.port.list_lanes(ctx.project_id)
        lane = next((item for item in lanes if item.lane_id == lane_id), None)
        if lane is None:
            return {
                "status": "error",
                "message": "unknown lane; lane is required",
                "lane_id": lane_id,
            }
        if lane.archived:
            return {
                "status": "error",
                "message": "lane is archived",
                "lane_id": lane_id,
            }
        if lane.mode == "auto" and not confirmed_auto:
            return {
                "status": "needs_ack",
                "lane_mode": "auto",
                "lane_id": lane_id,
                "message": "这条车道是自动的，建了立刻就会跑",
            }
        # Category defaulting: only an explicit planning/review request may
        # produce anything other than regular.
        resolved_category: CategoryName = (
            category if category in ("planning", "review") else self.default_category
        )
        if resolved_category not in ("regular", "planning", "review"):
            resolved_category = "regular"
        if self.draft_executor is None:
            return {
                "status": "error",
                "message": "execution brain is not configured",
            }
        task = self._start_task(
            f"draft: {intent}",
            self._run_draft(
                project_id=ctx.project_id,
                lane_id=lane_id,
                lane_mode=lane.mode,
                intent=intent,
                category=resolved_category,
                include_visual=include_visual,
                selected_node_ids=list(ctx.selected_node_ids),
            ),
        )
        task["lane_mode"] = lane.mode
        return task

    async def _run_draft(
        self,
        *,
        project_id: str,
        lane_id: str,
        lane_mode: str,
        intent: str,
        category: CategoryName,
        include_visual: bool,
        selected_node_ids: list[str],
    ) -> dict[str, Any]:
        from .executor import DraftPlan

        plan: DraftPlan = await self.draft_executor.plan(
            intent=intent,
            project_id=project_id,
            lane_id=lane_id,
            category=category,
            selected_node_ids=selected_node_ids,
            include_visual=include_visual,
        )
        if plan.target_node_id:
            node = await self.port.update_draft(
                project_id,
                plan.target_node_id,
                prompt_draft=plan.prompt_draft,
                motivation=plan.motivation,
                scheduled_deps=plan.scheduled_deps or None,
            )
            return {"node": node.model_dump(), "edited": True}
        node = await self.port.create_draft(
            project_id,
            lane_id,
            prompt_draft=plan.prompt_draft,
            motivation=plan.motivation,
            category=plan.category,
            scheduled_deps=plan.scheduled_deps or None,
            model_preset_id=plan.model_preset_id,
        )
        return {
            "node": node.model_dump(),
            "edited": False,
            "lane_mode": lane_mode,
        }

    async def promote_draft(
        self, node_id: str, confirmed: bool = False
    ) -> dict[str, Any]:
        if not confirmed:
            return {
                "status": "needs_confirmation",
                "message": "promote requires explicit user confirmation",
                "node_id": node_id,
            }
        ctx = self.context
        outcome = await self.port.promote_draft(ctx.project_id, node_id)
        return {
            "status": "accepted" if outcome.ok else "rejected",
            "ok": outcome.ok,
            "node_id": node_id,
            "code": outcome.code,
            "message": outcome.message,
        }

    async def rerun_node(
        self, node_id: str, confirmed: bool = False
    ) -> dict[str, Any]:
        if not confirmed:
            return {
                "status": "needs_confirmation",
                "message": "rerun requires explicit user confirmation",
                "node_id": node_id,
            }
        ctx = self.context
        node: NodeView = await self.port.rerun_node(ctx.project_id, node_id)
        return {
            "status": "accepted",
            "created_draft_id": node.node_id,
            "message": "已建了一份重跑草稿",
        }

    async def stop_node(self, node_id: str) -> dict[str, Any]:
        ok = await self.port.interrupt_node(self.context.project_id, node_id)
        return {"status": "completed", "ok": ok, "node_id": node_id}

    async def resolve_gate(
        self,
        gate_id: str,
        *,
        allow: bool,
        message: str = "",
    ) -> dict[str, Any]:
        ctx = self.context
        gates = await self.port.list_gates(ctx.project_id)
        gate = next((item for item in gates if item.gate_id == gate_id), None)
        if gate is None:
            return {"status": "error", "message": "gate not found"}
        if gate.subtype == "permission" and not self.allow_voice_permission_approval:
            return {
                "status": "rejected",
                "message": "permission gates cannot be approved by voice; use the canvas",
                "gate_id": gate_id,
            }
        await self.port.resolve_gate(
            ctx.project_id, gate_id, allow=allow, message=message
        )
        return {"status": "completed", "gate_id": gate_id, "allow": allow}

    # --- task bookkeeping ---

    async def get_tasks(self) -> dict[str, Any]:
        return {
            "status": "completed",
            "tasks": [
                {
                    "task_id": task.task_id,
                    "label": task.label,
                    "status": task.status,
                }
                for task in self._tasks.values()
            ],
        }

    async def cancel_task(self, task_id: str) -> dict[str, Any]:
        task = self._tasks.get(task_id)
        if task is None:
            return {"status": "error", "message": "task not found"}
        if task.task is not None and not task.task.done():
            task.task.cancel()
        task.status = "cancelled"
        return {"status": "completed", "task_id": task_id}

    def _start_task(self, label: str, coro: Any) -> dict[str, Any]:
        self._task_seq += 1
        task_id = f"t{self._task_seq:04d}"
        record = _Task(task_id=task_id, label=label)
        self._tasks[task_id] = record

        async def runner() -> None:
            try:
                record.result = await coro
                record.status = "done"
            except asyncio.CancelledError:
                record.status = "cancelled"
            except Exception as exc:  # noqa: BLE001
                record.status = "error"
                record.result = {"error": str(exc)}

        record.task = asyncio.create_task(runner())
        return {"status": "accepted", "task_id": task_id, "label": label}

    @staticmethod
    def _summarize_nodes(nodes: list[NodeView]) -> str:
        virtuals = sum(1 for node in nodes if node.state == "virtual")
        running = sum(
            1 for node in nodes
            if node.state in {"queued", "running", "waiting", "awaiting_human_input"}
        )
        return f"{len(nodes)} nodes ({virtuals} drafts, {running} active)"
