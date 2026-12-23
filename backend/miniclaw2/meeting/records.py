"""Real-time transcript records for a meeting session.

Every user input (typed text or transcribed voice) and every agent reply
creates a :class:`TranscriptRecord`. The same record id is updated while the
agent streams, so clients see partial text and then a final record.

A voice recording becomes a record as soon as it arrives, with
``status="transcribing"`` and a saved ``audio`` file. The record is then
updated to ``done`` (with text) or ``error`` (with ``error``), so a recording
whose transcription failed is still kept in the history.

A log may carry a ``sink`` (the meeting's host-local journal): every upsert of
a final record is also written there. Partial agent text is only written
once it becomes final.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from .config import Language

Role = Literal["user", "agent"]
Modality = Literal["text", "voice"]
VoiceStatus = Literal["transcribing", "done", "error"]
TranscriptSource = Literal["web", "wecom"]


class TranscriptRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    record_id: str
    role: Role
    modality: Modality
    text: str
    final: bool = True
    ts: float
    language: Language = "zh"
    # Voice recordings only.
    utterance_id: str = ""
    status: VoiceStatus | None = None
    error: str = ""
    audio: str = ""
    duration_ms: int = 0
    interrupted: bool = False
    #: Which client the record came from; ``wecom`` marks a WeCom relay input.
    source: TranscriptSource = "web"


def new_record_id() -> str:
    return "r_" + uuid.uuid4().hex[:16]


RecordSink = Callable[[TranscriptRecord], None]


class TranscriptLog:
    """Ordered list of transcript records for one meeting."""

    def __init__(self, sink: RecordSink | None = None) -> None:
        self._order: list[str] = []
        self._records: dict[str, TranscriptRecord] = {}
        self.sink = sink

    def upsert(self, record: TranscriptRecord) -> TranscriptRecord:
        if record.record_id not in self._records:
            self._order.append(record.record_id)
        self._records[record.record_id] = record
        if self.sink is not None and (record.final or record.modality == "voice"):
            self.sink(record)
        return record

    def append(
        self,
        *,
        role: Role,
        modality: Modality,
        text: str,
        ts: float,
        language: Language = "zh",
        final: bool = True,
        record_id: str | None = None,
        **extra: Any,
    ) -> TranscriptRecord:
        record = TranscriptRecord(
            record_id=record_id or new_record_id(),
            role=role,
            modality=modality,
            text=text,
            final=final,
            ts=ts,
            language=language,
            **extra,
        )
        return self.upsert(record)

    def get(self, record_id: str) -> TranscriptRecord | None:
        return self._records.get(record_id)

    def list(self) -> list[TranscriptRecord]:
        return [self._records[rid] for rid in self._order if rid in self._records]

    def snapshot(self) -> list[dict[str, Any]]:
        return [record.model_dump() for record in self.list()]

    def clear(self) -> None:
        self._order.clear()
        self._records.clear()
