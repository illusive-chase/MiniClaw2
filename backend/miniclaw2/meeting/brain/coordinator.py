"""Policy layer and tool surface for the single meeting agent.

There is no separate execution brain: the agent that talks with the user also
authors the draft prompt itself through these tools. The coordinator stays the
deterministic policy layer — lane guard, AUTO acknowledgement, mandatory
confirmation before promote/delete/rerun, category defaulting and the
permission-gate rule all live here rather than in prompt text.

A meeting is global: the context starts with no project and no lane. The user
names a project and a lane in the conversation, and the agent binds them with
``select_project`` / ``select_lane`` before touching canvas state. Meetings
that never select a project are plain chat.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from ..models import LaneInfo, NodeView, ProjectInfo
from ..ports import WorkspacePort

CategoryName = Literal["planning", "regular", "review"]


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]


TOOL_SPECS: tuple[ToolSpec, ...] = (
    ToolSpec(
        "list_projects",
        "List the MiniClaw2 projects the user can choose from.",
        {"type": "object", "properties": {}, "additionalProperties": False},
    ),
    ToolSpec(
        "list_lanes",
        "List lanes (画布车道) for a project; defaults to the currently "
        "selected project. Accepts a project name or id.",
        {
            "type": "object",
            "properties": {"project": {"type": "string"}},
            "additionalProperties": False,
        },
    ),
    ToolSpec(
        "select_project",
        "Bind the meeting to a project the user named (project name or id). "
        "Clears the previous lane selection and returns the project's lanes.",
        {
            "type": "object",
            "properties": {"project": {"type": "string"}},
            "required": ["project"],
            "additionalProperties": False,
        },
    ),
    ToolSpec(
        "select_lane",
        "Bind the meeting to a lane in the current project (lane title or id).",
        {
            "type": "object",
            "properties": {"lane": {"type": "string"}},
            "required": ["lane"],
            "additionalProperties": False,
        },
    ),
    ToolSpec(
        "describe_context",
        "Return the current project, lane, lane mode, selected nodes and gate count.",
        {"type": "object", "properties": {}, "additionalProperties": False},
    ),
    ToolSpec(
        "inspect_nodes",
        "Read the canvas snapshot for a lane (at most 20 nodes).",
        {
            "type": "object",
            "properties": {
                "intent": {"type": "string"},
                "lane_hint": {"type": "string"},
                "include_visual": {"type": "boolean"},
            },
            "additionalProperties": False,
        },
    ),
    ToolSpec(
        "create_draft",
        "Create a node draft from a prompt you wrote. Requires a selected "
        "project and lane. AUTO lanes create and promote immediately, so they "
        "need confirmed_auto=true after the user agrees.",
        {
            "type": "object",
            "properties": {
                "prompt_draft": {"type": "string"},
                "motivation": {"type": "string"},
                "lane_hint": {"type": "string"},
                "category": {"type": "string", "enum": ["regular", "planning", "review"]},
                "scheduled_deps": {"type": "array", "items": {"type": "string"}},
                "model_preset_id": {"type": "string"},
                "confirmed_auto": {"type": "boolean"},
            },
            "required": ["prompt_draft"],
            "additionalProperties": False,
        },
    ),
    ToolSpec(
        "update_draft",
        "Edit an existing virtual draft's prompt, label or scheduled dependencies.",
        {
            "type": "object",
            "properties": {
                "node_id": {"type": "string"},
                "prompt_draft": {"type": "string"},
                "motivation": {"type": "string"},
                "scheduled_deps": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["node_id"],
            "additionalProperties": False,
        },
    ),
    ToolSpec(
        "delete_draft",
        "Delete a virtual draft. Requires explicit user confirmation.",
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
        "Create a fresh rerun draft from an error/cancelled node. Requires confirmation.",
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
        "list_gates",
        "List pending human gates in the current project.",
        {"type": "object", "properties": {}, "additionalProperties": False},
    ),
    ToolSpec(
        "resolve_gate",
        "Resolve an ask_user gate. Permission gates cannot be approved by voice.",
        {
            "type": "object",
            "properties": {
                "gate_id": {"type": "string"},
                "allow": {"type": "boolean"},
                "message": {"type": "string"},
            },
            "required": ["gate_id", "allow"],
            "additionalProperties": False,
        },
    ),
)


@dataclass
class MeetingContext:
    project_id: str = ""
    lane_id: str = ""
    project_name: str = ""
    selected_node_ids: list[str] = field(default_factory=list)
    viewport: dict[str, float] = field(default_factory=dict)


def _norm(value: str) -> str:
    return " ".join((value or "").strip().casefold().split())


class MeetingCoordinator:
    """Deterministic policy layer behind the meeting agent's tools."""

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
        self._context: MeetingContext | None = None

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

    async def call_tool(
        self, name: str, arguments: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Validate arguments against the spec and dispatch to the method."""
        spec = next((item for item in TOOL_SPECS if item.name == name), None)
        if spec is None:
            return {"status": "error", "message": f"unknown tool: {name}"}
        args = dict(arguments or {})
        schema = spec.parameters
        properties = schema.get("properties", {})
        required = set(schema.get("required", []))
        unknown = set(args) - set(properties)
        missing = required - set(args)
        if unknown:
            return {
                "status": "error",
                "message": f"unknown arguments for {name}: {sorted(unknown)}",
            }
        if missing:
            return {
                "status": "error",
                "message": f"missing arguments for {name}: {sorted(missing)}",
            }
        method = getattr(self, name)
        try:
            return await method(**args)
        except Exception as exc:  # noqa: BLE001 - surfaced to the agent as data
            return {"status": "error", "message": str(exc)}

    # --- project / lane selection ---

    async def list_projects(self) -> dict[str, Any]:
        projects = await self.port.list_projects()
        ctx = self.context
        return {
            "status": "completed",
            "projects": [project.model_dump() for project in projects],
            "selected_project_id": ctx.project_id,
        }

    async def list_lanes(self, project: str = "") -> dict[str, Any]:
        ctx = self.context
        ref = (project or "").strip()
        if ref:
            project_info, error = await self._resolve_project(ref)
            if error is not None:
                return error
            assert project_info is not None
        else:
            project_info, error = await self._current_project()
            if error is not None:
                return error
            assert project_info is not None
        lanes = await self.port.list_lanes(project_info.project_id)
        return {
            "status": "completed",
            "project_id": project_info.project_id,
            "project_name": project_info.name,
            "lanes": [lane.model_dump() for lane in lanes],
        }

    async def select_project(self, project: str) -> dict[str, Any]:
        ref = (project or "").strip()
        if not ref:
            return {
                "status": "error",
                "message": "project name or id is required",
            }
        project_info, error = await self._resolve_project(ref)
        if error is not None:
            return error
        assert project_info is not None
        if project_info.archived:
            return {
                "status": "error",
                "message": "项目已归档，不能选择",
                "project_id": project_info.project_id,
            }
        ctx = self.context
        ctx.project_id = project_info.project_id
        ctx.project_name = project_info.name
        ctx.lane_id = ""
        ctx.selected_node_ids = []
        ctx.viewport = {}
        lanes = await self.port.list_lanes(project_info.project_id)
        return {
            "status": "completed",
            "project": project_info.model_dump(),
            "lanes": [lane.model_dump() for lane in lanes],
        }

    async def select_lane(self, lane: str) -> dict[str, Any]:
        ref = (lane or "").strip()
        if not ref:
            return {"status": "error", "message": "lane title or id is required"}
        ctx = self.context
        if not ctx.project_id:
            return self._project_required()
        lane_info, error = await self._resolve_lane(ctx.project_id, ref)
        if error is not None:
            return error
        assert lane_info is not None
        ctx.lane_id = lane_info.lane_id
        ctx.selected_node_ids = []
        ctx.viewport = {}
        return {
            "status": "completed",
            "project_id": ctx.project_id,
            "project_name": ctx.project_name or ctx.project_id,
            "lane": lane_info.model_dump(),
        }

    # --- tools ---

    async def describe_context(self) -> dict[str, Any]:
        ctx = self.context
        if not ctx.project_id:
            return {
                "project_id": "",
                "project_name": "",
                "lane_id": "",
                "lane_title": "",
                "lane_mode": "manual",
                "selected_node_ids": [],
                "gate_count": 0,
                "message": "还没有选择项目；纯聊天不需要选择项目。",
            }
        lanes = await self.port.list_lanes(ctx.project_id)
        lane: LaneInfo | None = next(
            (item for item in lanes if item.lane_id == ctx.lane_id), None
        )
        gates = await self.port.list_gates(ctx.project_id)
        return {
            "project_id": ctx.project_id,
            "project_name": ctx.project_name or ctx.project_id,
            "lane_id": ctx.lane_id,
            "lane_title": lane.title if lane else ctx.lane_id,
            "lane_mode": lane.mode if lane else "manual",
            "selected_node_ids": list(ctx.selected_node_ids),
            "gate_count": len(gates),
        }

    async def inspect_nodes(
        self,
        intent: str = "",
        lane_hint: str | None = None,
        include_visual: bool = False,
    ) -> dict[str, Any]:
        del intent, include_visual
        ctx = self.context
        if not ctx.project_id:
            return self._project_required()
        lane_id, error = await self._lane_for(ctx.project_id, lane_hint or ctx.lane_id)
        if error is not None:
            return error
        nodes = await self.port.list_nodes(ctx.project_id, lane_id)
        return {
            "status": "completed",
            "summary": self._summarize_nodes(nodes),
            "nodes": [node.model_dump() for node in nodes[:20]],
        }

    async def create_draft(
        self,
        prompt_draft: str,
        motivation: str = "",
        lane_hint: str | None = None,
        category: CategoryName | None = None,
        scheduled_deps: list[str] | None = None,
        model_preset_id: str | None = None,
        confirmed_auto: bool = False,
    ) -> dict[str, Any]:
        prompt = (prompt_draft or "").strip()
        if not prompt:
            return {"status": "error", "message": "prompt_draft must not be empty"}
        ctx = self.context
        if not ctx.project_id:
            return self._project_required()
        wanted = (lane_hint or ctx.lane_id or "").strip()
        if not wanted:
            return self._lane_required(ctx.project_id)
        lane, error = await self._lane_guard(ctx.project_id, wanted)
        if error is not None:
            return error
        assert lane is not None
        lane_id = lane.lane_id
        if lane.mode == "auto" and not confirmed_auto:
            return {
                "status": "needs_ack",
                "lane_mode": "auto",
                "lane_id": lane_id,
                "message": "这条车道是自动的，建了立刻就会跑",
            }
        label = (motivation or "").strip() or prompt.split("\n", 1)[0][:80]
        resolved_category = self._resolve_category(category)
        node = await self.port.create_draft(
            ctx.project_id,
            lane_id,
            prompt_draft=prompt,
            motivation=label,
            category=resolved_category,
            scheduled_deps=list(scheduled_deps) if scheduled_deps else None,
            model_preset_id=model_preset_id,
        )
        result: dict[str, Any] = {
            "status": "created",
            "node": node.model_dump(),
            "lane_mode": lane.mode,
        }
        if lane.mode == "auto":
            result["message"] = "自动车道已立即执行这个草稿"
        return result

    async def update_draft(
        self,
        node_id: str,
        prompt_draft: str | None = None,
        motivation: str | None = None,
        scheduled_deps: list[str] | None = None,
    ) -> dict[str, Any]:
        if prompt_draft is None and motivation is None and scheduled_deps is None:
            return {"status": "error", "message": "nothing to update"}
        ctx = self.context
        if not ctx.project_id:
            return self._project_required()
        kwargs: dict[str, Any] = {}
        if prompt_draft is not None:
            prompt = prompt_draft.strip()
            if not prompt:
                return {"status": "error", "message": "prompt_draft must not be empty"}
            kwargs["prompt_draft"] = prompt
        if motivation is not None:
            kwargs["motivation"] = motivation.strip()
        if scheduled_deps is not None:
            kwargs["scheduled_deps"] = list(scheduled_deps)
        node = await self.port.update_draft(
            ctx.project_id, node_id, **kwargs
        )
        return {"status": "updated", "node": node.model_dump()}

    async def delete_draft(
        self, node_id: str, confirmed: bool = False
    ) -> dict[str, Any]:
        ctx = self.context
        if not ctx.project_id:
            return self._project_required()
        if not confirmed:
            return {
                "status": "needs_confirmation",
                "message": "delete requires explicit user confirmation",
                "node_id": node_id,
            }
        await self.port.delete_draft(ctx.project_id, node_id)
        return {"status": "deleted", "node_id": node_id}

    async def promote_draft(
        self, node_id: str, confirmed: bool = False
    ) -> dict[str, Any]:
        ctx = self.context
        if not ctx.project_id:
            return self._project_required()
        if not confirmed:
            return {
                "status": "needs_confirmation",
                "message": "promote requires explicit user confirmation",
                "node_id": node_id,
            }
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
        ctx = self.context
        if not ctx.project_id:
            return self._project_required()
        if not confirmed:
            return {
                "status": "needs_confirmation",
                "message": "rerun requires explicit user confirmation",
                "node_id": node_id,
            }
        node: NodeView = await self.port.rerun_node(ctx.project_id, node_id)
        return {
            "status": "accepted",
            "created_draft_id": node.node_id,
            "message": "已建了一份重跑草稿",
        }

    async def stop_node(self, node_id: str) -> dict[str, Any]:
        ctx = self.context
        if not ctx.project_id:
            return self._project_required()
        ok = await self.port.interrupt_node(ctx.project_id, node_id)
        return {"status": "completed", "ok": ok, "node_id": node_id}

    async def list_gates(self) -> dict[str, Any]:
        ctx = self.context
        if not ctx.project_id:
            return self._project_required()
        gates = await self.port.list_gates(ctx.project_id)
        return {
            "status": "completed",
            "gates": [gate.model_dump() for gate in gates],
        }

    async def resolve_gate(
        self,
        gate_id: str,
        allow: bool,
        message: str = "",
    ) -> dict[str, Any]:
        ctx = self.context
        if not ctx.project_id:
            return self._project_required()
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

    # --- helpers ---

    def _project_required(self) -> dict[str, Any]:
        return {
            "status": "error",
            "code": "project_required",
            "message": "还没有选择项目；请先调用 list_projects 让用户确认项目，再 select_project。",
        }

    def _lane_required(self, project_id: str) -> dict[str, Any]:
        return {
            "status": "error",
            "code": "lane_required",
            "message": "还没有选择车道；请先调用 list_lanes 让用户确认车道，再 select_lane。",
            "project_id": project_id,
        }

    async def _current_project(
        self,
    ) -> tuple[ProjectInfo | None, dict[str, Any] | None]:
        ctx = self.context
        if not ctx.project_id:
            return None, self._project_required()
        projects = await self.port.list_projects()
        project = next(
            (item for item in projects if item.project_id == ctx.project_id), None
        )
        if project is None:
            return None, {
                "status": "error",
                "message": f"当前项目不存在：{ctx.project_id}",
            }
        return project, None

    async def _resolve_project(
        self, ref: str
    ) -> tuple[ProjectInfo | None, dict[str, Any] | None]:
        projects = await self.port.list_projects()
        needle = _norm(ref)
        exact = [
            item for item in projects
            if _norm(item.project_id) == needle or _norm(item.name) == needle
        ]
        matches = exact
        if not matches:
            matches = [
                item for item in projects
                if needle in _norm(item.name) or needle in _norm(item.project_id)
            ]
        if not matches:
            return None, {
                "status": "error",
                "message": f"找不到项目：{ref}",
                "projects": [item.model_dump() for item in projects],
            }
        if len(matches) > 1:
            return None, {
                "status": "error",
                "message": f"有多个项目匹配「{ref}」，请让用户说得更具体",
                "projects": [item.model_dump() for item in matches],
            }
        return matches[0], None

    async def _resolve_lane(
        self, project_id: str, ref: str
    ) -> tuple[LaneInfo | None, dict[str, Any] | None]:
        lanes = await self.port.list_lanes(project_id)
        needle = _norm(ref)
        exact = [
            item for item in lanes
            if _norm(item.lane_id) == needle or _norm(item.title) == needle
        ]
        matches = exact
        if not matches:
            matches = [
                item for item in lanes
                if needle in _norm(item.title) or needle in _norm(item.lane_id)
            ]
        if not matches:
            return None, {
                "status": "error",
                "message": f"找不到车道：{ref}",
                "lanes": [item.model_dump() for item in lanes],
            }
        if len(matches) > 1:
            return None, {
                "status": "error",
                "message": f"有多个车道匹配「{ref}」，请让用户说得更具体",
                "lanes": [item.model_dump() for item in matches],
            }
        return matches[0], None

    async def _lane_for(
        self, project_id: str, ref: str
    ) -> tuple[str, dict[str, Any] | None]:
        wanted = (ref or "").strip()
        if not wanted:
            return "", self._lane_required(project_id)
        lane, error = await self._resolve_lane(project_id, wanted)
        if error is not None:
            return "", error
        assert lane is not None
        if lane.archived:
            return "", {
                "status": "error",
                "message": "lane is archived",
                "lane_id": lane.lane_id,
            }
        return lane.lane_id, None

    async def _lane_guard(
        self, project_id: str, lane_ref: str
    ) -> tuple[LaneInfo | None, dict[str, Any] | None]:
        lane, error = await self._resolve_lane(project_id, lane_ref)
        if error is not None:
            return None, error
        assert lane is not None
        if lane.archived:
            return None, {
                "status": "error",
                "message": "lane is archived",
                "lane_id": lane.lane_id,
            }
        return lane, None

    def _resolve_category(self, category: CategoryName | None) -> CategoryName:
        if category in ("planning", "review"):
            return category
        if self.default_category in ("regular", "planning", "review"):
            return self.default_category
        return "regular"

    @staticmethod
    def _summarize_nodes(nodes: list[NodeView]) -> str:
        virtuals = sum(1 for node in nodes if node.state == "virtual")
        running = sum(
            1 for node in nodes
            if node.state in {"queued", "running", "waiting", "awaiting_human_input"}
        )
        return f"{len(nodes)} nodes ({virtuals} drafts, {running} active)"

    async def get_tasks(self) -> dict[str, Any]:
        # Kept minimal for wire compatibility; the single agent runs tools inline.
        return {"status": "completed", "tasks": []}

    async def cancel_task(self, task_id: str) -> dict[str, Any]:
        return {"status": "error", "message": f"task not found: {task_id}"}
