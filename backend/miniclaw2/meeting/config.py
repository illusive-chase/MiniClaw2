"""Meeting session configuration (serializable, no secrets)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class VoiceConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: Literal["gemini_live", "openai_realtime", "mock"] = "gemini_live"
    model: str = ""
    language: Literal["zh", "en", "ja"] = "zh"


class ExecutionConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: Literal["claude", "openai", "gemini", "mock"] = "claude"
    model: str = ""  # empty: resolve through the project's model preset catalog


class ScreenShareConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    max_long_edge: int = Field(default=1024, ge=64, le=4096)
    dedup_hamming: int = Field(default=6, ge=0, le=64)
    refresh_seconds: float = Field(default=15.0, ge=1.0, le=600.0)


class MeetingConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    voice: VoiceConfig = Field(default_factory=VoiceConfig)
    execution: ExecutionConfig = Field(default_factory=ExecutionConfig)
    screen_share: ScreenShareConfig = Field(default_factory=ScreenShareConfig)
    barge_in_mode: Literal["immediate", "turn_aware", "off"] = "turn_aware"
    default_category: Literal["regular", "planning", "review"] = "regular"
    allow_voice_permission_approval: bool = False
    bind_host: str = "127.0.0.1"
    bind_port: int = Field(default=8765, ge=1024, le=65535)
    token_ttl_seconds: float = Field(default=900.0, gt=0, le=3600.0)
