"""Host-local meeting history: records, kept recordings, agent actions."""

from __future__ import annotations

import asyncio
import json
import tempfile
import time
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from miniclaw2.meeting.adapters.memory import MemoryPort
from miniclaw2.meeting.audio import FakeSTT, OffTTS
from miniclaw2.meeting.brain.agent import FakeAgentBackend
from miniclaw2.meeting.config import MeetingConfig
from miniclaw2.meeting.history import (
    MeetingHistoryStore,
    build_action,
    read_timeline,
)
from miniclaw2.meeting.protocol import MEDIA_AUDIO_IN, encode_media
from miniclaw2.meeting.records import TranscriptRecord
from miniclaw2.meeting.routes import install_meeting_routes
from miniclaw2.meeting.server.app import create_meeting_app
from miniclaw2.meeting.session import MeetingConnection
from miniclaw2.meeting.token import issue_token
from miniclaw2.migrations.inventory import EXCLUDED_ROOTS, IGNORED_PATTERNS, scope_for

AUDIO_RATE = 24000


def pcm_tone(seconds: float = 0.1, amplitude: int = 1000) -> bytes:
    sample = amplitude.to_bytes(2, "little", signed=True)
    return sample * int(AUDIO_RATE * seconds)


def run(coro):
    return asyncio.run(coro)


class Collector:
    def __init__(self) -> None:
        self.events: list[dict] = []

    async def send_event(self, event: dict) -> None:
        self.events.append(event)

    async def send_media(self, frame: bytes) -> None:
        del frame

    def of_type(self, kind: str) -> list[dict]:
        return [event for event in self.events if event["type"] == kind]


class HistoryCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.history = MeetingHistoryStore.for_store(self.root)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def connection(
        self,
        *,
        stt: object | None = None,
        backend: FakeAgentBackend | None = None,
        meeting_id: str = "m_hist",
    ) -> tuple[MeetingConnection, Collector, MemoryPort]:
        port = MemoryPort()
        port.add_project("p1")
        port.add_lane("p1", "planspaces.demo.work", title="Work")
        collector = Collector()
        journal = self.history.open(meeting_id)
        assert journal is not None
        conn = MeetingConnection(
            session_id=f"s_{meeting_id}",
            meeting_id=meeting_id,
            project_id="",
            config=MeetingConfig(speech={"stt": "fake:你好", "tts": "off"}),
            port=port,
            backend=backend or FakeAgentBackend(script=["好的。"]),
            stt=stt or FakeSTT("你好"),
            tts=OffTTS(),
            send_event=collector.send_event,
            send_media=collector.send_media,
            journal=journal,
        )
        return conn, collector, port

    async def create(self, conn: MeetingConnection) -> None:
        await conn.handle_text_frame(json.dumps({
            "type": "session.create", "data": {},
        }))

    async def speak(
        self, conn: MeetingConnection, pcm: bytes, utterance_id: str
    ) -> None:
        await conn.handle_binary(encode_media(MEDIA_AUDIO_IN, time.time(), 1, pcm))
        await conn.handle_text_frame(json.dumps({
            "type": "input.audio.end",
            "data": {"role": "user", "utterance_id": utterance_id},
        }))
        await conn.wait_idle()


