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
from pydantic import BaseModel, ConfigDict

from ..audio import STT, TTS
from ..brain.agent import AgentBackend
from ..config import MeetingConfig
from ..ports import WorkspacePort
from ..protocol import ErrorEvent, encode_envelope
from ..session import MeetingConnection
from ..token import TokenError
from .sessions import SessionRegistry

logger = logging.getLogger(__name__)


class MeetingUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    effort: str | None = None
    model_preset_id: str | None = None
    language: str | None = None
    stt: str | None = None
    tts: str | None = None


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
) -> FastAPI:
    app = FastAPI(title="MiniClaw2 Meeting")
    registry = SessionRegistry(secret)
    default_config = config or MeetingConfig()
    connections: dict[str, MeetingConnection] = {}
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
        try:
            update = session.config.model_dump()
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
        session.config = new_config
        connection = connections.get(meeting_id)
        if connection is not None:
            await connection.update_config(new_config)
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

        async def send_event(event: dict[str, Any]) -> None:
            await websocket.send_json(event)

        async def send_media(frame: bytes) -> None:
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
        if previous is not None:
            await previous.close()
        connections[claims.meeting_id] = connection
        session.status = "active"

        try:
            while True:
                message = await websocket.receive()
                if message["type"] == "websocket.disconnect":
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
                if connection.ended:
                    break
        except WebSocketDisconnect:
            pass
        finally:
            if connections.get(claims.meeting_id) is connection:
                connections.pop(claims.meeting_id, None)
            end_requested = connection.end_requested
            await connection.close()
            if owns_port:
                aclose = getattr(connection_port, "aclose", None)
                if aclose is not None:
                    await aclose()
            if end_requested:
                registry.end(claims.meeting_id)

    @app.post("/meetings/{meeting_id}/end")
    async def end(
        meeting_id: str,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        claims = authorize(authorization)
        if claims.meeting_id != meeting_id:
            raise HTTPException(401, "token does not belong to this meeting")
        connection = connections.pop(meeting_id, None)
        minutes: dict[str, Any] | None = None
        if connection is not None:
            await connection.close()
            minutes = connection.minutes().model_dump()
        session = registry.end(meeting_id)
        if session is None:
            return {"ok": True, "meeting_id": meeting_id}
        result: dict[str, Any] = {"ok": True, **registry.describe(session)}
        if minutes is not None:
            result["minutes"] = minutes
        return result

    return app
