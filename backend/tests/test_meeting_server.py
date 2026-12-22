"""Meeting HTTP + WebSocket session server (OpenSkydive-style /v1/session)."""

from __future__ import annotations

import time
import unittest

from fastapi.testclient import TestClient

from miniclaw2.meeting.audio import FakeSTT, MockTTS, OffTTS
from miniclaw2.meeting.brain.agent import FakeAgentBackend
from miniclaw2.meeting.config import MeetingConfig
from miniclaw2.meeting.protocol import (
    MEDIA_AUDIO_IN,
    MEDIA_VOICE_OUT,
    decode_media,
    encode_media,
)
from miniclaw2.meeting.server.app import create_meeting_app
from miniclaw2.meeting.token import issue_token


def pcm_tone(seconds: float = 0.1, amplitude: int = 1000) -> bytes:
    sample = amplitude.to_bytes(2, "little", signed=True)
    return sample * int(24000 * seconds)


def _token(meeting_id: str = "m1", project_id: str = "p1") -> str:
    token, _ = issue_token(
        "secret", meeting_id=meeting_id, project_id=project_id, ttl_seconds=900
    )
    return token


def _app(**kwargs):
    config = MeetingConfig(speech={"stt": "fake:你好", "tts": "mock"})
    return TestClient(create_meeting_app("secret", config=config, **kwargs))


class HealthAndHttpTests(unittest.TestCase):
    def test_health_reports_opensydive_protocol_not_pipecat(self) -> None:
        client = _app()
        res = client.get("/health")
        self.assertEqual(res.status_code, 200)
        payload = res.json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["protocol"], "openskydive-v1")
        self.assertNotIn("pipecat", payload)
        self.assertEqual(payload["speech"]["audio_rate"], 24000)

    def test_auth_and_patch_config(self) -> None:
        client = _app()
        self.assertEqual(client.get("/meetings/m1").status_code, 401)
        token = _token()
        headers = {"Authorization": f"Bearer {token}"}
        res = client.get("/meetings/m1", headers=headers)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(client.get("/meetings/m2", headers=headers).status_code, 401)
        patched = client.patch(
            "/meetings/m1",
            json={"effort": "deep", "tts": "off", "language": "en"},
            headers=headers,
        )
        self.assertEqual(patched.status_code, 200, patched.text)
        self.assertEqual(patched.json()["config"]["agent"]["effort"], "deep")
        self.assertEqual(patched.json()["config"]["speech"]["tts"], "off")
        self.assertEqual(patched.json()["config"]["language"], "en")
        bad = client.patch(
            "/meetings/m1", json={"effort": "ultra"}, headers=headers
        )
        self.assertEqual(bad.status_code, 400)

    def test_patch_rejects_engines_that_cannot_be_built(self) -> None:
        # No injected stt/tts: the server builds engines from the config.
        config = MeetingConfig(speech={"stt": "fake:你好", "tts": "off"})
        client = TestClient(create_meeting_app(
            "secret", config=config, backend=FakeAgentBackend()
        ))
        headers = {"Authorization": f"Bearer {_token()}"}
        for body in ({"stt": "nope:x"}, {"tts": "nope:y"}):
            res = client.patch("/meetings/m1", json=body, headers=headers)
            self.assertEqual(res.status_code, 400, res.text)
        current = client.get("/meetings/m1", headers=headers)
        self.assertEqual(current.status_code, 200)
        patched = client.patch(
            "/meetings/m1", json={"tts": "mock"}, headers=headers
        )
        self.assertEqual(patched.status_code, 200, patched.text)
        self.assertEqual(patched.json()["config"]["speech"]["tts"], "mock")
        self.assertEqual(patched.json()["config"]["speech"]["stt"], "fake:你好")

    def test_offer_and_ice_endpoints_are_gone(self) -> None:
        client = _app()
        token = _token()
        headers = {"Authorization": f"Bearer {token}"}
        self.assertEqual(
            client.post("/meetings/m1/offer", json={"sdp": "v=0"},
                        headers=headers).status_code,
            404,
        )
        self.assertEqual(
            client.patch("/meetings/m1/offer", json={"pc_id": "x"},
                         headers=headers).status_code,
            404,
        )


