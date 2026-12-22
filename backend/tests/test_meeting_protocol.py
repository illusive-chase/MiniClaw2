"""OpenSkydive-style wire protocol: envelopes, media frames, event schemas."""

from __future__ import annotations

import math
import unittest

from pydantic import ValidationError

from miniclaw2.meeting.protocol import (
    MEDIA_AUDIO_IN,
    MEDIA_HEADER,
    MEDIA_SCREEN_FRAME,
    MEDIA_VOICE_OUT,
    InputAudioEndMessage,
    InputTextAppendMessage,
    LiveTranscriptEvent,
    ProtocolError,
    decode_media,
    encode_envelope,
    encode_media,
    parse_client_envelope,
    parse_client_message,
    parse_server_event,
)


class MediaFrameTests(unittest.TestCase):
    def test_roundtrip_header_and_payload(self) -> None:
        frame = encode_media(MEDIA_AUDIO_IN, 12.5, 7, b"\x01\x02")
        self.assertEqual(len(frame), MEDIA_HEADER.size + 2)
        kind, ts, seq, payload = decode_media(frame)
        self.assertEqual(kind, MEDIA_AUDIO_IN)
        self.assertEqual(ts, 12.5)
        self.assertEqual(seq, 7)
        self.assertEqual(payload, b"\x01\x02")

    def test_voice_out_and_screen_frame_kinds(self) -> None:
        for kind in (MEDIA_SCREEN_FRAME, MEDIA_VOICE_OUT):
            kind2, _, _, payload = decode_media(
                encode_media(kind, 1.0, 1, b"abc")
            )
            self.assertEqual(kind2, kind)
            self.assertEqual(payload, b"abc")

    def test_bad_media_frames_are_rejected(self) -> None:
        with self.assertRaises(ProtocolError):
            decode_media(b"short")
        with self.assertRaises(ProtocolError):
            encode_media(9, 1.0, 1, b"")
        with self.assertRaises(ProtocolError):
            encode_media(MEDIA_AUDIO_IN, float("nan"), 1, b"")
        with self.assertRaises(ProtocolError):
            encode_media(MEDIA_AUDIO_IN, -1.0, 1, b"")
        with self.assertRaises(ProtocolError):
            decode_media(MEDIA_HEADER.pack(9, 1.0, 0) + b"x")
        with self.assertRaises(ProtocolError):
            decode_media(MEDIA_HEADER.pack(MEDIA_AUDIO_IN, math.inf, 0))


class ClientEnvelopeTests(unittest.TestCase):
    def test_text_and_audio_input_parse(self) -> None:
        msg = parse_client_envelope(
            '{"type":"input.text.append","data":{"text":"你好","role":"agent"}}'
        )
        self.assertIsInstance(msg, InputTextAppendMessage)
        self.assertEqual(msg.text, "你好")
        self.assertEqual(msg.role, "agent")
        audio = parse_client_envelope(
            '{"type":"input.audio.end","data":{"role":"user"}}'
        )
        self.assertIsInstance(audio, InputAudioEndMessage)

    def test_unknown_fields_and_types_rejected(self) -> None:
        with self.assertRaises(ProtocolError):
            parse_client_envelope(
                '{"type":"input.text.append","data":{"text":"x","bogus":1}}'
            )
        with self.assertRaises(ProtocolError):
            parse_client_envelope('{"type":"nope","data":{}}')
        with self.assertRaises(ProtocolError):
            parse_client_envelope("not json")
        with self.assertRaises(ProtocolError):
            parse_client_envelope('{"type":"session.create","data":[]}')
        with self.assertRaises(ValidationError):
            parse_client_message({"type": "input.text.append", "role": "robot"})


class ServerEventTests(unittest.TestCase):
    def test_parse_server_event_validates_fields(self) -> None:
        event = parse_server_event({
            "type": "live.transcript",
            "record_id": "r1",
            "role": "user",
            "modality": "voice",
            "text": "你好",
            "final": True,
            "ts": 1.0,
            "language": "zh",
        })
        self.assertIsInstance(event, LiveTranscriptEvent)
        self.assertEqual(event.modality, "voice")
        with self.assertRaises(ValidationError):
            parse_server_event({
                "type": "live.transcript",
                "record_id": "r1",
                "role": "user",
                "modality": "video",
                "text": "x",
            })
        with self.assertRaises(ValidationError):
            parse_server_event({"type": "live.transcript", "bogus": 1})

    def test_encode_envelope_shape(self) -> None:
        envelope = encode_envelope(
            LiveTranscriptEvent(
                record_id="r1",
                role="agent",
                modality="text",
                text="hi",
                final=False,
                ts=2.0,
                language="en",
            ),
            session="s_m1",
            event_id="evt_1",
            ts=3.0,
        )
        self.assertEqual(envelope["type"], "live.transcript")
        self.assertEqual(envelope["id"], "evt_1")
        self.assertEqual(envelope["session"], "s_m1")
        self.assertEqual(envelope["ts"], 3.0)
        self.assertNotIn("type", envelope["data"])
        self.assertEqual(envelope["data"]["modality"], "text")


if __name__ == "__main__":
    unittest.main()
