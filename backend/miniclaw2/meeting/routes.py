"""Meeting HTTP routes installed on the main MiniClaw2 app.

Kept in a separate module so ``app.py`` only wires one call. These routes are
the real target of ``meeting.adapters.http.HttpWorkspacePort``: the meeting
process talks HTTP, never the registry object.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from typing import Any

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

from .. import contextspace as cs
from ..domain import Node, NodeState
from ..meeting_relay import MeetingRelayError, MeetingRelayHub
from .audio import local_speech
from .config import MeetingConfig
from .history import MeetingHistoryStore
from .launcher import (
    MeetingServerLauncher,
    default_workspace_url,
    meeting_host,
    meeting_port,
    meeting_runtime_available,
)
from .local_config import ensure_join_secret
from .model_options import meeting_model_catalog
from .models import GateView, LaneInfo, NodeView, ProjectInfo, PromoteOutcome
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


class MeetingRelayAttachRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    meeting_id: str


class MeetingRelayDetachRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    meeting_id: str | None = None


class MeetingRelayEventRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    meeting_id: str = ""
    event: dict[str, Any] = Field(default_factory=dict)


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
    meeting_launcher: Any | None = None,
    wecom: Any | None = None,
) -> None:
    def project_or_404(sid: str) -> Any:
        project = registry.get_project(sid)
        if project is None:
            raise HTTPException(404, "session not found")
        return project

    lazy_launcher: dict[str, Any] = {}

    def get_launcher() -> Any:
        # Store root is resolved only when a meeting is actually requested:
        # touching registry.store during create_app would initialize the store
        # before the app's lifespan and fight another process for its lock.
        if meeting_launcher is not None:
            return meeting_launcher
        if "instance" not in lazy_launcher:
            lazy_launcher["instance"] = MeetingServerLauncher(
                store_root=registry.store.root
            )
        return lazy_launcher["instance"]

    def base_server_url() -> str:
        if meeting_launcher is not None or os.environ.get(
            "MINICLAW_MEETING_AUTOSTART", "1"
        ) != "0":
            launcher = get_launcher()
            launcher.ensure_running(workspace_url=default_workspace_url())
            url = getattr(launcher, "base_url", None)
            if url:
                return str(url).rstrip("/")
        return f"http://{meeting_host()}:{meeting_port()}"

    def stop_launcher() -> None:
        instance = (
            meeting_launcher if meeting_launcher is not None
            else lazy_launcher.pop("instance", None)
        )
        stop = getattr(instance, "stop", None)
        if callable(stop):
            stop()

    app.state.stop_meeting_server = stop_launcher

    from ..meeting.launcher import default_workspace_url
    relay_hub = (
        MeetingRelayHub(
            registry=registry,
            wecom=wecom,
            server_url=base_server_url,
            callback_base_url=default_workspace_url,
        )
        if wecom is not None
        else None
    )
    app.state.meeting_relay = relay_hub

    def relay_or_503() -> MeetingRelayHub:
        if relay_hub is None:
            raise HTTPException(503, "meeting relay is unavailable")
        return relay_hub

    @app.post("/meeting/relay/attach")
    async def meeting_relay_attach(req: MeetingRelayAttachRequest) -> dict[str, Any]:
        hub = relay_or_503()
        try:
            return await hub.attach(req.meeting_id)
        except MeetingRelayError as exc:
            raise HTTPException(exc.status, str(exc)) from exc

    @app.post("/meeting/relay/detach")
    async def meeting_relay_detach(req: MeetingRelayDetachRequest) -> dict[str, Any]:
        hub = relay_or_503()
        return await hub.detach(req.meeting_id)

    @app.get("/meeting/relay/status")
    async def meeting_relay_status() -> dict[str, Any]:
        hub = relay_or_503()
        return await hub.status()

    @app.post("/meeting/relay/{meeting_id}/event")
    async def meeting_relay_event(
        meeting_id: str,
        req: MeetingRelayEventRequest,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        hub = relay_or_503()
        token = ""
        if authorization and authorization.startswith("Bearer "):
            token = authorization[len("Bearer "):].strip()
        try:
            return await hub.handle_event(meeting_id, req.event, token)
        except MeetingRelayError as exc:
            raise HTTPException(exc.status, str(exc)) from exc

    def project_views() -> list[ProjectInfo]:
        root = cs.contextspace_root(registry.store.root)
        projects: list[ProjectInfo] = []
        for project in registry.list_projects():
            try:
                lane_count = len(cs.list_project_planspace_ids(project, root))
            except Exception:  # noqa: BLE001 - project metadata is advisory
                lane_count = 0
            projects.append(ProjectInfo(
                project_id=project.id,
                name=project.name or project.id,
                archived=project.archived_at is not None,
                lane_count=lane_count,
            ))
        return sorted(projects, key=lambda item: item.name.casefold())

    def issue_meeting_join(project_id: str) -> dict[str, Any]:
        secret = ensure_join_secret(registry.store.root)
        from secrets import token_urlsafe

        try:
            server_url = base_server_url()
        except Exception as exc:  # noqa: BLE001 - surfaced to the UI
            raise HTTPException(
                503, f"meeting server is unavailable: {exc}"
            ) from exc
        meeting_id = f"m_{token_urlsafe(8)}"
        ttl = 900.0
        token, expires_at = issue_token(
            secret,
            meeting_id=meeting_id,
            project_id=project_id,
            ttl_seconds=ttl,
        )
        ws_url = server_url.replace("http://", "ws://", 1) + "/v1/session"
        default_config = MeetingConfig()
        return {
            "meeting_id": meeting_id,
            "project_id": project_id,
            "ws_url": ws_url,
            "meeting_server": server_url,
            "join_token": token,
            "expires_at": expires_at,
            "protocol": "openskydive-v1",
            "audio_rate": default_config.speech.audio_rate,
            "speech": {
                "stt": default_config.speech.stt,
                "models": local_speech.catalog(
                    runtime=meeting_runtime_available()
                ),
            },
            "models": model_catalog_payload(),
        }

    @app.post("/meeting/token")
    def global_meeting_token() -> dict[str, Any]:
        """Issue a project-agnostic meeting token (the user picks project/lane)."""
        return issue_meeting_join("")

    def model_catalog_payload() -> dict[str, Any]:
        try:
            catalog = meeting_model_catalog(store_root=registry.store.root)
        except ValueError as exc:
            raise HTTPException(503, f"model presets are unavailable: {exc}") from exc
        return catalog.model_dump()

    @app.get("/meeting/models")
    def global_meeting_models() -> dict[str, Any]:
        """Predefined brain providers, each with its selectable model presets."""
        return model_catalog_payload()

    @app.get("/meeting/speech-models")
    def global_meeting_speech_models() -> dict[str, Any]:
        config = MeetingConfig()
        return {
            "default_stt": config.speech.stt,
            "models": local_speech.catalog(
                runtime=meeting_runtime_available()
            ),
            "models_root": str(local_speech.models_root()),
        }

    def history_store() -> MeetingHistoryStore:
        return MeetingHistoryStore.for_store(registry.store.root)

    @app.get("/meeting/history")
    def meeting_history(limit: int = 100) -> dict[str, Any]:
        """Past and live meetings on this host, newest first."""
        bounded = max(1, min(int(limit), 500))
        return {
            "meetings": [
                meta.model_dump() for meta in history_store().list(limit=bounded)
            ]
        }

    @app.get("/meeting/history/{meeting_id}")
    def meeting_history_detail(meeting_id: str) -> dict[str, Any]:
        """One meeting's transcript records and agent actions, for replay."""
        loaded = history_store().load(meeting_id)
        if loaded is None:
            raise HTTPException(404, "meeting not found")
        return loaded

    @app.get("/meeting/history/{meeting_id}/audio/{name}")
    def meeting_history_audio(meeting_id: str, name: str) -> FileResponse:
        path = history_store().audio_path(meeting_id, name)
        if path is None:
            raise HTTPException(404, "recording not found")
        return FileResponse(path, media_type="audio/wav")

    @app.delete("/meeting/history/{meeting_id}", status_code=204)
    def meeting_history_delete(meeting_id: str) -> None:
        if not history_store().delete(meeting_id):
            raise HTTPException(404, "meeting not found")
        return None

    @app.get("/meeting/projects", response_model=list[ProjectInfo])
    def global_meeting_projects() -> list[ProjectInfo]:
        return project_views()

    @app.post("/sessions/{sid}/meeting/token")
    def meeting_token(sid: str) -> dict[str, Any]:
        project_or_404(sid)
        return issue_meeting_join(sid)

    @app.get("/sessions/{sid}/meeting/models")
    def meeting_models(sid: str) -> dict[str, Any]:
        project_or_404(sid)
        return model_catalog_payload()

    @app.get("/sessions/{sid}/meeting/speech-models")
    def meeting_speech_models(sid: str) -> dict[str, Any]:
        project_or_404(sid)
        config = MeetingConfig()
        return {
            "default_stt": config.speech.stt,
            "models": local_speech.catalog(
                runtime=meeting_runtime_available()
            ),
            "models_root": str(local_speech.models_root()),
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
