"""Speech layer: utterance helpers, pluggable STT/TTS specs and record log."""

from __future__ import annotations

import asyncio
import unittest

from miniclaw2.meeting.audio import (
    FakeSTT,
    LocalWhisper,
    MockTTS,
    OffTTS,
    OpenAITranscription,
    SpeechConfigError,
    build_stt,
    build_tts,
    clean_transcript,
    heard_speech,
    is_stop,
    prepare_for_stt,
    rms_dbfs,
    split_spec,
    voice_stays_local,
)
from miniclaw2.meeting.audio.stt import resample_pcm16
from miniclaw2.meeting.config import MeetingConfig, SpeechConfig
from miniclaw2.meeting.protocol import AUDIO_RATE
from miniclaw2.meeting.records import TranscriptLog


def tone(seconds: float = 0.1, rate: int = AUDIO_RATE, amplitude: int = 1000) -> bytes:
    sample = amplitude.to_bytes(2, "little", signed=True)
    return sample * int(rate * seconds)


class UtteranceTests(unittest.TestCase):
    def test_heard_speech_distinguishes_silence(self) -> None:
        silent = b"\x00\x00" * 4800
        self.assertFalse(heard_speech(silent, AUDIO_RATE))
        self.assertTrue(heard_speech(tone(0.1), AUDIO_RATE))
        self.assertEqual(rms_dbfs(b""), float("-inf"))

    def test_prepare_for_stt_lifts_quiet_audio_and_pads_short_clips(self) -> None:
        quiet = (100).to_bytes(2, "little", signed=True) * 2400  # 0.1 s
        prepared = prepare_for_stt(quiet, AUDIO_RATE)
        self.assertEqual(len(prepared), AUDIO_RATE * 2)
        self.assertGreater(rms_dbfs(prepared), rms_dbfs(quiet) + 10.0)
        # Loud audio is left at its level (no clipping introduced).
        loud = tone(0.1, amplitude=20000)
        lifted = prepare_for_stt(loud, AUDIO_RATE)
        self.assertEqual(len(lifted), AUDIO_RATE * 2)
        self.assertLessEqual(max(abs(int.from_bytes(lifted[i:i+2], "little", signed=True)) for i in range(0, len(lifted), 2)), 32767)
        self.assertEqual(prepare_for_stt(b"", AUDIO_RATE), b"")

    def test_clean_transcript_drops_noise_tags(self) -> None:
        self.assertEqual(clean_transcript("[BLANK_AUDIO]"), "")
        self.assertEqual(clean_transcript("(coughing) hello [noise]"), "hello")
        self.assertEqual(clean_transcript("♪"), "")

    def test_is_stop_matches_whole_utterances_only(self) -> None:
        self.assertTrue(is_stop("stop"))
        self.assertTrue(is_stop("停止"))
        self.assertTrue(is_stop("please stop"))
        self.assertFalse(is_stop("stop the timer"))
        self.assertFalse(is_stop("停止这个任务"))

    def test_resample_changes_length(self) -> None:
        pcm = tone(0.1, AUDIO_RATE)
        out = resample_pcm16(pcm, AUDIO_RATE, 16000)
        self.assertEqual(len(out), int(len(pcm) * 16000 / AUDIO_RATE) // 2 * 2)
        self.assertEqual(resample_pcm16(pcm, AUDIO_RATE, AUDIO_RATE), pcm)


class SttTests(unittest.TestCase):
    def test_split_spec_and_voice_locality(self) -> None:
        self.assertEqual(split_spec("whisper-local:large"), ("whisper-local", "large"))
        self.assertEqual(split_spec("openai:gpt-4o-mini-transcribe"),
                         ("openai", "gpt-4o-mini-transcribe"))
        self.assertTrue(voice_stays_local("whisper-local"))
        self.assertTrue(voice_stays_local("fake:你好"))
        self.assertFalse(voice_stays_local("openai:gpt-4o-mini-transcribe"))

    def test_fake_stt_records_calls(self) -> None:
        stt = build_stt("fake:你好世界")
        self.assertIsInstance(stt, FakeSTT)
        text = asyncio.run(stt.transcribe(b"\x01\x00" * 10, AUDIO_RATE))
        self.assertEqual(text, "你好世界")
        self.assertEqual(stt.calls, [(20, AUDIO_RATE)])

    def test_whisper_local_requires_loopback(self) -> None:
        with self.assertRaises(SpeechConfigError):
            LocalWhisper(base_url="http://example.com/v1")
        with self.assertRaises(SpeechConfigError):
            LocalWhisper(base_url="http://localhost:8178/v1")
        stt = build_stt(
            "whisper-local:whisper-1",
            language="zh",
            whisper_local_url="http://127.0.0.1:8178/v1",
        )
        self.assertIsInstance(stt, LocalWhisper)
        self.assertEqual(stt.form()["language"], "zh")
        self.assertEqual(stt.name, "whisper-local:whisper-1")

    def test_openai_stt_needs_key_at_transcribe_time(self) -> None:
        stt = OpenAITranscription(
            "gpt-4o-mini-transcribe", api_key=None, language="en"
        )
        self.assertEqual(stt.form(), {
            "model": "gpt-4o-mini-transcribe",
            "response_format": "json",
            "language": "en",
        })
        with self.assertRaises(RuntimeError):
            asyncio.run(stt.transcribe(b"\x00\x00", AUDIO_RATE))

    def test_unknown_stt_provider_rejected(self) -> None:
        with self.assertRaises(SpeechConfigError):
            build_stt("elevenlabs:foo")
        with self.assertRaises(SpeechConfigError):
            build_stt("openai:")


class TtsTests(unittest.TestCase):
    def test_off_and_mock_tts(self) -> None:
        off = build_tts("off")
        self.assertIsInstance(off, OffTTS)
        self.assertEqual(asyncio.run(off.synthesize("hi")), b"")
        mock = build_tts("mock")
        self.assertIsInstance(mock, MockTTS)
        pcm = asyncio.run(mock.synthesize("你好"))
        self.assertGreater(len(pcm), 0)
        self.assertEqual(len(pcm) % 2, 0)
        self.assertEqual(mock.spoken, ["你好"])

    def test_openai_tts_without_key_fails(self) -> None:
        tts = build_tts("openai:gpt-4o-mini-tts")
        import os
        from unittest import mock

        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": ""}, clear=False):
            fresh = build_tts("openai:gpt-4o-mini-tts")
            with self.assertRaises(SpeechConfigError):
                asyncio.run(fresh.synthesize("hello"))
        self.assertEqual(tts.name, "openai:gpt-4o-mini-tts")

    def test_unknown_tts_provider_rejected(self) -> None:
        with self.assertRaises(SpeechConfigError):
            build_tts("elevenlabs:voice")

    def test_default_speech_config(self) -> None:
        config = MeetingConfig()
        self.assertEqual(config.speech.stt, "whisper:small")
        self.assertEqual(config.speech.tts, "off")
        self.assertEqual(config.speech.audio_rate, 24000)
        self.assertEqual(config.language, "zh")
        with self.assertRaises(Exception):
            SpeechConfig.model_validate({"audio_rate": 1})


class RecordLogTests(unittest.TestCase):
    def test_upsert_partial_then_final_keeps_order(self) -> None:
        log = TranscriptLog()
        first = log.append(role="user", modality="text", text="hi", ts=1.0)
        partial = log.upsert(first.model_copy(update={"text": "hi!"}))
        self.assertEqual(len(log.list()), 1)
        agent = log.append(
            role="agent", modality="text", text="ok", ts=2.0, final=False
        )
        log.upsert(agent.model_copy(update={"final": True, "text": "ok!"}))
        snapshot = log.snapshot()
        self.assertEqual([item["role"] for item in snapshot], ["user", "agent"])
        self.assertEqual(snapshot[1]["text"], "ok!")
        self.assertEqual(snapshot[1]["modality"], "text")
        self.assertEqual(partial.record_id, first.record_id)


if __name__ == "__main__":
    unittest.main()