class RecordingPersistenceTests(HistoryCase):
    def test_transcribed_voice_and_text_are_persisted_with_audio(self) -> None:
        conn, _, _ = self.connection(stt=FakeSTT("帮我看看项目"))

        async def scenario() -> None:
            await self.create(conn)
            await self.speak(conn, pcm_tone(0.5), "u_1")
            await conn.handle_text_frame(json.dumps({
                "type": "input.text.append", "data": {"text": "再说一句"},
            }))
            await conn.wait_idle()

        run(scenario())
        loaded = self.history.load("m_hist")
        assert loaded is not None
        records = loaded["records"]
        self.assertEqual(
            [(r["role"], r["modality"]) for r in records],
            [("user", "voice"), ("agent", "text"), ("user", "text"), ("agent", "text")],
        )
        voice = records[0]
        self.assertEqual(voice["status"], "done")
        self.assertEqual(voice["text"], "帮我看看项目")
        self.assertEqual(voice["utterance_id"], "u_1")
        self.assertEqual(voice["duration_ms"], 500)
        self.assertTrue(voice["audio"].endswith(".wav"))
        path = self.history.audio_path("m_hist", voice["audio"])
        assert path is not None
        with wave.open(str(path), "rb") as wav:
            self.assertEqual(wav.getframerate(), AUDIO_RATE)
            self.assertEqual(wav.getnchannels(), 1)
            self.assertEqual(wav.getnframes(), int(AUDIO_RATE * 0.5))
        meta = loaded["meeting"]
        self.assertEqual(meta["title"], "帮我看看项目")
        self.assertEqual(meta["record_count"], 4)
        self.assertEqual(meta["voice_count"], 1)
        self.assertEqual(meta["voice_error_count"], 0)
        self.assertEqual(meta["provider"], "fake")

    def test_failed_transcriptions_keep_the_recording_and_reason(self) -> None:
        class FailingSTT:
            name = "failing"

            async def transcribe(self, pcm: bytes, rate: int) -> str:
                raise RuntimeError("model crashed")

        conn, collector, _ = self.connection(stt=FailingSTT())

        async def scenario() -> None:
            await self.create(conn)
            await self.speak(conn, pcm_tone(0.3), "u_fail")
            await self.speak(conn, b"\x00\x00" * 4800, "u_silent")

        run(scenario())
        loaded = self.history.load("m_hist")
        assert loaded is not None
        records = loaded["records"]
        self.assertEqual(len(records), 2)
        failed, silent = records
        self.assertEqual(failed["status"], "error")
        self.assertIn("转写失败", failed["error"])
        self.assertIn("model crashed", failed["error"])
        self.assertTrue(self.history.audio_path("m_hist", failed["audio"]))
        self.assertEqual(silent["status"], "error")
        self.assertIn("没有检测到语音", silent["error"])
        self.assertTrue(self.history.audio_path("m_hist", silent["audio"]))
        self.assertEqual(loaded["meeting"]["voice_error_count"], 2)
        # The live wire also carries the failed state on the same record.
        failed_events = [
            event["data"] for event in collector.of_type("live.transcript")
            if event["data"]["utterance_id"] == "u_fail"
        ]
        self.assertEqual(
            [event["status"] for event in failed_events],
            ["transcribing", "error"],
        )
        self.assertEqual(failed_events[-1]["audio"], failed["audio"])

    def test_recording_is_on_disk_before_transcription_finishes(self) -> None:
        gate = asyncio.Event()

        class SlowSTT:
            name = "slow"

            async def transcribe(self, pcm: bytes, rate: int) -> str:
                await gate.wait()
                return "慢慢说"

        conn, _, _ = self.connection(stt=SlowSTT())

        async def scenario() -> None:
            await self.create(conn)
            await conn.handle_binary(encode_media(
                MEDIA_AUDIO_IN, time.time(), 1, pcm_tone(0.2)
            ))
            await conn.handle_text_frame(json.dumps({
                "type": "input.audio.end", "data": {"utterance_id": "u_slow"},
            }))
            await asyncio.sleep(0)
            loaded = self.history.load("m_hist")
            assert loaded is not None
            self.assertEqual(loaded["records"][0]["status"], "transcribing")
            self.assertTrue(
                self.history.audio_path("m_hist", loaded["records"][0]["audio"])
            )
            # The meeting closes mid-transcription: the recording survives.
            await conn.close()

        run(scenario())
        loaded = self.history.load("m_hist")
        assert loaded is not None
        self.assertEqual(len(loaded["records"]), 1)
        self.assertTrue(loaded["records"][0]["audio"])

    def test_overflow_is_recorded_as_a_failed_voice_message(self) -> None:
        port = MemoryPort()
        journal = self.history.open("m_over")
        assert journal is not None
        collector = Collector()
        conn = MeetingConnection(
            session_id="s_m_over",
            meeting_id="m_over",
            project_id="",
            config=MeetingConfig(speech={
                "stt": "fake:x", "tts": "off", "max_talk_seconds": 0.1,
            }),
            port=port,
            backend=FakeAgentBackend(),
            stt=FakeSTT("x"),
            tts=OffTTS(),
            send_event=collector.send_event,
            send_media=collector.send_media,
            journal=journal,
        )

        async def scenario() -> None:
            await self.create(conn)
            await self.speak(conn, pcm_tone(0.2), "u_long")

        run(scenario())
        loaded = self.history.load("m_over")
        assert loaded is not None
        self.assertEqual(loaded["records"][0]["status"], "error")
        self.assertIn("录音超过", loaded["records"][0]["error"])


