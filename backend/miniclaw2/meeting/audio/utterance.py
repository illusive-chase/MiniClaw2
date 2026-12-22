"""What a push-to-talk recording asks for, before anything is transcribed.

Adapted from OpenSkydive's ``audio/utterance.py``:

- ``heard_speech(pcm, rate)`` is False for silence: a silent recording is
  never sent to a speech-to-text service.
- ``clean_transcript(text)`` drops non-speech tags speech-to-text writes for
  noise (``[BLANK_AUDIO]``, ``(coughing)``, ``♪`` ...).
- ``is_stop(text)`` is True when the whole utterance is a stop word
  ("stop", "停止", "止めて" ...): the meeting interrupts the running turn
  instead of starting a new one.
"""

from __future__ import annotations

import math
import re
import unicodedata
import array

SILENCE_DBFS = -55.0
_WINDOW_S = 0.03


def rms_dbfs(pcm: bytes) -> float:
    """RMS level of mono PCM16LE in dBFS; -inf for an empty buffer."""
    usable = pcm[: len(pcm) // 2 * 2]
    if not usable:
        return float("-inf")
    samples = array.array("h")
    samples.frombytes(usable)
    if not samples:
        return float("-inf")
    mean_sq = sum(sample * sample for sample in samples) / len(samples)
    if mean_sq <= 0:
        return float("-inf")
    return 20.0 * math.log10(math.sqrt(mean_sq) / 32768.0)


def prepare_for_stt(
    pcm: bytes,
    rate: int,
    *,
    target_dbfs: float = -20.0,
    min_seconds: float = 1.0,
) -> bytes:
    """Make a quiet or very short recording transcribable.

    Whisper-class models often return an empty transcript for quiet audio or
    for clips shorter than about a second. Quiet recordings are lifted toward
    ``target_dbfs`` (never clipping) and short ones are padded with silence.
    """
    usable = pcm[: len(pcm) // 2 * 2]
    if not usable:
        return usable
    samples = array.array("h")
    samples.frombytes(usable)
    level = rms_dbfs(usable)
    if level != float("-inf") and level < target_dbfs:
        peak = max(abs(sample) for sample in samples) or 1
        gain = min(
            10 ** ((target_dbfs - level) / 20.0),
            32767.0 * 0.98 / peak,
            10 ** (30.0 / 20.0),
        )
        if gain > 1.0:
            samples = array.array(
                "h",
                (
                    max(-32768, min(32767, int(round(sample * gain))))
                    for sample in samples
                ),
            )
    out = samples.tobytes()
    want = int(rate * 2 * min_seconds)
    if len(out) < want:
        out += b"\x00" * (want - len(out))
    return out


def heard_speech(pcm: bytes, rate: int) -> bool:
    step = max(2, int(rate * _WINDOW_S) * 2)
    return any(
        rms_dbfs(pcm[i:i + step]) > SILENCE_DBFS
        for i in range(0, len(pcm), step)
    )


_TAGS = re.compile(r"\[[^\]]*\]|\([^)]*\)|\*[^*]*\*|[♪♫]+")


def clean_transcript(text: str) -> str:
    """The spoken words only; "" when the transcript holds nothing but noise tags."""
    words = _TAGS.sub(" ", text or "")
    if not any(unicodedata.category(ch)[0] in "LN" for ch in words):
        return ""
    return " ".join(words.split())


def _norm(text: str) -> str:
    s = unicodedata.normalize("NFD", text.replace("’", "'").lower())
    s = "".join(
        " " if unicodedata.category(ch)[0] == "P" and ch not in "'-" else ch
        for ch in s
        if unicodedata.category(ch) != "Mn"
    )
    return " ".join(s.split()).strip(" '-")


_STOP_WORDS = {
    "stop",
    "stop it",
    "stop now",
    "stop that",
    "stop stop",
    "cancel",
    "cancel that",
    "cancel it",
    "abort",
    "halt",
    "never mind",
    "nevermind",
    "freeze",
    "arrête",
    "arrete",
    "arrêtez",
    "arretez",
    "stoppe",
    "annule",
    "annuler",
    "parar",
    "stopp",
    "abbrechen",
    "aufhören",
    "停",
    "停止",
    "停下",
    "取消",
    "止めて",
    "やめて",
    "ストップ",
    "止まれ",
    "멈춰",
    "그만",
    "정지",
    "стоп",
    "остановись",
    "хватит",
    "отмена",
}
_STOP_WORDS = {_norm(word) for word in _STOP_WORDS}
_POLITE = r"hey|ok|okay|please|please stop"
_LEAD = re.compile(rf"^(?:(?:{_POLITE})\s+)+")
_TRAIL = re.compile(rf"(?:\s+(?:{_POLITE}))+$")


def is_stop(text: str) -> bool:
    s = _norm(clean_transcript(text))
    s = _TRAIL.sub("", _LEAD.sub("", s)).strip()
    if s in _STOP_WORDS:
        return True
    parts = s.split()
    return len(parts) in (2, 3) and len(set(parts)) == 1 and parts[0] in _STOP_WORDS
