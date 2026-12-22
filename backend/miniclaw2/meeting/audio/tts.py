"""Pluggable text-to-speech for the meeting session.

The OpenSkydive app speaks ``say`` events with the client's on-device voice,
so ``tts="off"`` (the default) is a first-class engine: the server emits the
text and the client voices it. When the user wants server-side voice audio,
``tts="openai:<model>"`` synthesizes PCM16 24 kHz mono that the server sends
as binary ``voice_out`` frames. ``tts="mock"`` is the offline test double.
"""

from __future__ import annotations

import os
from typing import Protocol

from .stt import SpeechConfigError, split_spec

DEFAULT_OPENAI_TTS_MODEL = "gpt-4o-mini-tts"
DEFAULT_OPENAI_URL = "https://api.openai.com/v1"


class TTS(Protocol):
    name: str

    async def synthesize(self, text: str, language: str = "zh") -> bytes: ...


class OffTTS:
    """No server-side audio: clients speak the ``say`` event themselves."""

    name = "off"

    async def synthesize(self, text: str, language: str = "zh") -> bytes:
        return b""


class MockTTS:
    """Offline test double: returns deterministic PCM16 24 kHz mono."""

    name = "mock"

    def __init__(self, pcm: bytes | None = None, *, bytes_per_char: int = 240) -> None:
        self.spoken: list[str] = []
        self._pcm = pcm
        self._bytes_per_char = bytes_per_char

    async def synthesize(self, text: str, language: str = "zh") -> bytes:
        self.spoken.append(text)
        if self._pcm is not None:
            return self._pcm
        # A short quiet tone-like buffer, whole samples, shifted by text so
        # tests can tell replies apart.
        count = max(1, len(text)) * self._bytes_per_char
        return b"\x01\x00" * (count // 2)


class OpenAITTS:
    """OpenAI ``/v1/audio/speech`` with ``response_format=pcm`` (24 kHz mono)."""

    def __init__(
        self,
        model: str = DEFAULT_OPENAI_TTS_MODEL,
        *,
        voice: str = "alloy",
        api_key: str | None = None,
        base_url: str | None = None,
    ) -> None:
        self.model = model or DEFAULT_OPENAI_TTS_MODEL
        self.voice = voice or "alloy"
        self.name = f"openai:{self.model}"
        self._key = api_key
        self.base_url = (base_url or os.environ.get("OPENAI_BASE_URL", DEFAULT_OPENAI_URL)).rstrip("/")

    async def synthesize(self, text: str, language: str = "zh") -> bytes:
        del language
        text = (text or "").strip()
        if not text:
            return b""
        if not self._key:
            raise SpeechConfigError(f"no API key for TTS {self.name}")
        try:
            import httpx
        except ImportError as exc:  # pragma: no cover - optional extra
            raise SpeechConfigError(
                "httpx is required for text-to-speech; install the meeting extra"
            ) from exc
        async with httpx.AsyncClient(timeout=httpx.Timeout(20.0)) as client:
            response = await client.post(
                f"{self.base_url}/audio/speech",
                headers={"authorization": f"Bearer {self._key}"},
                json={
                    "model": self.model,
                    "input": text[:4000],
                    "voice": self.voice,
                    "response_format": "pcm",
                },
            )
        if response.status_code >= 400:
            raise RuntimeError(f"TTS HTTP {response.status_code}")
        return response.content


def build_tts(
    spec: str,
    *,
    voice: str = "alloy",
    model: str = DEFAULT_OPENAI_TTS_MODEL,
) -> TTS:
    vendor, spec_model = split_spec(spec)
    if vendor in {"off", "none", ""}:
        return OffTTS()
    if vendor == "mock":
        return MockTTS()
    if vendor == "openai":
        return OpenAITTS(
            spec_model or model,
            voice=voice,
            api_key=os.environ.get("OPENAI_API_KEY"),
        )
    raise SpeechConfigError(f"unknown TTS provider: {spec!r}")
