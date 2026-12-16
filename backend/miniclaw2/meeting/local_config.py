"""Host-local meeting secrets: provider API keys and the HMAC join secret.

Kept out of metadata sync: the inventory excludes ``meeting.local.json`` and
the store ``.gitignore`` lists it, matching ``feishu.local.json``.
"""

from __future__ import annotations

import json
import os
import secrets
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError

MEETING_LOCAL_FILENAME = "meeting.local.json"


class MeetingLocalConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    join_secret: str = ""
    api_keys: dict[str, str] = Field(default_factory=dict)


def meeting_local_path(root: Path) -> Path:
    return root / MEETING_LOCAL_FILENAME


def load_meeting_local(root: Path) -> MeetingLocalConfig:
    try:
        payload = json.loads(meeting_local_path(root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return MeetingLocalConfig()
    try:
        return MeetingLocalConfig.model_validate(payload)
    except ValidationError:
        return MeetingLocalConfig()


def ensure_join_secret(root: Path) -> str:
    """Return the host join secret, creating and persisting one if absent."""
    config = load_meeting_local(root)
    if config.join_secret:
        return config.join_secret
    config.join_secret = secrets.token_urlsafe(32)
    path = meeting_local_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(config.model_dump(), indent=2), encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(path)
    return config.join_secret
