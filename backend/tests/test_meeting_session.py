"""Meeting session: dual-modality input, real-time records, tool events."""

from __future__ import annotations

import asyncio
import json
import time
import unittest
from unittest import mock

from miniclaw2.meeting.adapters.memory import MemoryPort
from miniclaw2.meeting.audio import FakeSTT, MockTTS, OffTTS, rms_dbfs
from miniclaw2.meeting.audio import local_speech
from miniclaw2.meeting.brain.agent import AgentChunk, FakeAgentBackend
from miniclaw2.meeting.config import MeetingConfig
from miniclaw2.meeting.protocol import (
    MEDIA_AUDIO_IN,
    MEDIA_VOICE_OUT,
    decode_media,
    encode_media,
)
from miniclaw2.meeting.session import MeetingConnection

AUDIO_RATE = 24000


def pcm_tone(seconds: float = 0.1, amplitude: int = 1000) -> bytes:
    sample = amplitude.to_bytes(2, "little", signed=True)
    return sample * int(AUDIO_RATE * seconds)


def run(coro):
    return asyncio.run(coro)


class Collector:
    def __init__(self) -> None:
        self.events: list[dict] = []
        self.media: list[bytes] = []

    async def send_event(self, event: dict) -> None:
        self.events.append(event)

    async def send_media(self, frame: bytes) -> None:
        self.media.append(frame)

    def types(self) -> list[str]:
        return [event["type"] for event in self.events]

    def of_type(self, kind: str) -> list[dict]:
        return [event for event in self.events if event["type"] == kind]


def make_connection(
    *,
    backend: FakeAgentBackend | None = None,
    stt: FakeSTT | None = None,
    tts: object | None = None,
    config: MeetingConfig | None = None,
) -> tuple[MeetingConnection, Collector]:
    port = MemoryPort()
    port.add_project("p1")
    port.add_lane("p1", "planspaces.demo.work", title="Work")
    port.add_lane("p1", "planspaces.demo.auto", title="Auto", mode="auto")
    collector = Collector()
    conn = MeetingConnection(
        session_id="s_m1",
        meeting_id="m1",
        project_id="p1",
        config=config or MeetingConfig(speech={"stt": "fake:你好", "tts": "mock"}),
        port=port,
        backend=backend or FakeAgentBackend(script=["好的。"]),
        stt=stt or FakeSTT("你好"),
        tts=tts or MockTTS(),
        send_event=collector.send_event,
        send_media=collector.send_media,
    )
    return conn, collector


async def create_session(conn: MeetingConnection) -> None:
    await conn.handle_text_frame(json.dumps({
        "type": "session.create",
        "data": {"client": "test-client", "capabilities": ["voice.out"]},
    }))


async def send_text(conn: MeetingConnection, text: str, role: str = "user") -> None:
    await conn.handle_text_frame(json.dumps({
        "type": "input.text.append",
        "data": {"text": text, "role": role},
    }))


async def send_audio(conn: MeetingConnection, pcm: bytes, role: str = "user") -> None:
    await conn.handle_binary(encode_media(MEDIA_AUDIO_IN, time.time(), 1, pcm))
    await conn.handle_text_frame(json.dumps({
        "type": "input.audio.end",
        "data": {"role": role},
    }))


class SessionCreateTests(unittest.TestCase):
    def test_session_create_emits_session_created_and_live_state(self) -> None:
        conn, collector = make_connection()

        async def scenario() -> None:
            await create_session(conn)
            self.assertEqual(collector.types()[:2], ["session.created", "live.state"])
            created = collector.of_type("session.created")[0]
            self.assertEqual(created["data"]["session"], "s_m1")
            self.assertEqual(created["data"]["meeting_id"], "m1")
            # fake STT stays local like whisper-local
            self.assertTrue(created["data"]["voice_local"])
            self.assertTrue(collector.of_type("live.state")[0]["data"]["on"])
            self.assertIn("evt_", created["id"])
            self.assertEqual(created["session"], "s_m1")

        run(scenario())

    def test_first_event_must_be_session_create(self) -> None:
        conn, collector = make_connection()

        async def scenario() -> None:
            await send_text(conn, "hi")
            errors = collector.of_type("error")
            self.assertEqual(len(errors), 1)
            self.assertEqual(errors[0]["data"]["code"], "bad_event")

        run(scenario())


