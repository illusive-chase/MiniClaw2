"""Standalone meeting FastAPI app (binds 127.0.0.1:8765 by default).

Pipecat is only imported when an offer is actually negotiated; the health,
status and auth paths work without the optional extra so ``--dry-run`` can
verify liveness on a machine that has not installed it.
"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, ConfigDict

from ..config import MeetingConfig
from ..token import TokenError
from .sessions import SessionRegistry


class OfferRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sdp: str
    type: str = "offer"


class EndRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    meeting_id: str


def _bearer(authorization: str | None) -> str:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "missing bearer token")
    return authorization[len("Bearer "):]


def create_meeting_app(
    secret: str,
    *,
    config: MeetingConfig | None = None,
) -> FastAPI:
    app = FastAPI(title="MiniClaw2 Meeting")
    registry = SessionRegistry(secret)
    default_config = config or MeetingConfig()

    def authorize(authorization: str | None) -> Any:
        token = _bearer(authorization)
        try:
            return registry.authorize(token)
        except TokenError as exc:
            raise HTTPException(401, str(exc)) from exc

    @app.get("/health")
    def health() -> dict[str, Any]:
        try:
            import pipecat  # noqa: F401
        except ImportError:
            pipecat_available = False
        else:
            pipecat_available = True
        return {
            "ok": True,
            "pipecat": pipecat_available,
            "bind": f"{default_config.bind_host}:{default_config.bind_port}",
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

    @app.post("/meetings/{meeting_id}/offer")
    def offer(
        meeting_id: str,
        _req: OfferRequest,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        claims = authorize(authorization)
        if claims.meeting_id != meeting_id:
            raise HTTPException(401, "token does not belong to this meeting")
        registry.ensure_for_claims(claims, default_config)
        try:
            import pipecat  # noqa: F401
        except ImportError as exc:
            raise HTTPException(
                501,
                "pipecat is not installed; install the meeting extra",
            ) from exc
        raise HTTPException(501, "pipeline runner not built yet")

    @app.post("/meetings/{meeting_id}/end")
    def end(
        meeting_id: str,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        claims = authorize(authorization)
        if claims.meeting_id != meeting_id:
            raise HTTPException(401, "token does not belong to this meeting")
        session = registry.end(meeting_id)
        if session is None:
            return {"ok": True, "meeting_id": meeting_id}
        return {"ok": True, **registry.describe(session)}

    return app
