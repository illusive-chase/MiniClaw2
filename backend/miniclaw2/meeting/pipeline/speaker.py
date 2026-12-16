"""Speaker identity mapping for multi-party meetings."""

from __future__ import annotations

from dataclasses import dataclass, field

from ..models import ParticipantInfo


@dataclass
class SpeakerTracker:
    participants: dict[str, ParticipantInfo] = field(default_factory=dict)
    _anonymous_seq: int = 0

    def register(self, participant: ParticipantInfo) -> None:
        self.participants[participant.speaker_id] = participant

    def identify(
        self,
        speaker_id: str | None,
        *,
        language: str = "zh",
    ) -> ParticipantInfo:
        if speaker_id and speaker_id in self.participants:
            return self.participants[speaker_id]
        self._anonymous_seq += 1
        lang = language if language in ("zh", "en", "ja") else "zh"
        name = f"Guest {self._anonymous_seq}"
        if speaker_id:
            info = ParticipantInfo(
                speaker_id=speaker_id,
                speaker_name=name,
                role="guest",
                language=lang,  # type: ignore[arg-type]
            )
            self.participants[speaker_id] = info
            return info
        return ParticipantInfo(
            speaker_id=f"anon-{self._anonymous_seq}",
            speaker_name=name,
            role="guest",
            language=lang,  # type: ignore[arg-type]
        )