class TextModalityTests(unittest.TestCase):
    def test_text_input_records_realtime_and_streams_agent_reply(self) -> None:
        backend = FakeAgentBackend(script=["你好，有什么可以帮你？"], chunk_size=2)
        conn, collector = make_connection(backend=backend, tts=MockTTS())

        async def scenario() -> open:
            await create_session(conn)
            await send_text(conn, "你好")
            await conn.wait_idle()
            types = collector.types()
            transcripts = collector.of_type("live.transcript")
            user = [t for t in transcripts if t["data"]["role"] == "user"]
            self.assertEqual(len(user), 1)
            self.assertEqual(user[0]["data"]["modality"], "text")
            self.assertEqual(user[0]["data"]["text"], "你好")
            self.assertTrue(user[0]["data"]["final"])
            agent_events = [
                t for t in transcripts if t["data"]["role"] == "agent"
            ]
            self.assertTrue(any(not t["data"]["final"] for t in agent_events))
            finals = [t for t in agent_events if t["data"]["final"]]
            self.assertEqual(len(finals), 1)
            self.assertEqual(finals[0]["data"]["text"], "你好，有什么可以帮你？")
            self.assertEqual(finals[0]["data"]["modality"], "text")
            # One record id spans partial and final agent events.
            self.assertEqual(
                {t["data"]["record_id"] for t in agent_events},
                {finals[0]["data"]["record_id"]},
            )
            # Server TTS produced audio, so the reply has a single playback
            # path (voice_out) and no `say` asks the client to speak it too.
            self.assertEqual(collector.of_type("say"), [])
            records = conn.records.list()
            self.assertEqual([r.role for r in records], ["user", "agent"])
            self.assertEqual(records[1].text, "你好，有什么可以帮你？")
            self.assertIn("live.activity", types)
            activity = collector.of_type("live.activity")
            self.assertEqual(activity[0]["data"]["who"], "agent")
            self.assertTrue(activity[0]["data"]["active"])
            self.assertFalse(activity[-1]["data"]["active"])
            # Mock TTS synthesized the reply and streamed it as voice_out frames.
            self.assertEqual(len(collector.media), 1)
            kind, _, _, payload = decode_media(collector.media[0])
            self.assertEqual(kind, MEDIA_VOICE_OUT)
            self.assertTrue(payload)
            return records

        run(scenario())

    def test_empty_text_is_rejected(self) -> None:
        conn, collector = make_connection()

        async def scenario() -> None:
            await create_session(conn)
            await send_text(conn, "   ")
            errors = collector.of_type("error")
            self.assertEqual(errors[-1]["data"]["code"], "input")

        run(scenario())

    def test_off_tts_sends_no_voice_frames(self) -> None:
        conn, collector = make_connection(tts=OffTTS())

        async def scenario() -> None:
            await create_session(conn)
            await send_text(conn, "你好")
            await conn.wait_idle()
            self.assertEqual(collector.of_type("say")[0]["data"]["text"], "好的。")
            self.assertEqual(collector.media, [])

        run(scenario())


    def test_failed_server_tts_falls_back_to_client_say(self) -> None:
        class BrokenTTS:
            name = "broken"

            async def synthesize(self, text: str, language: str = "zh") -> bytes:
                raise RuntimeError("tts down")

        conn, collector = make_connection(tts=BrokenTTS())

        async def scenario() -> None:
            await create_session(conn)
            await send_text(conn, "你好")
            await conn.wait_idle()
            self.assertEqual(collector.media, [])
            self.assertEqual(collector.of_type("say")[0]["data"]["text"], "好的。")
            self.assertIn("tts", [e["data"]["code"] for e in collector.of_type("error")])

        run(scenario())


