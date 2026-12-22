"""Speech I/O for the meeting session, modelled on OpenSkydive's audio layer.

- :mod:`.utterance` holds the pure helpers shared by push-to-talk and tests.
- :mod:`.stt` builds a pluggable speech-to-text engine from a spec.
- :mod:`.tts` builds a pluggable text-to-speech engine from a spec.
"""

from __future__ import annotations

from . import local_speech
from .stt import (
    STT,
    FakeSTT,
    LocalSpeechSTT,
    LocalWhisper,
    MissingSTTKey,
    OpenAITranscription,
    SpeechConfigError,
    build_stt,
    split_spec,
    voice_stays_local,
)
from .tts import OffTTS, OpenAITTS, TTS, MockTTS, build_tts
from .utterance import (
    clean_transcript,
    heard_speech,
    is_stop,
    prepare_for_stt,
    rms_dbfs,
)

__all__ = [
    "FakeSTT",
    "LocalSpeechSTT",
    "LocalWhisper",
    "MissingSTTKey",
    "MockTTS",
    "OffTTS",
    "OpenAITTS",
    "OpenAITranscription",
    "STT",
    "SpeechConfigError",
    "TTS",
    "build_stt",
    "build_tts",
    "clean_transcript",
    "heard_speech",
    "is_stop",
    "local_speech",
    "prepare_for_stt",
    "rms_dbfs",
    "split_spec",
    "voice_stays_local",
]
