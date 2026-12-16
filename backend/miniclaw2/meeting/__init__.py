"""Meeting mode: a voice/voice-adjacent control plane over a workspace port.

The package is import-safe without the optional ``meeting`` extra: nothing
here imports ``pipecat`` at module import time, and the coupling surface is
``meeting.ports.WorkspacePort``. It never imports ``miniclaw2.registry``.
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