class VoiceModalityTests(unittest.TestCase):
    def test_voice_input_transcribes_records_and_replies(self) -> None:
        stt = FakeSTT("帮我建个任务")
        backend = FakeAgentBackend(script=["收到。"])
        conn, collector = make_connection(
            backend=backend, stt=stt, tts=OffTTS()
        )

        async def scenario() -> None:
            await create_session(conn)
            await send_audio(conn, pcm_tone(0.1))
            await conn.wait_idle()
            # Quiet/short audio is normalized and padded to at least 1 s
            # before it reaches the speech model.
            self.assertEqual(len(stt.calls), 1)
            self.assertEqual(stt.calls[0][1], AUDIO_RATE)
            self.assertGreaterEqual(stt.calls[0][0], AUDIO_RATE * 2)
            transcripts = collector.of_type("live.transcript")
            user = [t for t in transcripts if t["data"]["role"] == "user"]
            # The recording is announced first, then filled in with text.
            self.assertEqual(len(user), 2)
            self.assertEqual(user[0]["data"]["record_id"], user[1]["data"]["record_id"])
            self.assertEqual(user[0]["data"]["status"], "transcribing")
            self.assertEqual(user[0]["data"]["text"], "")
            self.assertFalse(user[0]["data"]["final"])
            self.assertEqual(user[1]["data"]["modality"], "voice")
            self.assertEqual(user[1]["data"]["text"], "帮我建个任务")
            self.assertEqual(user[1]["data"]["status"], "done")
            self.assertTrue(user[1]["data"]["final"])
            self.assertEqual(user[1]["data"]["duration_ms"], 100)
            self.assertEqual(backend.calls[0]["prompt"].rsplit("User: ", 1)[-1],
                             "帮我建个任务")
            records = conn.records.list()
            self.assertEqual(records[0].modality, "voice")
            self.assertEqual(records[0].status, "done")
            self.assertEqual(records[1].text, "收到。")

        run(scenario())

    def test_silent_audio_is_not_sent_to_stt(self) -> None:
        stt = FakeSTT("never")
        conn, collector = make_connection(stt=stt)

        async def scenario() -> None:
            await create_session(conn)
            await send_audio(conn, b"\x00\x00" * 4800)
            await conn.wait_idle()
            self.assertEqual(stt.calls, [])
            errors = collector.of_type("error")
            self.assertEqual(errors[-1]["data"]["code"], "audio")
            self.assertIn("没有检测到语音", errors[-1]["data"]["message"])
            # The failed recording stays in the record log with its reason.
            records = conn.records.list()
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0].modality, "voice")
            self.assertEqual(records[0].status, "error")
            self.assertIn("没有检测到语音", records[0].error)
            self.assertTrue(records[0].final)

        run(scenario())

    def test_utterance_id_is_echoed_on_transcript_and_error(self) -> None:
        stt = FakeSTT("帮我建个任务")
        conn, collector = make_connection(stt=stt)

        async def scenario() -> None:
            await create_session(conn)
            await conn.handle_binary(encode_media(
                MEDIA_AUDIO_IN, time.time(), 1, pcm_tone(0.1)
            ))
            await conn.handle_text_frame(json.dumps({
                "type": "input.audio.end",
                "data": {"role": "user", "utterance_id": "u_1"},
            }))
            await conn.wait_idle()
            user = [
                event for event in collector.of_type("live.transcript")
                if event["data"]["role"] == "user"
            ]
            self.assertEqual(user[-1]["data"]["utterance_id"], "u_1")

            await conn.handle_binary(encode_media(
                MEDIA_AUDIO_IN, time.time(), 2, b"\x00\x00" * 4800
            ))
            await conn.handle_text_frame(json.dumps({
                "type": "input.audio.end",
                "data": {"role": "user", "utterance_id": "u_2"},
            }))
            await conn.wait_idle()
            errors = collector.of_type("error")
            self.assertEqual(errors[-1]["data"]["utterance_id"], "u_2")

        run(scenario())

    def test_second_recording_is_queued_not_dropped(self) -> None:
        gate = asyncio.Event()

        class SlowSTT:
            name = "slow"

            def __init__(self) -> None:
                self.calls = 0

            async def transcribe(self, pcm: bytes, rate: int) -> str:
                self.calls += 1
                if self.calls == 1:
                    await gate.wait()
                return f"第{self.calls}句"

        stt = SlowSTT()
        backend = FakeAgentBackend(script=["收到。", "好的。"])
        conn, collector = make_connection(backend=backend, stt=stt, tts=OffTTS())

        async def scenario() -> None:
            await create_session(conn)
            await conn.handle_binary(encode_media(
                MEDIA_AUDIO_IN, time.time(), 1, pcm_tone(0.1)
            ))
            await conn.handle_text_frame(json.dumps({
                "type": "input.audio.end",
                "data": {"role": "user", "utterance_id": "u_1"},
            }))
            await conn.handle_binary(encode_media(
                MEDIA_AUDIO_IN, time.time(), 2, pcm_tone(0.1)
            ))
            await conn.handle_text_frame(json.dumps({
                "type": "input.audio.end",
                "data": {"role": "user", "utterance_id": "u_2"},
            }))
            gate.set()
            await conn.wait_idle()
            self.assertEqual(stt.calls, 2)
            self.assertEqual(collector.of_type("error"), [])
            voices = [
                event["data"] for event in collector.of_type("live.transcript")
                if event["data"]["role"] == "user"
                and event["data"]["modality"] == "voice"
                and event["data"]["status"] == "done"
            ]
            self.assertEqual(
                [(item["utterance_id"], item["text"]) for item in voices],
                [("u_1", "第1句"), ("u_2", "第2句")],
            )

        run(scenario())

    def test_quiet_audio_is_lifted_before_stt(self) -> None:
        quiet = (100).to_bytes(2, "little", signed=True) * (AUDIO_RATE // 5)
        seen: list[bytes] = []

        class RecordingSTT:
            name = "recording"

            async def transcribe(self, pcm: bytes, rate: int) -> str:
                seen.append(pcm)
                return "听清了"

        conn, collector = make_connection(stt=RecordingSTT())

        async def scenario() -> None:
            await create_session(conn)
            await send_audio(conn, quiet)
            await conn.wait_idle()
            self.assertEqual(len(seen), 1)
            self.assertGreater(rms_dbfs(seen[0]), rms_dbfs(quiet) + 10.0)
            self.assertGreaterEqual(len(seen[0]), AUDIO_RATE * 2)
            user = [
                event for event in collector.of_type("live.transcript")
                if event["data"]["role"] == "user"
            ]
            self.assertEqual(user[-1]["data"]["text"], "听清了")

        run(scenario())

    def test_too_short_recording_reports_without_stt(self) -> None:
        stt = FakeSTT("never")
        conn, collector = make_connection(stt=stt)

        async def scenario() -> None:
            await create_session(conn)
            await send_audio(conn, pcm_tone(0.02))
            await conn.wait_idle()
            self.assertEqual(stt.calls, [])
            errors = collector.of_type("error")
            self.assertEqual(errors[-1]["data"]["code"], "audio")
            self.assertIn("录音太短", errors[-1]["data"]["message"])

        run(scenario())

    def test_audio_end_without_audio_is_an_error(self) -> None:
        conn, collector = make_connection()

        async def scenario() -> None:
            await create_session(conn)
            await conn.handle_text_frame(json.dumps({
                "type": "input.audio.end", "data": {},
            }))
            errors = collector.of_type("error")
            self.assertEqual(errors[-1]["data"]["code"], "audio")

        run(scenario())

    def test_audio_overflow_drops_recording_and_reports(self) -> None:
        config = MeetingConfig(speech={
            "stt": "fake:你好",
            "tts": "off",
            "max_talk_seconds": 0.1,
        })
        stt = FakeSTT("never")
        conn, collector = make_connection(stt=stt, config=config)

        async def scenario() -> None:
            await create_session(conn)
            # 0.1 s at 24 kHz PCM16 is 4800 bytes; send more than that.
            await conn.handle_binary(encode_media(
                MEDIA_AUDIO_IN, time.time(), 1, pcm_tone(0.2)
            ))
            await conn.handle_text_frame(json.dumps({
                "type": "input.audio.end", "data": {},
            }))
            await conn.wait_idle()
            errors = collector.of_type("error")
            self.assertEqual(errors[-1]["data"]["code"], "audio")
            self.assertIn("录音超过", errors[-1]["data"]["message"])
            self.assertEqual(stt.calls, [])

        run(scenario())

    def test_odd_pcm_length_is_rejected(self) -> None:
        conn, collector = make_connection()

        async def scenario() -> None:
            await create_session(conn)
            await conn.handle_binary(encode_media(
                MEDIA_AUDIO_IN, time.time(), 1, b"\x01\x02\x03"
            ))
            errors = collector.of_type("error")
            self.assertEqual(errors[-1]["data"]["code"], "media")

        run(scenario())


class SymmetricRoleTests(unittest.TestCase):
    def test_agent_role_text_input_is_recorded_without_a_turn(self) -> None:
        backend = FakeAgentBackend()
        conn, collector = make_connection(backend=backend)

        async def scenario() -> None:
            await create_session(conn)
            await send_text(conn, "这是 agent 的文本记录", role="agent")
            await conn.wait_idle()
            self.assertEqual(backend.calls, [])
            records = conn.records.list()
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0].role, "agent")
            self.assertEqual(records[0].modality, "text")
            transcripts = collector.of_type("live.transcript")
            self.assertEqual(transcripts[-1]["data"]["role"], "agent")
            self.assertEqual(transcripts[-1]["data"]["modality"], "text")

        run(scenario())

    def test_agent_role_voice_input_is_transcribed_and_recorded(self) -> None:
        stt = FakeSTT("agent 说了一句")
        backend = FakeAgentBackend()
        conn, collector = make_connection(backend=backend, stt=stt)

        async def scenario() -> None:
            await create_session(conn)
            await send_audio(conn, pcm_tone(0.1), role="agent")
            await conn.wait_idle()
            self.assertEqual(backend.calls, [])
            records = conn.records.list()
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0].role, "agent")
            self.assertEqual(records[0].modality, "voice")
            self.assertEqual(records[0].text, "agent 说了一句")

        run(scenario())