class ActionLogTests(HistoryCase):
    def test_agent_tool_calls_are_recorded_and_emitted(self) -> None:
        backend = FakeAgentBackend(script=[
            '@@tool {"name": "select_project", "arguments": {"project": "p1"}}\n'
            '@@tool {"name": "select_lane", "arguments": {"lane": "Work"}}\n'
            '@@tool {"name": "list_gates", "arguments": {}}\n',
            '@@tool {"name": "create_draft", "arguments": '
            '{"prompt_draft": "写测试", "motivation": "补测试"}}\n',
            "建好了。",
        ])
        conn, collector, _ = self.connection(backend=backend)

        async def scenario() -> None:
            await self.create(conn)
            await conn.handle_text_frame(json.dumps({
                "type": "input.text.append", "data": {"text": "在 Work 车道建个草稿"},
            }))
            await conn.wait_idle()

        run(scenario())
        events = [event["data"] for event in collector.of_type("meeting.action")]
        self.assertEqual(
            [event["tool"] for event in events],
            ["select_project", "select_lane", "list_gates", "create_draft"],
        )
        self.assertEqual(
            [event["mutating"] for event in events], [True, True, False, True]
        )
        created = events[-1]
        self.assertEqual(created["status"], "ok")
        self.assertEqual(created["source"], "agent")
        self.assertEqual(created["summary"], "创建草稿「补测试」")
        self.assertEqual(created["detail"], "写测试")
        self.assertEqual(created["project_id"], "p1")
        self.assertEqual(created["lane_id"], "planspaces.demo.work")
        self.assertTrue(created["node_id"])
        self.assertNotIn("arguments", created)

        loaded = self.history.load("m_hist")
        assert loaded is not None
        self.assertEqual(len(loaded["actions"]), 4)
        stored = loaded["actions"][-1]
        self.assertEqual(stored["arguments"]["prompt_draft"], "写测试")
        self.assertEqual(stored["result"]["status"], "created")
        meta = loaded["meeting"]
        self.assertEqual(meta["action_count"], 4)
        self.assertEqual(meta["change_count"], 3)
        self.assertEqual(meta["project_id"], "p1")
        self.assertEqual(meta["lane_id"], "planspaces.demo.work")
        self.assertEqual(meta["lane_title"], "Work")

    def test_unconfirmed_promote_is_recorded_as_pending(self) -> None:
        backend = FakeAgentBackend(script=[
            '@@tool {"name": "promote_draft", "arguments": {"node_id": "n_x"}}\n',
            "需要你确认。",
        ])
        conn, collector, _ = self.connection(backend=backend)

        async def scenario() -> None:
            await self.create(conn)
            conn.coordinator.context.project_id = "p1"
            await conn.handle_text_frame(json.dumps({
                "type": "input.text.append", "data": {"text": "执行它"},
            }))
            await conn.wait_idle()

        run(scenario())
        action = collector.of_type("meeting.action")[-1]["data"]
        self.assertEqual(action["status"], "pending")
        self.assertIn("需要你确认", action["summary"])

    def test_panel_promote_click_is_recorded_with_panel_source(self) -> None:
        port = MemoryPort()
        port.add_project("p1")
        port.add_lane("p1", "L1", title="Work")
        draft = port.seed_node("p1", lane_id="L1", prompt_draft="do x", motivation="跑测试")
        journal = self.history.open("m_click")
        assert journal is not None
        collector = Collector()
        conn = MeetingConnection(
            session_id="s_m_click",
            meeting_id="m_click",
            project_id="p1",
            config=MeetingConfig(speech={"stt": "fake:x", "tts": "off"}),
            port=port,
            backend=FakeAgentBackend(),
            stt=FakeSTT("x"),
            tts=OffTTS(),
            send_event=collector.send_event,
            send_media=collector.send_media,
            journal=journal,
        )

        async def scenario() -> None:
            await self.create(conn)
            await conn.handle_text_frame(json.dumps({
                "type": "draft.promote", "data": {"node_id": draft.node_id},
            }))

        run(scenario())
        action = collector.of_type("meeting.action")[-1]["data"]
        self.assertEqual(action["source"], "panel")
        self.assertEqual(action["status"], "ok")
        self.assertEqual(action["node_id"], draft.node_id)
        loaded = self.history.load("m_click")
        assert loaded is not None
        self.assertEqual(loaded["actions"][0]["tool"], "promote_draft")

    def test_actions_before_an_interrupt_are_kept(self) -> None:
        release = asyncio.Event()

        class StallingBackend(FakeAgentBackend):
            async def stream_turn(self, *, system_prompt, prompt, effort):
                self.calls.append({"prompt": prompt})
                if len(self.calls) == 1:
                    yield type("C", (), {"kind": "text", "text": (
                        '@@tool {"name": "select_project", "arguments": '
                        '{"project": "p1"}}\n'
                    )})()
                    return
                await release.wait()
                yield type("C", (), {"kind": "text", "text": "不会到这里"})()

        conn, collector, _ = self.connection(backend=StallingBackend())

        async def scenario() -> None:
            await self.create(conn)
            await conn.handle_text_frame(json.dumps({
                "type": "input.text.append", "data": {"text": "选 p1"},
            }))
            for _ in range(20):
                await asyncio.sleep(0)
                if collector.of_type("meeting.action"):
                    break
            await conn.handle_text_frame(json.dumps({
                "type": "meeting.control", "data": {"action": "interrupt"},
            }))

        run(scenario())
        loaded = self.history.load("m_hist")
        assert loaded is not None
        self.assertEqual([a["tool"] for a in loaded["actions"]], ["select_project"])

    def test_build_action_summaries(self) -> None:
        rejected = build_action(
            "resolve_gate",
            {"gate_id": "g_1", "allow": True},
            {"status": "rejected", "message": "permission gates cannot be approved"},
        )
        self.assertEqual(rejected.status, "rejected")
        self.assertEqual(rejected.summary, "权限门控不能在会议里放行")
        auto = build_action(
            "create_draft",
            {"prompt_draft": "x"},
            {"status": "needs_ack", "lane_mode": "auto"},
        )
        self.assertEqual(auto.status, "pending")
        updated = build_action(
            "update_draft",
            {"node_id": "n_12345678", "prompt_draft": "y", "scheduled_deps": []},
            {"status": "updated", "node": {"node_id": "n_12345678", "label": "标题"}},
        )
        self.assertEqual(updated.summary, "修改草稿「标题」（提示词、依赖）")
        listing = build_action(
            "inspect_nodes", {}, {"status": "completed", "nodes": [{"a": 1}] * 30}
        )
        self.assertFalse(listing.mutating)
        self.assertEqual(listing.result["nodes_count"], 30)
        self.assertNotIn("nodes", listing.result)


