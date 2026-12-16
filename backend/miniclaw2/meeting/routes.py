"""Meeting HTTP routes installed on the main MiniClaw2 app.

Kept in a separate module so ``app.py`` only wires one call. These routes are
the real target of ``meeting.adapters.http.HttpWorkspacePort``: the meeting
process talks HTTP, never the registry object.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from .. import contextspace as cs
from ..domain import Node, NodeState
from .local_config import ensure_join_secret
from .models import GateView, LaneInfo, NodeView, PromoteOutcome
from .token import issue_token

class MeetingCreateDraftRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    lane_id: str
    prompt_draft: str
    motivation: str = ""
    category: str = "regular"
    scheduled_deps: list[str] | None = None
    model_preset_id: str | None = None


class MeetingUpdateDraftRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    prompt_draft: str | None = None
    motivation: str | None = None
    scheduled_deps: list[str] | None = None


class MeetingResolveGateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    allow: bool = False
    message: str = ""


def node_view(node: Node) -> NodeView:
    """Project a stored Node onto the port's flat view."""
    label = (
        (node.summary or "").strip()
        or (node.prompt_draft or node.prompt or "").strip().split("\n", 1)[0]
        or node.id[-6:]
    )
    kind = node.kind.value if hasattr(node.kind, "value") else str(node.kind)
    category = (
        node.category.value
        if node.category is not None and hasattr(node.category, "value")
        else (str(node.category) if node.category is not None else None)
    )
    state = node.state.value if hasattr(node.state, "value") else str(node.state)
    return NodeView(
        node_id=node.id,
        lane_id=node.planspace_id or "",
        kind=kind,  # type: ignore[arg-type]
        category=category,  # type: ignore[arg-type]
        state=state,  # type: ignore[arg-type]
        label=label[:120],
        prompt_draft=node.prompt_draft if node.state is NodeState.VIRTUAL else None,
        motivation=node.summary or "",
        scheduled_deps=list(node.scheduled_deps or []),
        proposed_by=node.proposed_by,
        obsolete_reason=node.obsolete_reason,
    )


def lane_views(project: Any, store_root: Any) -> list[LaneInfo]:
    root = cs.contextspace_root(store_root)
    lanes: list[LaneInfo] = []
    for lane_id in cs.list_project_planspace_ids(project, root):
        mode = cs.read_planspace_mode(project, lane_id, store_root=store_root)
        lanes.append(LaneInfo(
            lane_id=lane_id,
            title=cs.planspace_display_title(root, lane_id) or lane_id,
            mode="auto" if mode.value == "auto" else "manual",
            archived=bool(cs.read_planspace_archived(
                project, lane_id, store_root=store_root
            )),
        ))
    return lanes