class ToolEventTests(unittest.TestCase):
    def test_create_draft_emits_realtime_draft_event(self) -> None:
        backend = FakeAgentBackend(script=[
            '好的。\n@@tool {"name": "create_draft", "arguments": {"prompt_draft": "do x"}}\n',
            "已经放到画布上了。\n",
        ])
        conn, collector = make_connection(backend=backend, tts=OffTTS())

        async def scenario() -> None:
            await create_session(conn)
            await conn.handle_text_frame(json.dumps({
                "type": "lane.focus",
                "data": {"lane_id": "planspaces.demo.work"},
            }))
            await send_text(conn, "建个草稿")
            await conn.wait_idle()
            drafts = collector.of_type("draft.created")
            self.assertEqual(len(drafts), 1)
            data = drafts[0]["data"]
            self.assertTrue(data["node_id"])
            self.assertEqual(data["prompt_excerpt"], "do x")

        run(scenario())


class ControlAndConfigTests(unittest.TestCase):
    def test_lane_focus_binds_context_and_emits_lane_context(self) -> None:
        conn, collector = make_connection()

        async def scenario() -> None:
            await create_session(conn)
            await conn.handle_text_frame(json.dumps({
                "type": "lane.focus",
                "data": {"lane_id": "planspaces.demo.work"},
            }))
            self.assertEqual(conn.coordinator.context.lane_id,
                             "planspaces.demo.work")
            lane = collector.of_type("lane.context")[0]
            self.assertEqual(lane["data"]["title"], "Work")
            self.assertEqual(lane["data"]["mode"], "manual")
            await conn.handle_text_frame(json.dumps({
                "type": "lane.focus",
                "data": {"lane_id": "planspaces.missing"},
            }))
            self.assertEqual(collector.of_type("error")[-1]["data"]["code"],
                             "lane")

        run(scenario())

    def test_config_update_switches_effort_and_tts(self) -> None:
        backend = FakeAgentBackend()
        conn, collector = make_connection(backend=backend)

        async def scenario() -> None:
            await create_session(conn)
            await conn.handle_text_frame(json.dumps({
                "type": "meeting.config_update",
                "data": {"effort": "deep", "tts": "off", "language": "en"},
            }))
            self.assertEqual(conn.agent.effort, "deep")
            self.assertEqual(conn.agent.language, "en")
            self.assertEqual(conn.config.speech.tts, "off")
            updated = collector.of_type("meeting.config")[-1]
            self.assertEqual(updated["data"]["config"]["agent"]["effort"], "deep")
            await send_text(conn, "one")
            await conn.wait_idle()
            self.assertEqual(backend.calls[-1]["effort"], "high")

        run(scenario())

    def test_session_create_applies_initial_model_effort_and_language(self) -> None:
        old = FakeAgentBackend(name="old")
        new = FakeAgentBackend(name="claude")
        conn, collector = make_connection(backend=old)
        conn._owns_backend = True  # noqa: SLF001

        async def scenario() -> None:
            with mock.patch(
                "miniclaw2.meeting.session.build_agent_backend", return_value=new
            ) as build:
                await conn.handle_text_frame(json.dumps({
                    "type": "session.create",
                    "data": {
                        "client": "test-client",
                        "model_preset_id": "claude-test",
                        "effort": "deep",
                        "language": "en",
                    },
                }))
            build.assert_called_once()
            self.assertEqual(build.call_args.args[0].model_preset_id, "claude-test")
            self.assertTrue(old.closed)
            self.assertIs(conn.agent.backend, new)
            self.assertEqual(conn.config.agent.model_preset_id, "claude-test")
            self.assertEqual(conn.config.agent.effort, "deep")
            self.assertEqual(conn.config.language, "en")
            self.assertEqual(conn.agent.effort, "deep")
            self.assertEqual(conn.agent.language, "en")
            created = collector.of_type("session.created")[0]
            self.assertEqual(created["data"]["provider"], "claude")
            self.assertEqual(created["data"]["language"], "en")
            state = collector.of_type("live.state")[0]
            self.assertEqual(state["data"]["provider"], "claude")
            config = collector.of_type("meeting.config")[-1]["data"]["config"]
            self.assertEqual(config["agent"]["model_preset_id"], "claude-test")
            self.assertEqual(config["agent"]["effort"], "deep")
            self.assertEqual(config["language"], "en")

        run(scenario())

    def test_session_create_keeps_default_backend_when_initial_preset_is_invalid(self) -> None:
        old = FakeAgentBackend()
        conn, collector = make_connection(backend=old)
        conn._owns_backend = True  # noqa: SLF001

        async def scenario() -> None:
            with mock.patch(
                "miniclaw2.meeting.session.build_agent_backend",
                side_effect=RuntimeError("bad preset"),
            ):
                await conn.handle_text_frame(json.dumps({
                    "type": "session.create",
                    "data": {"client": "test-client", "model_preset_id": "missing"},
                }))
            self.assertFalse(old.closed)
            self.assertIs(conn.agent.backend, old)
            self.assertEqual(conn.config.agent.model_preset_id, "")
            self.assertEqual(collector.of_type("error")[-1]["data"]["code"], "config")
            self.assertTrue(conn.started)

        run(scenario())

    def test_config_update_switches_model_preset_and_closes_old_backend(self) -> None:
        old = FakeAgentBackend()
        new = FakeAgentBackend()
        conn, collector = make_connection(backend=old)
        conn._owns_backend = True  # noqa: SLF001

        async def scenario() -> None:
            await create_session(conn)
            with mock.patch(
                "miniclaw2.meeting.session.build_agent_backend", return_value=new
            ) as build:
                await conn.handle_text_frame(json.dumps({
                    "type": "meeting.config_update",
                    "data": {"model_preset_id": "codex-test"},
                }))
            build.assert_called_once()
            self.assertTrue(old.closed)
            self.assertIs(conn.agent.backend, new)
            self.assertEqual(conn.config.agent.model_preset_id, "codex-test")
            state = collector.of_type("live.state")[-1]
            self.assertEqual(state["data"]["provider"], "fake")

        run(scenario())

    def test_config_update_cancels_inflight_turn_before_swapping_backend(self) -> None:
        class SlowBackend:
            name = "old"

            def __init__(self) -> None:
                self.started = asyncio.Event()
                self.exited = False

            async def stream_turn(self, *, system_prompt, prompt, effort):
                self.started.set()
                try:
                    await asyncio.sleep(30)
                    yield AgentChunk(
                        "text",
                        '@@tool {"name": "create_draft", '
                        '"arguments": {"prompt_draft": "late"}}\n',
                    )
                    yield AgentChunk("done")
                except asyncio.CancelledError:
                    self.exited = True
                    raise

            async def close(self) -> None:
                pass

        old = SlowBackend()
        new = FakeAgentBackend(name="new")
        conn, collector = make_connection()
        conn._owns_backend = True  # noqa: SLF001
        conn.agent.set_backend(old)  # type: ignore[arg-type]
        conn._backend = old  # type: ignore[assignment]  # noqa: SLF001

        async def scenario() -> None:
            await create_session(conn)
            await send_text(conn, "建草稿")
            await asyncio.wait_for(old.started.wait(), 1)
            with mock.patch(
                "miniclaw2.meeting.session.build_agent_backend", return_value=new
            ):
                await conn.handle_text_frame(json.dumps({
                    "type": "meeting.config_update",
                    "data": {"model_preset_id": "codex-test"},
                }))
            self.assertTrue(old.exited)
            self.assertIs(conn.agent.backend, new)
            await conn.wait_idle()
            self.assertEqual(new.calls, [])
            self.assertEqual(collector.of_type("draft.created"), [])
            self.assertEqual(
                [r for r in conn.records.list() if r.role == "agent"], []
            )

        run(scenario())

    def test_cancelled_backend_result_finalizes_partial_without_error(self) -> None:
        class CancelledBackend:
            async def stream_turn(self, *, system_prompt, prompt, effort):
                yield AgentChunk("text", "说到一半")
                yield AgentChunk("cancelled")

            async def close(self) -> None:
                pass

        conn, collector = make_connection()
        conn.agent.set_backend(CancelledBackend())  # type: ignore[arg-type]

        async def scenario() -> None:
            await create_session(conn)
            await send_text(conn, "开始")
            await conn.wait_idle()
            records = [r for r in conn.records.list() if r.role == "agent"]
            self.assertEqual(len(records), 1)
            self.assertTrue(records[0].interrupted)
            self.assertEqual(records[0].text, "说到一半")
            self.assertEqual(collector.of_type("error"), [])
            activity = collector.of_type("live.activity")[-1]["data"]
            self.assertTrue(activity.get("interrupted"))

        run(scenario())

    def test_config_update_keeps_old_backend_when_preset_is_invalid(self) -> None:
        old = FakeAgentBackend()
        conn, collector = make_connection(backend=old)
        conn._owns_backend = True  # noqa: SLF001

        async def scenario() -> None:
            await create_session(conn)
            with mock.patch(
                "miniclaw2.meeting.session.build_agent_backend",
                side_effect=RuntimeError("bad preset"),
            ):
                await conn.handle_text_frame(json.dumps({
                    "type": "meeting.config_update",
                    "data": {"model_preset_id": "missing"},
                }))
            self.assertFalse(old.closed)
            self.assertIs(conn.agent.backend, old)
            self.assertEqual(collector.of_type("error")[-1]["data"]["code"], "config")
            # The failed preset never becomes the reported/active config.
            self.assertEqual(conn.config.agent.model_preset_id, "")
            reported = collector.of_type("meeting.config")[-1]["data"]["config"]
            self.assertEqual(reported["agent"]["model_preset_id"], "")

        run(scenario())

    def test_config_update_with_bad_engines_keeps_previous_fields(self) -> None:
        conn, collector = make_connection(
            config=MeetingConfig(speech={"stt": "fake:你好", "tts": "off"})
        )
        conn._owns_stt = True  # noqa: SLF001
        conn._owns_tts = True  # noqa: SLF001
        previous_stt = conn._stt  # noqa: SLF001
        previous_tts = conn._tts  # noqa: SLF001

        async def scenario() -> None:
            await create_session(conn)
            await conn.handle_text_frame(json.dumps({
                "type": "meeting.config_update",
                "data": {"stt": "nope:x", "tts": "nope:y", "effort": "deep"},
            }))
            errors = [e for e in collector.of_type("error")
                      if e["data"]["code"] == "config"]
            self.assertEqual(len(errors), 2)
            self.assertEqual(conn.config.speech.stt, "fake:你好")
            self.assertEqual(conn.config.speech.tts, "off")
            self.assertIs(conn._stt, previous_stt)  # noqa: SLF001
            self.assertIs(conn._tts, previous_tts)  # noqa: SLF001
            # Fields that did apply still take effect.
            self.assertEqual(conn.config.agent.effort, "deep")
            reported = collector.of_type("meeting.config")[-1]["data"]["config"]
            self.assertEqual(reported["speech"]["stt"], "fake:你好")
            self.assertEqual(reported["speech"]["tts"], "off")
            self.assertEqual(reported["agent"]["effort"], "deep")

        run(scenario())

    def test_pause_skips_turn_but_still_records(self) -> None:
        backend = FakeAgentBackend()
        conn, collector = make_connection(backend=backend)

        async def scenario() -> None:
            await create_session(conn)
            await conn.handle_text_frame(json.dumps({
                "type": "meeting.control",
                "data": {"action": "pause_agent"},
            }))
            await send_text(conn, "先记下来")
            await conn.wait_idle()
            self.assertEqual(backend.calls, [])
            self.assertEqual(len(conn.records.list()), 1)
            await conn.handle_text_frame(json.dumps({
                "type": "meeting.control",
                "data": {"action": "resume_agent"},
            }))
            await send_text(conn, "继续")
            await conn.wait_idle()
            self.assertEqual(len(backend.calls), 1)

        run(scenario())

    def test_stop_word_interrupts_running_turn(self) -> None:
        class BlockingBackend:
            def __init__(self) -> None:
                self.started = asyncio.Event()

            async def stream_turn(self, *, system_prompt, prompt, effort):
                self.started.set()
                yield AgentChunk("text", "正在处理")
                await asyncio.sleep(30)

            async def close(self) -> None:
                pass

        backend = BlockingBackend()
        conn, collector = make_connection(stt=FakeSTT("停止"))
        conn.agent.set_backend(backend)
        conn._backend = backend  # noqa: SLF001

        async def scenario() -> None:
            await create_session(conn)
            await send_text(conn, "开始")
            await asyncio.wait_for(backend.started.wait(), 1)
            await send_audio(conn, pcm_tone(0.1))
            await conn.wait_idle()
            activity = collector.of_type("live.activity")
            self.assertTrue(any(
                item["data"].get("interrupted") for item in activity
            ))
            # The stop utterance itself is still recorded as a voice record.
            self.assertTrue(any(
                record.modality == "voice" and record.text == "停止"
                for record in conn.records.list()
            ))

        run(scenario())

    def test_control_interrupt_cancels_turn(self) -> None:
        class BlockingBackend:
            def __init__(self) -> None:
                self.started = asyncio.Event()

            async def stream_turn(self, *, system_prompt, prompt, effort):
                self.started.set()
                await asyncio.sleep(30)
                yield AgentChunk("text", "never")

            async def close(self) -> None:
                pass

        backend = BlockingBackend()
        conn, collector = make_connection()
        conn.agent.set_backend(backend)
        conn._backend = backend  # noqa: SLF001

        async def scenario() -> None:
            await create_session(conn)
            await send_text(conn, "开始")
            await asyncio.wait_for(backend.started.wait(), 1)
            await conn.handle_text_frame(json.dumps({
                "type": "meeting.control",
                "data": {"action": "interrupt"},
            }))
            await conn.wait_idle()
            activity = collector.of_type("live.activity")
            self.assertTrue(any(
                item["data"].get("interrupted") for item in activity
            ))

        run(scenario())

    def test_end_meeting_emits_minutes_and_marks_ended(self) -> None:
        conn, collector = make_connection()

        async def scenario() -> None:
            await create_session(conn)
            await send_text(conn, "你好")
            await conn.wait_idle()
            await conn.handle_text_frame(json.dumps({
                "type": "meeting.control",
                "data": {"action": "end_meeting"},
            }))
            minutes = collector.of_type("meeting.minutes")[-1]
            self.assertEqual(minutes["data"]["records"], 2)
            self.assertTrue(conn.end_requested)
            self.assertTrue(conn.ended)

        run(scenario())


