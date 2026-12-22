"""Meeting session configuration (serializable, no secrets).

The voice and text side follows OpenSkydive's scheme: one WebSocket session
carries JSON envelopes plus a 24 kHz PCM16 audio lane, and speech-to-text /
text-to-speech are pluggable specs (``vendor[:model]``) rather than a
Pipecat pipeline.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

Language = Literal["zh", "en", "ja"]
EffortLevel = Literal["fast", "standard", "deep"]


class AgentConfig(BaseModel):
    """The one meeting agent: conversation and draft authoring.

    Provider and model come from the resolved model preset (``claude`` or
    ``codex``). ``effort`` is a manual thinking-effort tier chosen for the
    whole meeting; it replaces the old separate execution brain.
    """

    model_config = ConfigDict(extra="forbid")

    model_preset_id: str = ""  # empty: resolve through the project's default preset
    effort: EffortLevel = "standard"


class SpeechConfig(BaseModel):
    """Speech-to-text and text-to-speech specs.

    ``stt`` and ``tts`` mirror OpenSkydive's ``vendor[:model]`` specs:

    - ``whisper:small`` / ``whisper:turbo`` / ``parakeet:v3`` /
      ``canary:180m-flash``: an on-device ONNX speech model (downloaded and
      run by the meeting backend, no key, audio stays on this machine)
    - ``whisper-local`` / ``whisper-local:<model>``: an OpenAI-compatible
      Whisper server on loopback (default ``http://127.0.0.1:8178/v1``)
    - ``openai:<model>``: hosted transcription / speech synthesis
    - ``fake:<text>`` (STT) and ``mock`` / ``off`` (TTS): offline test doubles

    ``tts="off"`` means the brain only sends ``say`` events and the client
    speaks them with its on-device voice (the OpenSkydive app default).
    """

    model_config = ConfigDict(extra="forbid")

    stt: str = "whisper:small"
    stt_language: str = ""  # empty: follow MeetingConfig.language
    whisper_local_url: str = "http://127.0.0.1:8178/v1"
    tts: str = "off"
    tts_voice: str = "alloy"
    tts_model: str = "gpt-4o-mini-tts"
    audio_rate: int = Field(default=24000, ge=8000, le=48000)
    max_talk_seconds: float = Field(default=120.0, gt=0, le=600)


class MeetingConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent: AgentConfig = Field(default_factory=AgentConfig)
    speech: SpeechConfig = Field(default_factory=SpeechConfig)
    language: Language = "zh"
    default_category: Literal["regular", "planning", "review"] = "regular"
    allow_voice_permission_approval: bool = False
    bind_host: str = "127.0.0.1"
    bind_port: int = Field(default=8765, ge=1024, le=65535)
    token_ttl_seconds: float = Field(default=900.0, gt=0, le=3600.0)
