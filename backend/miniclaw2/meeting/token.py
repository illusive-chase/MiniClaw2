"""HMAC-signed short-lived meeting join tokens.

``join_token = base64url(payload).base64url(hmac_sha256(secret, payload))``
where payload is ``meeting_id|project_id|exp``. A token may be bound to one
project, or carry an empty ``project_id`` for a global meeting where the user
picks the project and lane inside the conversation. Tokens are bound to one
meeting and expire after the configured TTL.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import time
from dataclasses import dataclass
from pathlib import Path


class TokenError(ValueError):
    """Token is malformed, expired, or does not match this project/meeting."""


@dataclass(frozen=True)
class MeetingTokenClaims:
    meeting_id: str
    project_id: str
    exp: float


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


def sign_token(
    secret: str,
    *,
    meeting_id: str,
    project_id: str,
    exp: float,
) -> str:
    if not secret:
        raise TokenError("join secret is required")
    payload = f"{meeting_id}|{project_id}|{exp:.6f}".encode("utf-8")
    signature = hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).digest()
    return f"{_b64(payload)}.{_b64(signature)}"


def verify_token(
    secret: str,
    token: str,
    *,
    now: float | None = None,
    meeting_id: str | None = None,
    project_id: str | None = None,
) -> MeetingTokenClaims:
    try:
        payload_b64, signature_b64 = token.split(".", 1)
        payload = _unb64(payload_b64)
        signature = _unb64(signature_b64)
    except (ValueError, AttributeError) as exc:
        raise TokenError("malformed token") from exc
    expected = hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).digest()
    if not hmac.compare_digest(signature, expected):
        raise TokenError("invalid token signature")
    try:
        raw_meeting, raw_project, raw_exp = payload.decode("utf-8").split("|", 2)
        exp = float(raw_exp)
    except (UnicodeDecodeError, ValueError) as exc:
        raise TokenError("malformed token payload") from exc
    moment = time.time() if now is None else now
    if exp <= moment:
        raise TokenError("token expired")
    if meeting_id is not None and raw_meeting != meeting_id:
        raise TokenError("token does not belong to this meeting")
    if (
        project_id is not None
        and raw_project
        and raw_project != project_id
    ):
        raise TokenError("token does not belong to this project")
    return MeetingTokenClaims(
        meeting_id=raw_meeting,
        project_id=raw_project,
        exp=exp,
    )


def issue_token(
    secret: str,
    *,
    meeting_id: str,
    project_id: str,
    ttl_seconds: float = 900.0,
    now: float | None = None,
) -> tuple[str, float]:
    moment = time.time() if now is None else now
    exp = moment + ttl_seconds
    return (
        sign_token(
            secret,
            meeting_id=meeting_id,
            project_id=project_id,
            exp=exp,
        ),
        exp,
    )


def instance_fingerprint(
    secret: str,
    *,
    store_root: Path | str | None,
    workspace_url: str | None,
) -> str:
    """Identify one meeting-server configuration without revealing the secret.

    The main app and the meeting process both derive this from the join
    secret, the store root and the main app's base URL. ``/health`` reports it
    so a launcher can tell its own server from another MiniClaw2 instance or a
    stale process that happens to hold the same port.
    """
    root = ""
    if store_root:
        root = str(Path(store_root).expanduser().resolve())
    url = (workspace_url or "").rstrip("/")
    payload = f"miniclaw2-meeting-instance|{root}|{url}".encode("utf-8")
    key = (secret or "").encode("utf-8")
    return hmac.new(key, payload, hashlib.sha256).hexdigest()[:32]
