"""Meeting session lifecycle for the standalone meeting process."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Literal

from ..config import MeetingConfig
from ..records import TranscriptLog
from ..token import MeetingTokenClaims, TokenError, verify_token

SessionStatus = Literal["created", "active", "ended"]


@dataclass
class MeetingSession:
    meeting_id: str
    project_id: str
    config: MeetingConfig
    status: SessionStatus = "created"
    created_at: float = field(default_factory=time.time)
    ended_at: float | None = None
    expires_at: float = 0.0
    minuted: bool = False
    tasks: list[str] = field(default_factory=list)
    records: TranscriptLog = field(default_factory=TranscriptLog)


class SessionRegistry:
    """In-process map of meeting id to session, gated by HMAC join tokens."""

    def __init__(self, secret: str) -> None:
        self._secret = secret
        self._sessions: dict[str, MeetingSession] = {}

    def authorize(
        self,
        token: str,
        *,
        meeting_id: str | None = None,
        project_id: str | None = None,
        now: float | None = None,
    ) -> MeetingTokenClaims:
        claims = verify_token(
            self._secret,
            token,
            now=now,
            meeting_id=meeting_id,
            project_id=project_id,
        )
        return claims

    def create(
        self,
        *,
        meeting_id: str,
        project_id: str,
        expires_at: float,
        config: MeetingConfig | None = None,
    ) -> MeetingSession:
        session = MeetingSession(
            meeting_id=meeting_id,
            project_id=project_id,
            config=config or MeetingConfig(),
            expires_at=expires_at,
        )
        self._sessions[meeting_id] = session
        return session

    def get(self, meeting_id: str) -> MeetingSession | None:
        return self._sessions.get(meeting_id)

    def end(self, meeting_id: str) -> MeetingSession | None:
        session = self._sessions.get(meeting_id)
        if session is None:
            return None
        if session.status != "ended":
            session.status = "ended"
            session.ended_at = time.time()
        return session

    def ensure_for_claims(
        self, claims: MeetingTokenClaims, config: MeetingConfig | None = None
    ) -> MeetingSession:
        session = self._sessions.get(claims.meeting_id)
        if session is not None:
            if session.project_id != claims.project_id:
                raise TokenError("meeting belongs to another project")
            return session
        return self.create(
            meeting_id=claims.meeting_id,
            project_id=claims.project_id,
            expires_at=claims.exp,
            config=config,
        )

    def describe(self, session: MeetingSession) -> dict[str, Any]:
        return {
            "meeting_id": session.meeting_id,
            "project_id": session.project_id,
            "status": session.status,
            "created_at": session.created_at,
            "ended_at": session.ended_at,
            "record_count": len(session.records.list()),
        }
