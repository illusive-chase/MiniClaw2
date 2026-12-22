"""Pluggable speech-to-text, following OpenSkydive's spec strings.

Specs:

- ``whisper-local`` / ``whisper-local:<model>``: Whisper server on loopback
  (default ``http://127.0.0.1:8178/v1``); audio never leaves the machine.
- ``openai:<model>``: OpenAI ``/v1/audio/transcriptions``.
- ``parakeet:v3``, ``canary:180m-flash``, ``whisper:small``,
  ``whisper:turbo``: an on-device ONNX model from
  :mod:`miniclaw2.meeting.audio.local_speech` (Freefall's catalog).
- ``fake:<text>``: offline test double that returns fixed text.
- ``mock``: synonym for an empty fake (useful in offline tests).

``httpx`` is imported lazily so importing the meeting package never requires
the optional speech client.
"""

from __future__ import annotations

import io
import ipaddress
import os
import wave
from typing import Protocol

from . import local_speech

RATE_WHISPER = 16000
DEFAULT_WHISPER_MODEL = "whisper-1"
DEFAULT_LOCAL_URL = "http://127.0.0.1:8178/v1"
DEFAULT_OPENAI_URL = "https://api.openai.com/v1"


class SpeechConfigError(RuntimeError):
    """The configured STT/TTS spec cannot be constructed."""


class MissingSTTKey(RuntimeError):
    """The configured speech-to-text vendor has no key."""

    def __init__(self, name: str) -> None:
        super().__init__(f"no API key for STT {name}")
        self.name = name


def split_spec(spec: str) -> tuple[str, str]:
    vendor, _, model = (spec or "").strip().partition(":")
    return vendor.strip().lower(), model.strip()


def _normalize_language(language: str) -> str:
    raw = (language or "").strip().lower().replace("_", "-")
    if raw in {"", "auto", "detect"}:
        return ""
    return raw.split("-", 1)[0]


