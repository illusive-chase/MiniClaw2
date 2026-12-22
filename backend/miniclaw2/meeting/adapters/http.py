"""HTTP implementation of the meeting workspace port.

Every call is a plain request against the main MiniClaw2 app's
``/sessions/{sid}/meeting/*`` routes. The port never holds a registry object,
which is what keeps the meeting process independently deployable.
"""

from __future__ import annotations

from typing import Any, Literal

try:  # the repo's test stack ships httpx2 under this import name
    import httpx2 as _httpx
except ImportError:  # pragma: no cover - fallback for a plain httpx install
    import httpx as _httpx  # type: ignore[no-redef]

from ..models import GateView, LaneInfo, NodeView, ProjectInfo, PromoteOutcome


class PortError(RuntimeError):
    """A port call failed at the HTTP layer."""


class HttpWorkspacePort:
    """``WorkspacePort`` over the main app's HTTP API."""

    def __init__(
        self,
        base_url: str,
        *,
        join_token: str | None = None,
        client: Any | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._token = join_token
        self._client = client
        self._owns_client = client is None
        self._headers = (
            {"Authorization": f"Bearer {join_token}"} if join_token else {}
        )

    async def _request(
        self, method: str, path: str, *, json: dict[str, Any] | None = None
    ) -> Any:
        if self._client is None:
            self._client = _httpx.AsyncClient(base_url=self._base_url)
        response = await self._client.request(
            method,
            path,
            json=json,
            headers={**self._headers, **(getattr(self._client, "headers", {}) or {})},
        )
        if response.status_code >= 400:
            try:
                detail = response.json()
            except Exception:  # noqa: BLE001
                detail = response.text
            raise PortError(f"{method} {path} -> {response.status_code}: {detail}")
        if response.status_code == 204 or not response.content:
            return None
        return response.json()

    async def aclose(self) -> None:
        if self._client is not None and self._owns_client:
            await self._client.aclose()
            self._client = None

    # --- WorkspacePort ---

    async def list_projects(self) -> list[ProjectInfo]:
        data = await self._request("GET", "/meeting/projects")
        return [ProjectInfo.model_validate(item) for item in data]

    async def list_lanes(self, project_id: str) -> list[LaneInfo]:
        data = await self._request("GET", f"/sessions/{project_id}/meeting/lanes")
        return [LaneInfo.model_validate(item) for item in data]

    async def list_nodes(
        self, project_id: str, lane_id: str | None = None
    ) -> list[NodeView]:
        params = f"?lane_id={lane_id}" if lane_id else ""
        data = await self._request(
            "GET", f"/sessions/{project_id}/meeting/nodes{params}"
        )
        return [NodeView.model_validate(item) for item in data]

    async def get_node(self, project_id: str, node_id: str) -> NodeView:
        data = await self._request(
            "GET", f"/sessions/{project_id}/meeting/nodes/{node_id}"
        )
        return NodeView.model_validate(data)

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
        data = await self._request(
            "POST",
            f"/sessions/{project_id}/meeting/drafts",
            json={
                "lane_id": lane_id,
                "prompt_draft": prompt_draft,
                "motivation": motivation,
                "category": category,
                "scheduled_deps": scheduled_deps,
                "model_preset_id": model_preset_id,
            },
        )
        return NodeView.model_validate(data)

    async def update_draft(
        self,
        project_id: str,
        node_id: str,
        *,
        prompt_draft: str | None = None,
        motivation: str | None = None,
        scheduled_deps: list[str] | None = None,
    ) -> NodeView:
        payload = {
            key: value
            for key, value in {
                "prompt_draft": prompt_draft,
                "motivation": motivation,
                "scheduled_deps": scheduled_deps,
            }.items()
            if value is not None
        }
        data = await self._request(
            "PATCH",
            f"/sessions/{project_id}/meeting/drafts/{node_id}",
            json=payload,
        )
        return NodeView.model_validate(data)

    async def delete_draft(self, project_id: str, node_id: str) -> None:
        await self._request(
            "DELETE", f"/sessions/{project_id}/meeting/drafts/{node_id}"
        )

    async def promote_draft(
        self, project_id: str, node_id: str
    ) -> PromoteOutcome:
        data = await self._request(
            "POST",
            f"/sessions/{project_id}/meeting/drafts/{node_id}/promote",
        )
        return PromoteOutcome.model_validate(data)

    async def rerun_node(self, project_id: str, node_id: str) -> NodeView:
        data = await self._request(
            "POST", f"/sessions/{project_id}/meeting/nodes/{node_id}/rerun"
        )
        return NodeView.model_validate(data)

    async def interrupt_node(self, project_id: str, node_id: str) -> bool:
        data = await self._request(
            "POST", f"/sessions/{project_id}/meeting/nodes/{node_id}/interrupt"
        )
        return bool(data.get("ok"))

    async def list_gates(self, project_id: str) -> list[GateView]:
        data = await self._request(
            "GET", f"/sessions/{project_id}/meeting/gates"
        )
        return [GateView.model_validate(item) for item in data]

    async def resolve_gate(
        self,
        project_id: str,
        gate_id: str,
        *,
        allow: bool,
        message: str = "",
    ) -> None:
        await self._request(
            "POST",
            f"/sessions/{project_id}/meeting/gates/{gate_id}/resolve",
            json={"allow": allow, "message": message},
        )