class GlobalMeetingSessionTests(unittest.TestCase):
    def test_global_chat_and_in_conversation_project_lane_selection(self) -> None:
        port = MemoryPort()
        port.add_project("p1", name="Demo")
        port.add_lane("p1", "planspaces.demo.work", title="Work")
        backend = FakeAgentBackend(script=[
            "@@tool {\"name\": \"select_project\", \"arguments\": {\"project\": \"Demo\"}}\n",
            "已选择 Demo，接下来选 Work 车道。",
            "@@tool {\"name\": \"select_lane\", \"arguments\": {\"lane\": \"Work\"}}\n",
            "好了，现在在 Work 车道，你可以让我写草稿。",
        ])
        collector = Collector()
        conn = MeetingConnection(
            session_id="s_m1",
            meeting_id="m1",
            project_id="",
            config=MeetingConfig(speech={"stt": "fake:你好", "tts": "off"}),
            port=port,
            backend=backend,
            stt=FakeSTT("你好"),
            tts=OffTTS(),
            send_event=collector.send_event,
            send_media=collector.send_media,
        )

        async def scenario() -> None:
            await create_session(conn)
            first = collector.of_type("workspace.context")[0]
            self.assertEqual(first["data"]["project_id"], "")
            await send_text(conn, "打开 Demo 项目")
            await conn.wait_idle()
            after_project = collector.of_type("workspace.context")[-1]["data"]
            self.assertEqual(after_project["project_id"], "p1")
            self.assertEqual(after_project["lane_id"], "")
            await send_text(conn, "选 Work 车道")
            await conn.wait_idle()
            contexts = collector.of_type("workspace.context")
            latest = contexts[-1]["data"]
            self.assertEqual(latest["project_id"], "p1")
            self.assertEqual(latest["project_name"], "Demo")
            self.assertEqual(latest["lane_id"], "planspaces.demo.work")
            self.assertEqual(latest["lane_title"], "Work")
            self.assertEqual(conn.coordinator.context.project_id, "p1")
            self.assertEqual(conn.coordinator.context.lane_id, "planspaces.demo.work")

        run(scenario())