def pcm_to_wav(pcm: bytes, rate: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(rate)
        writer.writeframes(pcm)
    return buf.getvalue()


def resample_pcm16(pcm: bytes, src: int, dst: int) -> bytes:
    """Linear resample of mono PCM16LE. Cheap and good enough for speech."""
    if src <= 0 or dst <= 0:
        raise ValueError("sample rates must be positive")
    pcm = pcm[: len(pcm) // 2 * 2]
    if src == dst or not pcm:
        return pcm
    import array

    samples = array.array("h")
    samples.frombytes(pcm)
    n = len(samples)
    m = max(1, int(n * dst / src))
    out = array.array("h", bytes(2 * m))
    ratio = src / dst
    for i in range(m):
        x = i * ratio
        j = int(x)
        f = x - j
        s0 = samples[j] if j < n else samples[-1]
        s1 = samples[j + 1] if j + 1 < n else s0
        out[i] = int(s0 + (s1 - s0) * f)
    return out.tobytes()


def loopback_url(url: str) -> str:
    """Return the URL only when it points at literal loopback (127.0.0.0/8 / ::1)."""
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(url)
        host = parts.hostname
        _ = parts.port
    except ValueError as exc:
        raise SpeechConfigError(f"bad local speech-to-text URL {url!r}") from exc
    if parts.scheme not in {"http", "https"} or not host:
        raise SpeechConfigError(
            f"local speech-to-text URL must be http://127.0.0.1:PORT/v1, got {url!r}"
        )
    try:
        ok = ipaddress.ip_address(host).is_loopback
    except ValueError:
        ok = False
    if not ok:
        raise SpeechConfigError(
            "local speech-to-text must listen on 127.0.0.1 (this machine only), "
            f"got host {host!r}"
        )
    if parts.username is not None or parts.password is not None:
        raise SpeechConfigError("local speech-to-text URL must not carry credentials")
    return url.rstrip("/")


class STT(Protocol):
    name: str

    async def transcribe(self, pcm: bytes, rate: int) -> str: ...


class FakeSTT:
    """Offline test double: returns fixed text and counts calls."""

    def __init__(self, text: str = "") -> None:
        self.text = text
        self.name = "fake"
        self.calls: list[tuple[int, int]] = []

    async def transcribe(self, pcm: bytes, rate: int) -> str:
        self.calls.append((len(pcm), rate))
        return self.text


class OpenAITranscription:
    """OpenAI-compatible ``/audio/transcriptions`` client."""

    def __init__(
        self,
        model: str,
        *,
        api_key: str | None,
        base_url: str = DEFAULT_OPENAI_URL,
        language: str = "",
        vendor: str = "openai",
        trust_env: bool = True,
        follow_redirects: bool = True,
    ) -> None:
        self.model = model
        self.vendor = vendor
        self.name = f"{vendor}:{model}"
        self._key = api_key
        self.base_url = base_url.rstrip("/")
        self.language = _normalize_language(language)
        self._trust_env = trust_env
        self._follow_redirects = follow_redirects

    def form(self) -> dict[str, str]:
        data = {"model": self.model, "response_format": "json"}
        if self.language:
            data["language"] = self.language
        return data

    async def transcribe(self, pcm: bytes, rate: int) -> str:
        if self.vendor != "openai-compatible" and not self._key:
            raise MissingSTTKey(self.name)
        try:
            import httpx
        except ImportError as exc:  # pragma: no cover - optional extra
            raise SpeechConfigError(
                "httpx is required for speech-to-text; install the meeting extra"
            ) from exc
        headers = {"authorization": f"Bearer {self._key}"} if self._key else {}
        async with httpx.AsyncClient(
            trust_env=self._trust_env,
            follow_redirects=self._follow_redirects,
            timeout=httpx.Timeout(30.0),
        ) as client:
            response = await client.post(
                f"{self.base_url}/audio/transcriptions",
                headers=headers,
                data=self.form(),
                files={"file": ("audio.wav", pcm_to_wav(pcm, rate), "audio/wav")},
            )
        if response.status_code >= 400:
            raise RuntimeError(f"STT HTTP {response.status_code}")
        return str((response.json() or {}).get("text") or "").strip()


class LocalWhisper(OpenAITranscription):
    """Whisper server bound to loopback: no key, no proxy, no redirects."""

    def __init__(
        self,
        model: str = "",
        *,
        base_url: str = DEFAULT_LOCAL_URL,
        language: str = "",
    ) -> None:
        super().__init__(
            model or DEFAULT_WHISPER_MODEL,
            api_key=None,
            base_url=loopback_url(base_url),
            language=language,
            vendor="whisper-local",
            trust_env=False,
            follow_redirects=False,
        )

    async def transcribe(self, pcm: bytes, rate: int) -> str:
        try:
            import httpx  # noqa: F401
        except ImportError as exc:  # pragma: no cover - optional extra
            raise SpeechConfigError(
                "httpx is required for speech-to-text; install the meeting extra"
            ) from exc
        resampled = resample_pcm16(pcm, rate, RATE_WHISPER)
        text = await super().transcribe(resampled, RATE_WHISPER)
        return text


class LocalSpeechSTT:
    """On-device ONNX speech model (see ``audio/local_speech.py``)."""

    def __init__(self, spec: str, *, language: str = "") -> None:
        self.spec = spec
        self.name = spec
        self.language = language
        self._inner = local_speech.LocalTranscription(
            spec, language_hint=_normalize_language(language)
        )

    async def transcribe(self, pcm: bytes, rate: int) -> str:
        return await self._inner.transcribe(pcm, rate)

    async def warm(self) -> None:
        await self._inner.warm()


def voice_stays_local(spec: str) -> bool:
    """True when transcription runs on this machine (no cloud audio)."""
    if local_speech.is_local(spec):
        return True
    vendor, _ = split_spec(spec)
    return vendor in {"whisper-local", "fake", "mock"}


def build_stt(
    spec: str,
    *,
    language: str = "",
    whisper_local_url: str = DEFAULT_LOCAL_URL,
) -> STT:
    if local_speech.is_local(spec):
        return LocalSpeechSTT(spec, language=language)
    vendor, model = split_spec(spec)
    if vendor in {"fake", "mock"}:
        return FakeSTT(model)
    if vendor == "whisper-local":
        return LocalWhisper(
            model,
            base_url=whisper_local_url,
            language=language,
        )
    if vendor == "openai":
        if not model:
            raise SpeechConfigError("openai STT needs a model, e.g. openai:gpt-4o-mini-transcribe")
        return OpenAITranscription(
            model,
            api_key=os.environ.get("OPENAI_API_KEY"),
            base_url=os.environ.get("OPENAI_BASE_URL", DEFAULT_OPENAI_URL),
            language=language,
        )
    if vendor == "openai-compatible":
        if not model:
            raise SpeechConfigError("openai-compatible STT needs a model")
        return OpenAITranscription(
            model,
            api_key=os.environ.get("OPENAI_COMPATIBLE_API_KEY"),
            base_url=os.environ.get("OPENAI_COMPATIBLE_BASE_URL", DEFAULT_LOCAL_URL),
            language=language,
            vendor="openai-compatible",
        )
    raise SpeechConfigError(f"unknown STT provider: {spec!r}")