class WebSocketSessionTests(unittest.TestCase):
    def _collect_until_idle(self, ws, *, need_bytes: bool = False) -> tuple[list[dict], list[bytes]]:
        events: list[dict] = []
        media: list[bytes] = []
        seen_final_agent = False
        seen_idle = False
        for _ in range(200):
            message = ws.receive()
            if message["type"] == "websocket.close":
                break
            if message.get("text") is not None:
                event = __import__("json").loads(message["text"])
                events.append(event)
                if (
                    event["type"] == "live.transcript"
                    and event["data"].get("role") == "agent"
                    and event["data"].get("final")
                ):
                    seen_final_agent = True
                if (
                    seen_final_agent
                    and event["type"] == "live.activity"
                    and not event["data"].get("active")
                ):
                    seen_idle = True
                    if not need_bytes or media:
                        break
            elif message.get("bytes") is not None:
                media.append(message["bytes"])
                if seen_idle:
                    break
        return events, media

    def test_text_and_voice_session_over_websocket(self) -> None:
        backend = FakeAgentBackend(script=["第一轮回复。", "第二轮回复。"])
        stt = FakeSTT("语音输入")
        tts = MockTTS()
        app = create_meeting_app(
            "secret",
            config=MeetingConfig(speech={"stt": "fake:语音输入", "tts": "mock"}),
            backend=backend,
            stt=stt,
            tts=tts,
        )
        client = TestClient(app)
        token = _token()
        with client.websocket_connect(f"/v1/session?meeting_token={token}") as ws:
            ws.send_json({"type": "session.create", "data": {}})
            created = ws.receive_json()
            self.assertEqual(created["type"], "session.created")
            self.assertEqual(created["data"]["meeting_id"], "m1")
            state = ws.receive_json()
            self.assertEqual(state["type"], "live.state")
            self.assertTrue(state["data"]["on"])

            ws.send_json({
                "type": "input.text.append", "data": {"text": "文字输入"},
            })
            events, media = self._collect_until_idle(ws, need_bytes=True)
            types = [event["type"] for event in events]
            self.assertIn("live.transcript", types)
            user = [
                event for event in events
                if event["type"] == "live.transcript"
                and event["data"]["role"] == "user"
            ]
            self.assertEqual(user[0]["data"]["modality"], "text")
            self.assertEqual(user[0]["data"]["text"], "文字输入")
            agent_final = [
                event for event in events
                if event["type"] == "live.transcript"
                and event["data"]["role"] == "agent"
                and event["data"]["final"]
            ]
            self.assertEqual(agent_final[0]["data"]["text"], "第一轮回复。")
            self.assertTrue(media)
            kind, _, _, payload = decode_media(media[0])
            self.assertEqual(kind, MEDIA_VOICE_OUT)
            self.assertTrue(payload)

            ws.send_bytes(encode_media(
                MEDIA_AUDIO_IN, time.time(), 1, pcm_tone(0.1)
            ))
            ws.send_json({"type": "input.audio.end", "data": {}})
            events, _ = self._collect_until_idle(ws)
            user = [
                event for event in events
                if event["type"] == "live.transcript"
                and event["data"]["role"] == "user"
            ]
            self.assertEqual(user[0]["data"]["modality"], "voice")
            self.assertEqual(user[0]["data"]["status"], "transcribing")
            self.assertEqual(user[-1]["data"]["text"], "语音输入")
            self.assertEqual(user[-1]["data"]["status"], "done")
            self.assertEqual(len(stt.calls), 1)
            self.assertEqual(tts.spoken, ["第一轮回复。", "第二轮回复。"])

        records = client.get(
            "/meetings/m1/records",
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(records.status_code, 200)
        items = records.json()["records"]
        self.assertEqual(
            [(item["role"], item["modality"]) for item in items],
            [
                ("user", "text"),
                ("agent", "text"),
                ("user", "voice"),
                ("agent", "text"),
            ],
        )

    def test_global_token_runs_session_without_project(self) -> None:
        backend = FakeAgentBackend(script=["你好，只是聊聊。"])
        client = TestClient(create_meeting_app(
            "secret",
            config=MeetingConfig(speech={"stt": "fake:你好", "tts": "off"}),
            backend=backend,
        ))
        token, _ = issue_token(
            "secret", meeting_id="mglobal", project_id="", ttl_seconds=900
        )
        with client.websocket_connect(f"/v1/session?meeting_token={token}") as ws:
            ws.send_json({"type": "session.create", "data": {}})
            created = ws.receive_json()
            self.assertEqual(created["type"], "session.created")
            self.assertEqual(created["data"]["project_id"], "")
            ws.receive_json()  # live.state
            context = ws.receive_json()
            self.assertEqual(context["type"], "workspace.context")
            self.assertEqual(context["data"]["project_id"], "")
            ws.send_json({"type": "input.text.append", "data": {"text": "你好"}})
            events, _ = self._collect_until_idle(ws)
            finals = [
                event for event in events
                if event["type"] == "live.transcript"
                and event["data"]["role"] == "agent"
                and event["data"]["final"]
            ]
            self.assertEqual(finals[0]["data"]["text"], "你好，只是聊聊。")
        self.assertEqual(
            backend.calls[0]["system_prompt"].count("全局会议助手"), 1
        )

    def test_websocket_rejects_bad_token(self) -> None:
        client = _app()
        with self.assertRaises(Exception):
            with client.websocket_connect("/v1/session?meeting_token=bad") as ws:
                ws.receive_json()

    def test_end_meeting_action_closes_websocket_and_ends_session(self) -> None:
        client = _app()
        token = _token()
        headers = {"Authorization": f"Bearer {token}"}
        with client.websocket_connect(f"/v1/session?meeting_token={token}") as ws:
            ws.send_json({"type": "session.create", "data": {}})
            ws.receive_json()  # session.created
            ws.receive_json()  # live.state
            ws.receive_json()  # workspace.context
            ws.send_json({
                "type": "meeting.control",
                "data": {"action": "end_meeting"},
            })
            minutes = ws.receive_json()
            self.assertEqual(minutes["type"], "meeting.minutes")
        ended = client.get("/meetings/m1", headers=headers)
        self.assertEqual(ended.status_code, 410)

    def test_end_endpoint_closes_session(self) -> None:
        client = _app()
        token = _token()
        headers = {"Authorization": f"Bearer {token}"}
        res = client.post("/meetings/m1/end", headers=headers)
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.json()["ok"])

    def test_end_endpoint_closes_the_live_websocket(self) -> None:
        backend = FakeAgentBackend(script=["好的。"])
        client = _app(backend=backend, stt=FakeSTT("你好"), tts=OffTTS())
        token = _token()
        headers = {"Authorization": f"Bearer {token}"}
        with client.websocket_connect(f"/v1/session?meeting_token={token}") as ws:
            ws.send_json({"type": "session.create", "data": {}})
            ws.receive_json()  # session.created
            ws.receive_json()  # live.state
            ws.receive_json()  # workspace.context
            res = client.post("/meetings/m1/end", headers=headers)
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.json()["status"], "ended")
            # The server closes the socket instead of leaving the client
            # attached until its next frame.
            message = ws.receive()
            self.assertEqual(message["type"], "websocket.close")
            self.assertEqual(message["code"], 4410)
        self.assertEqual(backend.calls, [])
        self.assertEqual(client.get("/meetings/m1", headers=headers).status_code, 410)


if __name__ == "__main__":
    unittest.main()