class LocalSpeechPrepareTests(unittest.TestCase):
    def test_meeting_prepares_selected_local_model_and_emits_status(self) -> None:
        port = MemoryPort()
        port.add_project("p1")
        port.add_lane("p1", "L1", title="Work")
        collector = Collector()
        warmed: list[str] = []

        class WarmSTT:
            name = "whisper:small"

            async def transcribe(self, pcm: bytes, rate: int) -> str:
                return "你好"

            async def warm(self) -> None:
                warmed.append("warm")

        config = MeetingConfig(speech={"stt": "whisper:small", "tts": "off"})
        conn = MeetingConnection(
            session_id="s_m1",
            meeting_id="m1",
            project_id="p1",
            config=config,
            port=port,
            backend=FakeAgentBackend(script=["好的。"]),
            stt=WarmSTT(),  # type: ignore[arg-type]
            tts=OffTTS(),
            send_event=collector.send_event,
            send_media=collector.send_media,
        )

        async def scenario() -> None:
            with mock.patch.object(local_speech, "installed", return_value=False), \
                 mock.patch.object(
                     local_speech,
                     "ensure_installed",
                     side_effect=lambda spec, progress, cancel=None: (
                         progress(0.5), progress(1.0)
                     ),
                 ):
                await create_session(conn)
                await conn.wait_idle()
                await asyncio.sleep(0.05)
            events = collector.of_type("speech.model")
            self.assertEqual(events[0]["data"]["state"], "downloading")
            self.assertEqual(events[-1]["data"]["state"], "ready")
            self.assertEqual(events[-1]["data"]["spec"], "whisper:small")
            self.assertEqual(warmed, ["warm"])

        run(scenario())

    def _local_connection(
        self, collector: "Collector", *, stt_spec: str = "whisper:small"
    ) -> MeetingConnection:
        port = MemoryPort()
        port.add_project("p1")
        return MeetingConnection(
            session_id="s_m1",
            meeting_id="m1",
            project_id="p1",
            config=MeetingConfig(speech={"stt": stt_spec, "tts": "off"}),
            port=port,
            backend=FakeAgentBackend(script=["好的。"]),
            tts=OffTTS(),
            send_event=collector.send_event,
            send_media=collector.send_media,
        )

    def test_initial_stt_on_session_create_never_prepares_the_default(self) -> None:
        collector = Collector()
        conn = self._local_connection(collector)
        requested: list[str] = []

        def fake_install(spec, progress, cancel=None):
            requested.append(spec)

        async def scenario() -> None:
            with mock.patch.object(local_speech, "installed", return_value=False), \
                 mock.patch.object(local_speech, "ensure_installed", side_effect=fake_install), \
                 mock.patch.object(local_speech, "_run", return_value=""):
                await conn.handle_text_frame(json.dumps({
                    "type": "session.create",
                    "data": {"client": "t", "stt": "whisper:turbo"},
                }))
                await conn.wait_idle()
            self.assertEqual(requested, ["whisper:turbo"])
            self.assertEqual(conn.config.speech.stt, "whisper:turbo")
            config = collector.of_type("meeting.config")[-1]["data"]["config"]
            self.assertEqual(config["speech"]["stt"], "whisper:turbo")
            specs = {e["data"]["spec"] for e in collector.of_type("speech.model")}
            self.assertEqual(specs, {"whisper:turbo"})

        run(scenario())

    def test_initial_non_local_stt_starts_no_download(self) -> None:
        collector = Collector()
        conn = self._local_connection(collector)

        async def scenario() -> None:
            with mock.patch.object(
                local_speech, "ensure_installed",
                side_effect=AssertionError("must not download"),
            ):
                await conn.handle_text_frame(json.dumps({
                    "type": "session.create",
                    "data": {"client": "t", "stt": "fake:hi"},
                }))
                await conn.wait_idle()
            self.assertIsNone(conn._speech_task)  # noqa: SLF001
            self.assertEqual(collector.of_type("speech.model"), [])

        run(scenario())

    def _blocking_install(self, started: "threading.Event", seen: list):
        def fake_install(spec, progress, cancel=None):
            seen.append(cancel)
            started.set()
            # Stand-in for a chunked download: stop only when cancelled.
            if not cancel.wait(timeout=5):
                raise AssertionError("download was never cancelled")
            raise local_speech.LocalSpeechCancelled("cancelled")
        return fake_install

    def test_switching_to_non_local_stt_cancels_the_running_download(self) -> None:
        import threading

        collector = Collector()
        conn = self._local_connection(collector)
        started = threading.Event()
        seen: list = []

        async def scenario() -> None:
            with mock.patch.object(local_speech, "installed", return_value=False), \
                 mock.patch.object(
                     local_speech, "ensure_installed",
                     side_effect=self._blocking_install(started, seen),
                 ):
                await create_session(conn)
                await asyncio.to_thread(started.wait, 5)
                self.assertTrue(started.is_set())
                task = conn._speech_task  # noqa: SLF001
                await conn.handle_text_frame(json.dumps({
                    "type": "meeting.config_update",
                    "data": {"stt": "fake:hi"},
                }))
                # The worker thread itself was told to stop, not just the
                # asyncio wrapper.
                self.assertTrue(seen[0].is_set())
                self.assertIsNone(conn._speech_task)  # noqa: SLF001
                await asyncio.wait([task], timeout=5)
                self.assertTrue(task.done())
            self.assertEqual(conn.config.speech.stt, "fake:hi")

        run(scenario())

    def test_switching_local_models_cancels_the_superseded_download(self) -> None:
        import threading

        collector = Collector()
        conn = self._local_connection(collector)
        started = threading.Event()
        seen: list = []
        blocking = self._blocking_install(started, seen)
        installs: list[str] = []

        def fake_install(spec, progress, cancel=None):
            installs.append(spec)
            if spec == "whisper:small":
                return blocking(spec, progress, cancel)
            return None

        async def scenario() -> None:
            with mock.patch.object(local_speech, "installed", return_value=False), \
                 mock.patch.object(local_speech, "ensure_installed", side_effect=fake_install), \
                 mock.patch.object(local_speech, "_run", return_value=""):
                await create_session(conn)
                await asyncio.to_thread(started.wait, 5)
                await conn.handle_text_frame(json.dumps({
                    "type": "meeting.config_update",
                    "data": {"stt": "whisper:turbo"},
                }))
                self.assertTrue(seen[0].is_set())
                await conn.wait_idle()
            self.assertEqual(installs, ["whisper:small", "whisper:turbo"])
            states = [
                (e["data"]["spec"], e["data"]["state"])
                for e in collector.of_type("speech.model")
            ]
            self.assertIn(("whisper:turbo", "ready"), states)
            self.assertNotIn(("whisper:small", "error"), states)

        run(scenario())

    def test_close_cancels_the_download_thread(self) -> None:
        import threading

        collector = Collector()
        conn = self._local_connection(collector)
        started = threading.Event()
        seen: list = []

        async def scenario() -> None:
            with mock.patch.object(local_speech, "installed", return_value=False), \
                 mock.patch.object(
                     local_speech, "ensure_installed",
                     side_effect=self._blocking_install(started, seen),
                 ):
                await create_session(conn)
                await asyncio.to_thread(started.wait, 5)
                await conn.close()
            self.assertTrue(seen[0].is_set())

        run(scenario())

    def test_draft_promote_click_is_an_explicit_confirmation(self) -> None:
        port = MemoryPort()
        port.add_project("p1")
        port.add_lane("p1", "L1", title="Work")
        draft = port.seed_node("p1", lane_id="L1", prompt_draft="do x", motivation="label")
        collector = Collector()
        conn = MeetingConnection(
            session_id="s_m1",
            meeting_id="m1",
            project_id="p1",
            config=MeetingConfig(speech={"stt": "fake:你好", "tts": "off"}),
            port=port,
            backend=FakeAgentBackend(),
            stt=FakeSTT("你好"),
            tts=OffTTS(),
            send_event=collector.send_event,
            send_media=collector.send_media,
        )

        async def scenario() -> None:
            await create_session(conn)
            await conn.handle_text_frame(json.dumps({
                "type": "draft.promote",
                "data": {"node_id": draft.node_id},
            }))
            results = collector.of_type("promote.result")
            self.assertEqual(len(results), 1)
            self.assertTrue(results[0]["data"]["ok"])
            node = await port.get_node("p1", draft.node_id)
            self.assertEqual(node.state, "queued")

        run(scenario())


if __name__ == "__main__":
    unittest.main()