def install_meeting_routes(
    app: FastAPI,
    *,
    registry: Any,
    require_execution_project: Callable[[str], None],
) -> None:
    def project_or_404(sid: str) -> Any:
        project = registry.get_project(sid)
        if project is None:
            raise HTTPException(404, "session not found")
        return project

    @app.post("/sessions/{sid}/meeting/token")
    def meeting_token(sid: str) -> dict[str, Any]:
        project_or_404(sid)
        secret = ensure_join_secret(registry.store.root)
        from secrets import token_urlsafe

        meeting_id = f"m_{token_urlsafe(8)}"
        ttl = 900.0
        token, expires_at = issue_token(
            secret,
            meeting_id=meeting_id,
            project_id=sid,
            ttl_seconds=ttl,
        )
        host = "127.0.0.1"
        port = 8765
        return {
            "meeting_id": meeting_id,
            "ws_url": f"ws://{host}:{port}/ws",
            "meeting_server": f"http://{host}:{port}",
            "join_token": token,
            "expires_at": expires_at,
            "ice_servers": [],
        }

    @app.get("/sessions/{sid}/meeting/lanes", response_model=list[LaneInfo])
    def meeting_lanes(sid: str) -> list[LaneInfo]:
        project = project_or_404(sid)
        return lane_views(project, registry.store.root)

    @app.get("/sessions/{sid}/meeting/nodes", response_model=list[NodeView])
    def meeting_nodes(sid: str, lane_id: str | None = None) -> list[NodeView]:
        project_or_404(sid)
        nodes = registry.list_nodes(sid)
        if nodes is None:
            raise HTTPException(409, "project runtime is unavailable")
        return [
            node_view(node)
            for node in nodes
            if lane_id is None or node.planspace_id == lane_id
        ]

    @app.get("/sessions/{sid}/meeting/nodes/{nid}", response_model=NodeView)
    def meeting_node(sid: str, nid: str) -> NodeView:
        project_or_404(sid)
        node = registry.get_node(sid, nid)
        if node is None:
            raise HTTPException(404, "node not found")
        return node_view(node)

    @app.post("/sessions/{sid}/meeting/drafts", response_model=NodeView)
    def meeting_create_draft(sid: str, req: MeetingCreateDraftRequest) -> NodeView:
        project_or_404(sid)
        try:
            node = registry.create_virtual(
                sid,
                prompt_draft=req.prompt_draft,
                category=req.category,
                motivation=req.motivation,
                scheduled_deps=req.scheduled_deps,
                model_preset_id=req.model_preset_id,
                planspace_id=req.lane_id,
                _proposed_by="meeting",
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if node is None:
            raise HTTPException(409, "project is busy")
        return node_view(node)

    @app.patch("/sessions/{sid}/meeting/drafts/{nid}", response_model=NodeView)
    def meeting_update_draft(
        sid: str, nid: str, req: MeetingUpdateDraftRequest
    ) -> NodeView:
        project = project_or_404(sid)
        kwargs: dict[str, Any] = {}
        if req.prompt_draft is not None:
            kwargs["prompt_draft"] = req.prompt_draft
        if req.motivation is not None:
            kwargs["motivation"] = req.motivation
        if req.scheduled_deps is not None:
            kwargs["scheduled_deps"] = req.scheduled_deps
        if req.prompt_draft is not None or req.scheduled_deps is not None:
            existing = registry.get_node(sid, nid)
            if existing is not None and existing.planspace_id:
                mode = cs.read_planspace_mode(
                    project, existing.planspace_id, store_root=registry.store.root
                )
                kwargs["expected_planspace_mode"] = mode
        try:
            node = registry.update_virtual(sid, nid, **kwargs)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if node is None:
            if registry.get_node(sid, nid) is None:
                raise HTTPException(404, "virtual not found")
            raise HTTPException(409, "node is not an editable virtual")
        return node_view(node)

    @app.delete("/sessions/{sid}/meeting/drafts/{nid}", status_code=204)
    def meeting_delete_draft(sid: str, nid: str) -> None:
        project_or_404(sid)
        try:
            deleted, blockers = registry.delete_virtual(sid, nid)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc
        if blockers:
            raise HTTPException(409, {"blockers": blockers})
        if not deleted:
            raise HTTPException(404, "virtual not found")
        return None

    @app.post(
        "/sessions/{sid}/meeting/drafts/{nid}/promote",
        response_model=PromoteOutcome,
    )
    def meeting_promote(sid: str, nid: str) -> PromoteOutcome:
        project_or_404(sid)
        require_execution_project(sid)
        result = registry.promote_virtual_result(sid, nid)
        node = result.node
        return PromoteOutcome(
            ok=node is not None,
            node=node_view(node) if node is not None else None,
            code=result.code,
            message=result.message or "",
        )

    @app.post("/sessions/{sid}/meeting/nodes/{nid}/rerun", response_model=NodeView)
    def meeting_rerun(sid: str, nid: str) -> NodeView:
        project_or_404(sid)
        try:
            node = registry.rerun_node(sid, nid)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if node is None:
            if registry.get_node(sid, nid) is None:
                raise HTTPException(404, "node not found")
            raise HTTPException(409, "cannot rerun this node")
        return node_view(node)

    @app.post("/sessions/{sid}/meeting/nodes/{nid}/interrupt")
    def meeting_interrupt(sid: str, nid: str) -> dict[str, Any]:
        project_or_404(sid)
        ok = registry.interrupt(sid, nid)
        return {"ok": bool(ok)}

    @app.get("/sessions/{sid}/meeting/gates", response_model=list[GateView])
    def meeting_gates(sid: str) -> list[GateView]:
        project_or_404(sid)
        gates = registry.list_pending_gates(sid)
        if gates is None:
            raise HTTPException(409, "project runtime is unavailable")
        return [GateView(**gate) for gate in gates]

    @app.post("/sessions/{sid}/meeting/gates/{gid}/resolve")
    def meeting_resolve_gate(
        sid: str, gid: str, req: MeetingResolveGateRequest
    ) -> dict[str, Any]:
        project_or_404(sid)
        ok = registry.resolve_gate(
            sid,
            gid,
            allow=req.allow,
            message=req.message,
            source="meeting",
        )
        if not ok:
            raise HTTPException(404, "no pending gate with that id")
        return {"ok": True}
