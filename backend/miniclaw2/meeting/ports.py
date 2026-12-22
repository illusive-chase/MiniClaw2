"""The only coupling surface between meeting code and the workspace."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, Literal, Protocol

from .models import GateView, LaneInfo, NodeView, ProjectInfo, PromoteOutcome


class WorkspacePort(Protocol):
    async def list_projects(self) -> list[ProjectInfo]: ...

    async def list_lanes(self, project_id: str) -> list[LaneInfo]: ...

    async def list_nodes(
        self, project_id: str, lane_id: str | None = None
    ) -> list[NodeView]: ...

    async def get_node(self, project_id: str, node_id: str) -> NodeView: ...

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
    ) -> NodeView: ...

    async def update_draft(
        self,
        project_id: str,
        node_id: str,
        *,
        prompt_draft: str | None = None,
        motivation: str | None = None,
        scheduled_deps: list[str] | None = None,
    ) -> NodeView: ...

    async def delete_draft(self, project_id: str, node_id: str) -> None: ...

    async def promote_draft(
        self, project_id: str, node_id: str
    ) -> PromoteOutcome: ...

    async def rerun_node(self, project_id: str, node_id: str) -> NodeView: ...

    async def interrupt_node(self, project_id: str, node_id: str) -> bool: ...

    async def list_gates(self, project_id: str) -> list[GateView]: ...

    async def resolve_gate(
        self,
        project_id: str,
        gate_id: str,
        *,
        allow: bool,
        message: str = "",
    ) -> None: ...


EventCallback = Callable[[dict[str, Any]], Awaitable[None]]


class EventFeed(Protocol):
    async def subscribe(
        self, project_id: str, on_event: EventCallback
    ) -> str: ...

    async def unsubscribe(self, token: str) -> None: ...