class TimelineFileTests(HistoryCase):
    def test_reopen_continues_the_same_meeting_and_folds_updates(self) -> None:
        journal = self.history.open("m_re")
        assert journal is not None
        record = TranscriptRecord(
            record_id="r_1", role="user", modality="voice", text="", final=False,
            ts=1.0, status="transcribing", audio="r_1.wav",
        )
        journal.write_record(record)
        journal.write_record(record.model_copy(update={
            "status": "done", "text": "你好", "final": True,
        }))
        journal.finish("disconnected")
        reopened = self.history.open("m_re")
        assert reopened is not None
        self.assertEqual(reopened.meta.status, "live")
        reopened.write_record(TranscriptRecord(
            record_id="r_2", role="agent", modality="text", text="在", ts=2.0,
        ))
        loaded = self.history.load("m_re")
        assert loaded is not None
        self.assertEqual([r["record_id"] for r in loaded["records"]], ["r_1", "r_2"])
        self.assertEqual(loaded["records"][0]["status"], "done")
        self.assertEqual(loaded["meeting"]["record_count"], 2)

    def test_truncated_last_line_is_skipped(self) -> None:
        journal = self.history.open("m_trunc")
        assert journal is not None
        journal.write_record(TranscriptRecord(
            record_id="r_1", role="user", modality="text", text="完整", ts=1.0,
        ))
        with (journal.directory / "timeline.jsonl").open("a", encoding="utf-8") as fh:
            fh.write('{"kind":"record","record_id":"r_2","te')
        records, actions = read_timeline(journal.directory)
        self.assertEqual([r["record_id"] for r in records], ["r_1"])
        self.assertEqual(actions, [])

    def test_mark_interrupted_and_list_order(self) -> None:
        first = self.history.open("m_a", started_at=10.0)
        second = self.history.open("m_b", started_at=20.0)
        assert first is not None and second is not None
        first.finish("ended")
        self.assertEqual(self.history.mark_interrupted(), 1)
        metas = self.history.list()
        self.assertEqual([m.meeting_id for m in metas], ["m_b", "m_a"])
        self.assertEqual(metas[0].status, "disconnected")
        self.assertEqual(metas[1].status, "ended")

    def test_unsafe_ids_and_names_are_rejected(self) -> None:
        self.assertIsNone(self.history.open("../escape"))
        self.assertIsNone(self.history.load("../escape"))
        journal = self.history.open("m_safe")
        assert journal is not None
        self.assertEqual(journal.save_audio("../x", b"\x00\x00", AUDIO_RATE), "")
        self.assertIsNone(self.history.audio_path("m_safe", "../meeting.json"))
        self.assertIsNone(self.history.audio_path("m_safe", "missing.wav"))

    def test_meetings_directory_never_syncs(self) -> None:
        self.assertIn("meetings", EXCLUDED_ROOTS)
        self.assertIn("/meetings/", IGNORED_PATTERNS)
        self.assertIsNone(scope_for(Path("meetings/m_1/timeline.jsonl")))
        self.assertIsNone(scope_for(Path("meetings/m_1/audio/r_1.wav")))


