"""Meeting mode: a voice/text control plane over a workspace port.

The package is import-safe with the core dependencies: no Pipecat or WebRTC
client is imported, and the coupling surface is ``meeting.ports.WorkspacePort``.
It never imports ``miniclaw2.registry``.
"""

from __future__ import annotations

from .config import MeetingConfig
from .models import (
    GateView,
    LaneInfo,
    NodeView,
    ParticipantInfo,
    PromoteOutcome,
)
from .ports import EventFeed, WorkspacePort

__all__ = [
    "EventFeed",
    "GateView",
    "LaneInfo",
    "MeetingConfig",
    "NodeView",
    "ParticipantInfo",
    "PromoteOutcome",
    "WorkspacePort",
]
