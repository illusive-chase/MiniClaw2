"""Standalone meeting FastAPI app (binds 127.0.0.1:8765 by default).

The wire contract follows OpenSkydive's session protocol: one WebSocket per
session at ``/v1/session`` carrying JSON envelopes and binary PCM16 24 kHz
audio frames. There is no Pipecat pipeline and no WebRTC/SDP negotiation.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Header, HTTPException, WebSocket, WebSocketDisconnect
from starlette.websockets import WebSocketState
from pydantic import BaseModel, ConfigDict

from ...providers.claude_native.hook_routes import install_hook_routes
from ..audio import STT, TTS
from ..brain.agent import AgentBackend
from ..config import MeetingConfig
from ..history import MeetingHistoryStore, MeetingJournal
from ..ports import WorkspacePort
from ..protocol import ErrorEvent, encode_envelope
from ..relay import RelaySink, RelayTarget
from ..session import MeetingConnection, engine_config_problems
from ..token import TokenError, instance_fingerprint
from .sessions import SessionRegistry

logger = logging.getLogger(__name__)


class MeetingUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    effort: str | None = None
    model_preset_id: str | None = None
    language: str | None = None
    stt: str | None = None
    tts: str | None = None


class RelayAttachRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    callback_url: str
    relay_token: str


class RelayInputRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str
    source: str = "wecom"


async def _close_socket(websocket: WebSocket, code: int, reason: str) -> None:
    """Close a client socket, ignoring one that is already gone."""
    try:
        await websocket.close(code=code, reason=reason)
    except Exception:  # noqa: BLE001 - already closed or disconnected
        pass


def _bearer(authorization: str | None) -> str:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "missing bearer token")
    return authorization[len("Bearer "):]


def create_meeting_app(
    secret: str,
    *,
    config: MeetingConfig | None = None,
    port: WorkspacePort | None = None,
    backend: AgentBackend | None = None,
    stt: STT | None = None,
    tts: TTS | None = None,
    store_root: Path | None = None,
    workspace_url: str | None = None,
    relay_sender: Any | None = None,
) -> FastAPI:
    app = FastAPI(title="MiniClaw2 Meeting")
    # The meeting brain's Claude/TClaude backend is the same PTY native
    # session the node runner uses, and its hooks call back into whichever
    # process owns the session. That is this process, so it serves the hook
    # routes itself (hook entries are ensured by the ``__main__`` entrypoint).
    install_hook_routes(app)
    registry = SessionRegistry(secret)
    instance = instance_fingerprint(
        secret, store_root=store_root, workspace_url=workspace_url
    )
    default_config = config or MeetingConfig()
    connections: dict[str, MeetingConnection] = {}
    # The socket behind each live connection, so ending a meeting over HTTP
    # (or a newer connection replacing this one) can close it and wake the
    # handler blocked in ``websocket.receive()``.
    sockets: dict[str, WebSocket] = {}
    # Host-local history (``<store>/meetings/<id>/``); one journal per
    # meeting, reused when the client reconnects.
    history = (
        MeetingHistoryStore.for_store(store_root) if store_root is not None else None
    )
    journals: dict[str, MeetingJournal] = {}
    # WeCom relay sinks, one per meeting that attached; memory only.
    relays: dict[str, RelaySink] = {}
    if history is not None:
        # A fresh meeting process has no live connections: meetings left
        # "live" by a previous process were cut off, not still running.
        history.mark_interrupted()

    def journal_for(meeting_id: str, started_at: float) -> MeetingJournal | None:
        if history is None:
            return None
        journal = journals.get(meeting_id)
        if journal is None:
            journal = history.open(meeting_id, started_at=started_at)
            if journal is None:
                return None
            journals[meeting_id] = journal
        else:
            journal.update(status="live", ended_at=None)
        return journal

    def finish_journal(meeting_id: str, status: str) -> None:
        journal = journals.get(meeting_id)
        if journal is None:
            return
        journal.finish(status)  # type: ignore[arg-type]
        if status == "ended":
            journals.pop(meeting_id, None)

    if port is None and not workspace_url:
        from ..adapters.memory import MemoryPort

        port = MemoryPort()

    def authorize(authorization: str | None) -> Any:
        token = _bearer(authorization)
        try:
            return registry.authorize(token)
        except TokenError as exc:
            raise HTTPException(401, str(exc)) from exc

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {
            "ok": True,
            "protocol": "openskydive-v1",
            "instance": instance,
            "bind": f"{default_config.bind_host}:{default_config.bind_port}",
            "speech": {
                "stt": default_config.speech.stt,
                "tts": default_config.speech.tts,
                "audio_rate": default_config.speech.audio_rate,
            },
        }

    @app.get("/meetings/{meeting_id}")
    def get_meeting(
        meeting_id: str,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        claims = authorize(authorization)
        if claims.meeting_id != meeting_id:
            raise HTTPException(401, "token does not belong to this meeting")
        session = registry.ensure_for_claims(claims, default_config)
        if session.status == "ended":
            raise HTTPException(410, "meeting ended")
        return registry.describe(session)

    @app.get("/meetings/{meeting_id}/records")
    def get_records(
        meeting_id: str,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        claims = authorize(authorization)
        if claims.meeting_id != meeting_id:
            raise HTTPException(401, "token does not belong to this meeting")
        session = registry.ensure_for_claims(claims, default_config)
        return {
            "meeting_id": session.meeting_id,
            "records": session.records.snapshot(),
        }

    def _relay_sink(meeting_id: str) -> RelaySink:
        sink = relays.get(meeting_id)
        if sink is None:
            sink = RelaySink(meeting_id, sender=relay_sender)
            relays[meeting_id] = sink
        return sink

    @app.post("/meetings/{meeting_id}/relay/attach")
    async def relay_attach(
        meeting_id: str,
        req: RelayAttachRequest,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        claims = authorize(authorization)
        if claims.meeting_id != meeting_id:
            raise HTTPException(401, "token does not belong to this meeting")
        session = registry.ensure_for_claims(claims, default_config)
        if session.status == "ended":
            raise HTTPException(410, "meeting ended")
        _relay_sink(meeting_id).attach(RelayTarget(
            callback_url=req.callback_url, relay_token=req.relay_token
        ))
        return {"ok": True, "meeting_id": meeting_id, "attached": True}

    @app.post("/meetings/{meeting_id}/relay/detach")
    async def relay_detach(
        meeting_id: str,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        claims = authorize(authorization)
        if claims.meeting_id != meeting_id:
            raise HTTPException(401, "token does not belong to this meeting")
        # Keep the sink object: a live connection still holds it, and
        # detaching only clears its target.
        sink = relays.get(meeting_id)
        if sink is not None:
            sink.detach()
        return {"ok": True, "meeting_id": meeting_id, "attached": False}

    @app.get("/meetings/{meeting_id}/relay")
    async def relay_status(
        meeting_id: str,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        claims = authorize(authorization)
        if claims.meeting_id != meeting_id:
            raise HTTPException(401, "token does not belong to this meeting")
        sink = relays.get(meeting_id)
        return {"attached": bool(sink is not None and sink.attached), "meeting_id": meeting_id}

    @app.post("/meetings/{meeting_id}/relay/input")
    async def relay_input(
        meeting_id: str,
        req: RelayInputRequest,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        claims = authorize(authorization)
        if claims.meeting_id != meeting_id:
            raise HTTPException(401, "token does not belong to this meeting")
        session = registry.ensure_for_claims(claims, default_config)
        if session.status == "ended":
            raise HTTPException(410, "meeting ended")
        connection = connections.get(meeting_id)
        if connection is None or connection.ended:
            raise HTTPException(409, "meeting is not connected")
        accepted = await connection.receive_relay_input(req.text, req.source)
        if not accepted:
            raise HTTPException(400, "empty text")
        return {"ok": True, "meeting_id": meeting_id}

    @app.patch("/meetings/{meeting_id}")
    async def update_meeting(
        meeting_id: str,
        req: MeetingUpdateRequest,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        claims = authorize(authorization)
        if claims.meeting_id != meeting_id:
            raise HTTPException(401, "token does not belong to this meeting")
        session = registry.ensure_for_claims(claims, default_config)
        if session.status == "ended":
            raise HTTPException(410, "meeting ended")
        connection = connections.get(meeting_id)
        current = connection.config if connection is not None else session.config
        try:
            update = current.model_dump()
            if req.effort is not None:
                update["agent"]["effort"] = req.effort
            if req.model_preset_id is not None:
                update["agent"]["model_preset_id"] = req.model_preset_id
            if req.language is not None:
                update["language"] = req.language
            if req.stt is not None:
                update["speech"]["stt"] = req.stt
            if req.tts is not None:
                update["speech"]["tts"] = req.tts
            new_config = MeetingConfig.model_validate(update)
        except Exception as exc:  # noqa: BLE001 - pydantic validation error
            raise HTTPException(400, str(exc)) from exc
        # Reject a change whose engine cannot be built rather than reporting
        # a config that never took effect.
        if connection is not None:
            problems = connection.config_problems(new_config)
        else:
            problems = engine_config_problems(
                new_config,
                current,
                store_root=store_root,
                agent=backend is None,
                stt=stt is None,
                tts=tts is None,
            )
        if problems:
            raise HTTPException(400, "; ".join(problems)[:500])
        if connection is not None:
            new_config = await connection.update_config(new_config)
        session.config = new_config
        return {**registry.describe(session), "config": new_config.model_dump()}

    @app.websocket("/v1/session")
    async def meeting_session(websocket: WebSocket) -> None:
        token = (
            websocket.query_params.get("meeting_token")
            or websocket.query_params.get("token")
            or ""
        )
        if not token:
            header = websocket.headers.get("authorization", "")
            if header.startswith("Bearer "):
                token = header[len("Bearer "):]
        if not token:
            await websocket.close(code=4401, reason="missing meeting token")
            return
        try:
            claims = registry.authorize(token)
        except TokenError as exc:
            await websocket.close(code=4401, reason=str(exc))
            return
        session = registry.ensure_for_claims(claims, default_config)
        if session.status == "ended":
            await websocket.close(code=4410, reason="meeting ended")
            return

        await websocket.accept()
        session_id = f"s_{claims.meeting_id}"

        # Once the socket was closed from elsewhere (HTTP end, a replacing
        # connection) late output from in-flight work is dropped, not raised.
        async def send_event(event: dict[str, Any]) -> None:
            if websocket.application_state == WebSocketState.CONNECTED:
                await websocket.send_json(event)

        async def send_media(frame: bytes) -> None:
            if websocket.application_state == WebSocketState.CONNECTED:
                await websocket.send_bytes(frame)

        connection_port = port
        owns_port = False
        if connection_port is None:
            from ..adapters.http import HttpWorkspacePort

            assert workspace_url is not None
            connection_port = HttpWorkspacePort(
                workspace_url, join_token=token
            )
            owns_port = True
        try:
            connection = MeetingConnection(
                session_id=session_id,
                meeting_id=claims.meeting_id,
                project_id=claims.project_id,
                config=session.config,
                port=connection_port,
                records=session.records,
                backend=backend,
                stt=stt,
                tts=tts,
                store_root=store_root,
                send_event=send_event,
                send_media=send_media,
                journal=journal_for(claims.meeting_id, session.created_at),
                relay_sink=_relay_sink(claims.meeting_id),
            )
        except Exception as exc:  # noqa: BLE001 - report over the wire
            envelope = encode_envelope(
                ErrorEvent(code="startup", message=str(exc)[:300]),
                session=session_id,
                event_id="evt_" + str(int(time.time() * 1000)),
                ts=time.time(),
            )
            await websocket.send_json(envelope)
            await websocket.close(code=1011, reason="meeting session failed")
            if owns_port:
                aclose = getattr(connection_port, "aclose", None)
                if aclose is not None:
                    await aclose()
            return

        previous = connections.get(claims.meeting_id)
        previous_socket = sockets.get(claims.meeting_id)
        connections[claims.meeting_id] = connection
        sockets[claims.meeting_id] = websocket
        if previous is not None:
            await previous.close()
        if previous_socket is not None and previous_socket is not websocket:
            await _close_socket(previous_socket, 4409, "replaced by a newer connection")
        session.status = "active"

        try:
            while True:
                message = await websocket.receive()
                if message["type"] == "websocket.disconnect":
                    break
                if connection.ended:
                    # Ended elsewhere (HTTP end or a newer connection) while
                    # this frame was in flight: never act on it.
                    break
                try:
                    text = message.get("text")
                    if text is not None:
                        await connection.handle_text_frame(text)
                    else:
                        data = message.get("bytes")
                        if data is not None:
                            await connection.handle_binary(data)
                except Exception as exc:  # noqa: BLE001 - keep the session alive
                    logger.exception("meeting session frame failed")
                    await connection.emit_error("internal", str(exc)[:300])
                if connections.get(claims.meeting_id) is connection:
                    session.config = connection.config
                if connection.ended:
                    break
        except WebSocketDisconnect:
            pass
        finally:
            if connections.get(claims.meeting_id) is connection:
                connections.pop(claims.meeting_id, None)
            if sockets.get(claims.meeting_id) is websocket:
                sockets.pop(claims.meeting_id, None)
            end_requested = connection.end_requested
            await connection.close()
            if owns_port:
                aclose = getattr(connection_port, "aclose", None)
                if aclose is not None:
                    await aclose()
            if end_requested:
                registry.end(claims.meeting_id)
                finish_journal(claims.meeting_id, "ended")
                sink = relays.pop(claims.meeting_id, None)
                if sink is not None:
                    await sink.close()
            elif claims.meeting_id not in connections:
                finish_journal(claims.meeting_id, "disconnected")

    @app.post("/meetings/{meeting_id}/end")
    async def end(
        meeting_id: str,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        claims = authorize(authorization)
        if claims.meeting_id != meeting_id:
            raise HTTPException(401, "token does not belong to this meeting")
        connection = connections.pop(meeting_id, None)
        websocket = sockets.pop(meeting_id, None)
        minutes: dict[str, Any] | None = None
        if connection is not None:
            await connection.close()
            minutes = connection.minutes().model_dump()
        session = registry.end(meeting_id)
        finish_journal(meeting_id, "ended")
        sink = relays.pop(meeting_id, None)
        if sink is not None:
            await sink.close()
        if websocket is not None:
            # Closing the socket wakes the session handler out of receive().
            await _close_socket(websocket, 4410, "meeting ended")
        if session is None:
            return {"ok": True, "meeting_id": meeting_id}
        result: dict[str, Any] = {"ok": True, **registry.describe(session)}
        if minutes is not None:
            result["minutes"] = minutes
        return result

    return app