class ServerHistoryTests(HistoryCase):
    def test_websocket_meeting_is_journaled_and_ended(self) -> None:
        app = create_meeting_app(
            "secret",
            config=MeetingConfig(speech={"stt": "fake:语音", "tts": "off"}),
            backend=FakeAgentBackend(script=["收到。"]),
            stt=FakeSTT("语音"),
            store_root=self.root,
        )
        client = TestClient(app)
        token, _ = issue_token(
            "secret", meeting_id="m_ws", project_id="", ttl_seconds=900
        )
        with client.websocket_connect(f"/v1/session?meeting_token={token}") as ws:
            ws.send_json({"type": "session.create", "data": {}})
            for _ in range(3):
                ws.receive_json()
            ws.send_json({"type": "input.text.append", "data": {"text": "你好"}})
            for _ in range(30):
                event = ws.receive_json()
                if event["type"] == "live.activity" and not event["data"]["active"]:
                    break
            ws.send_json({"type": "meeting.control", "data": {"action": "end_meeting"}})
            minutes = ws.receive_json()
            self.assertEqual(minutes["type"], "meeting.minutes")
            self.assertTrue(minutes["data"]["history"])
            self.assertEqual(minutes["data"]["meeting_id"], "m_ws")
        loaded = self.history.load("m_ws")
        assert loaded is not None
        self.assertEqual(loaded["meeting"]["status"], "ended")
        self.assertIsNotNone(loaded["meeting"]["ended_at"])
        self.assertEqual(
            [r["text"] for r in loaded["records"]], ["你好", "收到。"]
        )

    def test_dropped_connection_is_marked_disconnected(self) -> None:
        app = create_meeting_app(
            "secret",
            config=MeetingConfig(speech={"stt": "fake:x", "tts": "off"}),
            backend=FakeAgentBackend(),
            stt=FakeSTT("x"),
            store_root=self.root,
        )
        client = TestClient(app)
        token, _ = issue_token(
            "secret", meeting_id="m_drop", project_id="", ttl_seconds=900
        )
        with client.websocket_connect(f"/v1/session?meeting_token={token}") as ws:
            ws.send_json({"type": "session.create", "data": {}})
            ws.receive_json()
        for _ in range(50):
            meta = self.history.load("m_drop")
            if meta and meta["meeting"]["status"] != "live":
                break
            time.sleep(0.02)
        loaded = self.history.load("m_drop")
        assert loaded is not None
        self.assertEqual(loaded["meeting"]["status"], "disconnected")


class HistoryRouteTests(HistoryCase):
    def setUp(self) -> None:
        super().setUp()
        registry = SimpleNamespace(store=SimpleNamespace(root=self.root))
        app = FastAPI()
        install_meeting_routes(
            app,
            registry=registry,
            require_execution_project=lambda sid: None,
            meeting_launcher=object(),
        )
        self.client = TestClient(app)

    def test_list_detail_audio_and_delete(self) -> None:
        journal = self.history.open("m_route", started_at=5.0)
        assert journal is not None
        audio = journal.save_audio("r_1", pcm_tone(0.1), AUDIO_RATE)
        journal.write_record(TranscriptRecord(
            record_id="r_1", role="user", modality="voice", text="", ts=5.0,
            status="error", error="没有识别出语音内容", audio=audio, duration_ms=100,
        ))
        listed = self.client.get("/meeting/history").json()["meetings"]
        self.assertEqual([m["meeting_id"] for m in listed], ["m_route"])
        self.assertEqual(listed[0]["voice_error_count"], 1)

        detail = self.client.get("/meeting/history/m_route")
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.json()["records"][0]["error"], "没有识别出语音内容")

        wav = self.client.get(f"/meeting/history/m_route/audio/{audio}")
        self.assertEqual(wav.status_code, 200)
        self.assertEqual(wav.headers["content-type"], "audio/wav")
        self.assertTrue(wav.content.startswith(b"RIFF"))

        self.assertEqual(self.client.get("/meeting/history/nope").status_code, 404)
        self.assertEqual(
            self.client.get("/meeting/history/m_route/audio/..%2Fmeeting.json").status_code,
            404,
        )
        self.assertEqual(self.client.delete("/meeting/history/m_route").status_code, 204)
        self.assertEqual(self.client.get("/meeting/history/m_route").status_code, 404)
        self.assertEqual(self.client.delete("/meeting/history/m_route").status_code, 404)


if __name__ == "__main__":
    unittest.main()
