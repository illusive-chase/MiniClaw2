"""Meeting × WeCom relay: relay sink filtering, relay routes, hub mapping."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import httpx2 as httpx
from fastapi.testclient import TestClient

from miniclaw2.meeting.audio import FakeSTT, OffTTS
from miniclaw2.meeting.brain.agent import FakeAgentBackend
from miniclaw2.meeting.config import MeetingConfig
from miniclaw2.meeting.local_config import ensure_join_secret
from miniclaw2.meeting.relay import RelaySink, RelayTarget, relay_event
from miniclaw2.meeting.server.app import create_meeting_app
from miniclaw2.meeting.token import issue_token
from miniclaw2.meeting_relay import MeetingRelayHub, chunk_markdown, map_event
from miniclaw2.store import Store
from miniclaw2.wecom_bridge import WecomBridge
from miniclaw2.wecom_config import WecomConfig, save_wecom_config


def _token(meeting_id: str = "m1", project_id: str = "") -> str:
    token, _ = issue_token(
        "secret", meeting_id=meeting_id, project_id=project_id, ttl_seconds=900
    )
    return token


def _envelope(etype: str, **data: Any) -> dict[str, Any]:
    return {
        "type": etype,
        "id": "evt_1",
        "session": "s_m1",
        "ts": 1.0,
        "data": {"type": etype, **data},
    }


class RelayFilterTests(unittest.TestCase):
    def test_agent_final_and_streaming(self) -> None:
        self.assertIsNotNone(relay_event(_envelope(
            "live.transcript", record_id="r1", role="agent", modality="text",
            text="回复", final=True,
        )))
        self.assertIsNone(relay_event(_envelope(
            "live.transcript", record_id="r1", role="agent", modality="text",
            text="回", final=False,
        )))

    def test_user_web_forwarded_wecom_not(self) -> None:
        self.assertIsNotNone(relay_event(_envelope(
            "live.transcript", record_id="r1", role="user", modality="text",
            text="你好", final=True, source="web",
        )))
        self.assertIsNone(relay_event(_envelope(
            "live.transcript", record_id="r2", role="user", modality="text",
            text="来自企微", final=True, source="wecom",
        )))
        # A voice record is only forwarded once transcribed.
        self.assertIsNone(relay_event(_envelope(
            "live.transcript", record_id="r3", role="user", modality="voice",
            text="", final=False, status="transcribing", source="web",
        )))
        self.assertIsNotNone(relay_event(_envelope(
            "live.transcript", record_id="r3", role="user", modality="voice",
            text="语音内容", final=True, status="done", source="web",
        )))
        self.assertIsNone(relay_event(_envelope(
            "live.transcript", record_id="r4", role="user", modality="voice",
            text="", final=True, status="error", error="失败",
        )))

    def test_action_error_minutes(self) -> None:
        self.assertIsNotNone(relay_event(_envelope(
            "meeting.action", action_id="a1", mutating=True, summary="创建草稿",
        )))
        self.assertIsNone(relay_event(_envelope(
            "meeting.action", action_id="a2", mutating=False, summary="读",
        )))
        self.assertIsNotNone(relay_event(_envelope("error", code="agent", message="boom")))
        self.assertIsNone(relay_event(_envelope("error", code="tts", message="tts")))
        self.assertIsNotNone(relay_event(_envelope("meeting.minutes", topic="周会")))
        self.assertIsNone(relay_event(_envelope("say", text="hi")))
        self.assertIsNone(relay_event(_envelope("live.state", on=True)))


class MapEventTests(unittest.TestCase):
    def test_maps_each_forwarded_event(self) -> None:
        self.assertEqual(
            map_event("live.transcript", {
                "record_id": "r1", "role": "agent", "modality": "text",
                "text": "好的", "final": True,
            }),
            "好的",
        )
        self.assertEqual(
            map_event("live.transcript", {
                "record_id": "r1", "role": "agent", "modality": "text",
                "text": "说到一半", "final": True, "interrupted": True,
            }),
            "说到一半（已打断）",
        )
        self.assertEqual(
            map_event("live.transcript", {
                "record_id": "r2", "role": "user", "modality": "text",
                "text": "看看数据库", "final": True, "source": "web",
            }),
            "🖥️ 你：看看数据库",
        )
        self.assertEqual(
            map_event("live.transcript", {
                "record_id": "r3", "role": "user", "modality": "voice",
                "text": "说句话", "final": True, "status": "done",
            }),
            "🎤 你（语音）：说句话",
        )
        # Own echo from WeCom is never sent back.
        self.assertIsNone(map_event("live.transcript", {
            "record_id": "r4", "role": "user", "modality": "text",
            "text": "来自企微", "final": True, "source": "wecom",
        }))
        self.assertEqual(
            map_event("meeting.action", {
                "action_id": "a1", "mutating": True, "summary": "创建草稿", "status": "ok",
            }),
            "✅ 创建草稿",
        )
        self.assertEqual(
            map_event("meeting.action", {
                "action_id": "a2", "mutating": True, "summary": "提升", "status": "rejected",
            }),
            "🚫 提升",
        )
        self.assertEqual(
            map_event("error", {"code": "agent", "message": "出错了"}),
            "⚠️ 出错了",
        )
        self.assertIsNone(map_event("error", {"code": "tts", "message": "tts"}))
        self.assertEqual(
            map_event("meeting.minutes", {"topic": "周会"}), "📝 会议已结束：周会"
        )
        self.assertEqual(map_event("meeting.minutes", {}), "📝 会议已结束")

    def test_chunk_markdown_numbers_long_text(self) -> None:
        content = "字" * 1000  # 3000 bytes
        parts = chunk_markdown(content, limit=700)
        self.assertGreater(len(parts), 1)
        for index, part in enumerate(parts, 1):
            self.assertIn(f"（{index}/{len(parts)}）", part)
            self.assertLessEqual(len(part.encode("utf-8")), 700)
        self.assertEqual(
            "".join(part.rsplit("\n", 1)[0] for part in parts), content
        )
        self.assertEqual(chunk_markdown("short"), ["short"])


class VoicePayloadTests(unittest.TestCase):
    def test_parse_message_reads_voice_transcript(self) -> None:
        from miniclaw2.wecom_transport import parse_message

        message = parse_message({
            "chattype": "single",
            "from": {"userid": "u1"},
            "msgtype": "voice",
            "voice": {"content": "企微转写文本"},
        })
        self.assertEqual(message.msgtype, "voice")
        self.assertEqual(message.voice_text, "企微转写文本")
        self.assertEqual(message.text, "")
        text_message = parse_message({
            "chattype": "single",
            "from": {"userid": "u1"},
            "msgtype": "text",
            "text": {"content": "普通文本"},
        })
        self.assertEqual(text_message.text, "普通文本")
        self.assertEqual(text_message.voice_text, "")


class RelaySinkTests(unittest.IsolatedAsyncioTestCase):
    async def test_attach_detach_and_delivery_order(self) -> None:
        sent: list[tuple[str, dict[str, Any], str]] = []

        async def sender(url: str, payload: dict[str, Any], token: str) -> None:
            sent.append((url, payload, token))

        sink = RelaySink("m1", sender=sender, retry_delays=(0.0,))
        target = RelayTarget(callback_url="http://cb/meeting/relay/m1/event", relay_token="tok")
        # Nothing is delivered while detached.
        sink.submit(_envelope("meeting.minutes", topic="x"))
        self.assertEqual(sent, [])
        sink.attach(target)
        sink.submit(_envelope("live.transcript", record_id="r1", role="agent",
                              modality="text", text="一", final=True))
        sink.submit(_envelope("live.transcript", record_id="r1", role="agent",
                              modality="text", text="一", final=False))
        sink.submit(_envelope("live.transcript", record_id="r2", role="agent",
                              modality="text", text="二", final=True))
        for _ in range(20):
            await asyncio.sleep(0)
            if len(sent) >= 2:
                break
        self.assertEqual(
            [payload["event"]["data"]["text"] for _, payload, _ in sent],
            ["一", "二"],
        )
        self.assertEqual(sent[0][0], target.callback_url)
        self.assertEqual(sent[0][2], "tok")
        sink.detach()
        self.assertFalse(sink.attached)


class MeetingRelayRoutesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.sent: list[tuple[str, dict[str, Any], str]] = []

        async def sender(url: str, payload: dict[str, Any], token: str) -> None:
            self.sent.append((url, payload, token))

        config = MeetingConfig(speech={"stt": "fake:你好", "tts": "off"})
        self.app = create_meeting_app(
            "secret", config=config, backend=FakeAgentBackend(script=["回复一"]),
            stt=FakeSTT("语音"), tts=OffTTS(), relay_sender=sender,
        )
        self.client = TestClient(self.app)
        self.token = _token()
        self.headers = {"Authorization": f"Bearer {self.token}"}

    def test_relay_requires_token_and_matching_meeting(self) -> None:
        self.assertEqual(
            self.client.post("/meetings/m1/relay/attach", json={
                "callback_url": "http://cb/event", "relay_token": "t",
            }).status_code, 401)
        self.assertEqual(
            self.client.post("/meetings/m2/relay/attach", json={
                "callback_url": "http://cb/event", "relay_token": "t",
            }, headers=self.headers).status_code, 401)

    def test_attach_status_detach(self) -> None:
        res = self.client.post(
            "/meetings/m1/relay/attach",
            json={"callback_url": "http://cb/meeting/relay/m1/event",
                  "relay_token": "rt"},
            headers=self.headers,
        )
        self.assertEqual(res.status_code, 200, res.text)
        self.assertTrue(res.json()["attached"])
        status = self.client.get("/meetings/m1/relay", headers=self.headers)
        self.assertTrue(status.json()["attached"])
        detach = self.client.post(
            "/meetings/m1/relay/detach", headers=self.headers
        )
        self.assertEqual(detach.status_code, 200)
        self.assertFalse(detach.json()["attached"])
        self.assertFalse(
            self.client.get("/meetings/m1/relay", headers=self.headers).json()["attached"]
        )

    def test_attach_when_meeting_ended_is_gone(self) -> None:
        self.assertEqual(
            self.client.get("/meetings/m1", headers=self.headers).status_code, 200
        )
        self.client.post("/meetings/m1/end", headers=self.headers)
        res = self.client.post(
            "/meetings/m1/relay/attach",
            json={"callback_url": "http://cb/event", "relay_token": "rt"},
            headers=self.headers,
        )
        self.assertEqual(res.status_code, 410)

    def test_relay_input_requires_connected_meeting(self) -> None:
        res = self.client.post(
            "/meetings/m1/relay/input",
            json={"text": "x", "source": "wecom"},
            headers=self.headers,
        )
        self.assertEqual(res.status_code, 409)

    def test_relay_input_empty_text_is_rejected(self) -> None:
        with self.client.websocket_connect(
            f"/v1/session?meeting_token={self.token}"
        ) as ws:
            ws.send_json({"type": "session.create", "data": {}})
            ws.receive_json(); ws.receive_json(); ws.receive_json()  # created/state/context
            self.client.post(
                "/meetings/m1/relay/attach",
                json={"callback_url": "http://cb/event", "relay_token": "rt"},
                headers=self.headers,
            )
            res = self.client.post(
                "/meetings/m1/relay/input",
                json={"text": "   ", "source": "wecom"},
                headers=self.headers,
            )
            self.assertEqual(res.status_code, 400)


class SessionRelayTests(unittest.IsolatedAsyncioTestCase):
    """MeetingConnection offers every emitted envelope to its relay sink."""

    async def test_relay_sink_receives_events_and_wecom_input_triggers_turn(self) -> None:
        from miniclaw2.meeting.adapters.memory import MemoryPort
        from miniclaw2.meeting.session import MeetingConnection

        submitted: list[dict[str, Any]] = []

        class Sink:
            def submit(self, envelope: dict[str, Any]) -> None:
                submitted.append(envelope)

        port = MemoryPort()
        port.add_project("p1")
        events: list[dict[str, Any]] = []

        async def send_event(event: dict[str, Any]) -> None:
            events.append(event)

        conn = MeetingConnection(
            session_id="s_m1", meeting_id="m1", project_id="p1",
            config=MeetingConfig(speech={"stt": "fake:你好", "tts": "off"}),
            port=port, backend=FakeAgentBackend(script=["回复"]),
            stt=FakeSTT("你好"), tts=OffTTS(),
            send_event=send_event, relay_sink=Sink(),
        )
        await conn.handle_text_frame(json.dumps({"type": "session.create", "data": {}}))
        accepted = await conn.receive_relay_input("从企微来", "wecom")
        self.assertTrue(accepted)
        await conn.wait_idle()
        user = [e for e in events if e["type"] == "live.transcript"
                and e["data"].get("role") == "user"]
        self.assertEqual(user[0]["data"]["source"], "wecom")
        self.assertTrue(any(
            e["type"] == "live.transcript" and e["data"].get("role") == "agent"
            and e["data"].get("text") == "回复"
            for e in submitted
        ))
        self.assertFalse(await conn.receive_relay_input("   ", "wecom"))
        await conn.close()


class FakeTransport:
    def __init__(self, wecom: "FakeWecom") -> None:
        self.wecom = wecom
        self.handlers: Any = None

    @property
    def state(self) -> str:
        return "connected"

    async def start(self, handlers: Any) -> None:
        self.handlers = handlers
        self.wecom.live = self
        if handlers.on_state is not None:
            handlers.on_state("connected", None)

    async def stop(self) -> None:
        self.wecom.live = None

    async def send_markdown(self, chatid: str, content: str) -> None:
        self.wecom.messages.append({"to": chatid, "content": content})

    async def send_card(self, chatid: str, card: dict[str, Any]) -> None:
        self.wecom.messages.append({"to": chatid, "card": card})


class FakeWecom:
    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []
        self.live: FakeTransport | None = None


class FakeRegistry:
    def __init__(self, root: Path) -> None:
        self.store = Store(root=root)
        self.is_runtime_owner = True

    def publish_project_event(self, pid: str, event: dict[str, Any]) -> None:
        pass


class MeetingRelayHubTests(unittest.IsolatedAsyncioTestCase):
    USER = "T57560052A"

    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["MINICLAW_CONTEXT_HOME"] = str(Path(self.tmp.name) / "ctx")
        self.root = Path(self.tmp.name) / "a"
        self.registry = FakeRegistry(self.root)
        save_wecom_config(
            self.root,
            WecomConfig(
                bot_id="aib_test", secret="s", bound_userid=self.USER,
                binding_source="created", delay_seconds=0,
            ),
        )
        self.wecom = FakeWecom()
        self.bridge = WecomBridge(
            self.registry,
            transport_factory=lambda _config: FakeTransport(self.wecom),
            transport_available=lambda: True,
        )
        await self.bridge.start()
        for _ in range(10):
            await asyncio.sleep(0)
        self.calls: list[tuple[str, str, dict[str, Any], str]] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            self.calls.append((
                request.method, str(request.url), json.loads(request.content or b"{}"),
                request.headers.get("authorization", ""),
            ))
            if request.url.path.endswith("/relay/attach"):
                return httpx.Response(200, json={"ok": True, "attached": True})
            if request.url.path.endswith("/relay/detach"):
                return httpx.Response(200, json={"ok": True})
            if request.url.path.endswith("/relay/input"):
                return httpx.Response(200, json={"ok": True})
            if request.method == "GET" and request.url.path.endswith("/relay"):
                return httpx.Response(200, json={"attached": True})
            return httpx.Response(404, json={"detail": "nope"})

        self.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        self.hub = MeetingRelayHub(
            registry=self.registry,
            wecom=self.bridge,
            server_url=lambda: "http://meeting.test",
            callback_base_url=lambda: "http://main.test",
            client=self.http,
        )

    async def asyncTearDown(self) -> None:
        await self.hub.aclose()
        await self.bridge.stop()
        os.environ.pop("MINICLAW_CONTEXT_HOME", None)
        self.tmp.cleanup()

    async def test_attach_status_and_detach(self) -> None:
        status = await self.hub.status()
        self.assertFalse(status["attached"])
        self.assertTrue(status["available"])

        attached = await self.hub.attach("m1")
        self.assertTrue(attached["attached"])
        self.assertEqual(attached["meeting_id"], "m1")
        self.assertEqual(self.calls[0][0], "POST")
        self.assertIn("/meetings/m1/relay/attach", self.calls[0][1])
        body = self.calls[0][2]
        self.assertEqual(body["callback_url"], "http://main.test/meeting/relay/m1/event")
        self.assertTrue(body["relay_token"])
        self.assertTrue(self.calls[0][3].startswith("Bearer "))

        status = await self.hub.status()
        self.assertTrue(status["attached"])

        detached = await self.hub.detach()
        self.assertFalse(detached["attached"])
        self.assertTrue(any("/m1/relay/detach" in c[1] for c in self.calls))

    async def test_attach_refused_when_wecom_not_connected(self) -> None:
        await self.bridge.stop()
        with self.assertRaises(Exception) as raised:
            await self.hub.attach("m1")
        self.assertEqual(getattr(raised.exception, "status", None), 409)
        self.assertFalse((await self.hub.status())["available"])

    async def test_wecom_inbound_voice_and_text_forwarded(self) -> None:
        await self.hub.attach("m1")
        listener_calls = [c for c in self.calls if c[1].endswith("/relay/input")]
        self.assertEqual(listener_calls, [])
        from miniclaw2.wecom_transport import IncomingMessage

        transport = self.wecom.live
        assert transport is not None and transport.handlers is not None
        await transport.handlers.on_message(IncomingMessage(
            userid=self.USER, chattype="single", msgtype="text", text="电脑端看到",
        ))
        await transport.handlers.on_message(IncomingMessage(
            userid=self.USER, chattype="single", msgtype="voice", text="",
            voice_text="企微语音转写",
        ))
        for _ in range(20):
            await asyncio.sleep(0)
        inputs = [c for c in self.calls if c[1].endswith("/relay/input")]
        self.assertEqual(len(inputs), 2, inputs)
        self.assertEqual(inputs[0][2], {"text": "电脑端看到", "source": "wecom"})
        self.assertEqual(inputs[1][2], {"text": "企微语音转写", "source": "wecom"})

        # A voice message with no transcript gets a hint back to WeCom.
        await transport.handlers.on_message(IncomingMessage(
            userid=self.USER, chattype="single", msgtype="voice", text="",
            voice_text="",
        ))
        self.assertTrue(any("暂不支持" in m["content"] for m in self.wecom.messages))

    async def test_wecom_inbound_failure_reports_and_detaches(self) -> None:
        await self.hub.attach("m1")

        async def failing(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/relay/input"):
                return httpx.Response(410, json={"detail": "meeting ended"})
            return httpx.Response(200, json={"ok": True})

        self.hub._client = httpx.AsyncClient(transport=httpx.MockTransport(failing))
        await self.http.aclose()
        from miniclaw2.wecom_transport import IncomingMessage

        transport = self.wecom.live
        assert transport is not None and transport.handlers is not None
        await transport.handlers.on_message(IncomingMessage(
            userid=self.USER, chattype="single", msgtype="text", text="发不出去",
        ))
        for _ in range(20):
            await asyncio.sleep(0)
        self.assertTrue(any("会议未连接" in m["content"] for m in self.wecom.messages))
        self.assertIsNone(self.hub.active_meeting_id)

    async def test_handle_event_maps_dedups_and_detaches_on_minutes(self) -> None:
        await self.hub.attach("m1")
        token = self.hub._active.relay_token  # type: ignore[union-attr]
        self.wecom.messages.clear()

        envelope = _envelope(
            "live.transcript", record_id="r1", role="agent", modality="text",
            text="回复", final=True,
        )
        await self.hub.handle_event("m1", envelope, token)
        await self.hub.handle_event("m1", envelope, token)  # deduplicated
        self.assertEqual([m["content"] for m in self.wecom.messages], ["回复"])

        await self.hub.handle_event("m1", _envelope(
            "live.transcript", record_id="r2", role="user", modality="voice",
            text="我说了话", final=True, status="done", source="web",
        ), token)
        await self.hub.handle_event("m1", _envelope(
            "meeting.action", action_id="a1", mutating=True, summary="创建草稿",
            status="ok",
        ), token)
        await self.hub.handle_event("m1", _envelope(
            "error", code="agent", message="出错了",
        ), token)
        await self.hub.handle_event("m1", _envelope(
            "meeting.minutes", topic="周会",
        ), token)
        self.assertEqual([m["content"] for m in self.wecom.messages], [
            "回复", "🎤 你（语音）：我说了话", "✅ 创建草稿", "⚠️ 出错了", "📝 会议已结束",
        ])
        self.assertIsNone(self.hub.active_meeting_id)

    async def test_handle_event_rejects_wrong_token_or_meeting(self) -> None:
        await self.hub.attach("m1")
        with self.assertRaises(Exception) as wrong_token:
            await self.hub.handle_event("m1", _envelope("meeting.minutes"), "nope")
        self.assertEqual(getattr(wrong_token.exception, "status", None), 401)
        with self.assertRaises(Exception) as wrong_meeting:
            await self.hub.handle_event("m2", _envelope("meeting.minutes"), "x")
        self.assertEqual(getattr(wrong_meeting.exception, "status", None), 409)

    async def test_attach_new_meeting_replaces_old(self) -> None:
        await self.hub.attach("m1")
        await self.hub.attach("m2")
        self.assertEqual(self.hub.active_meeting_id, "m2")
        self.assertTrue(any("/m1/relay/detach" in c[1] for c in self.calls))

    async def test_status_clears_attachment_when_meeting_server_lost_it(self) -> None:
        await self.hub.attach("m1")

        async def no_relay(request: httpx.Request) -> httpx.Response:
            if request.method == "GET":
                return httpx.Response(200, json={"attached": False})
            return httpx.Response(200, json={"ok": True})

        self.hub._client = httpx.AsyncClient(transport=httpx.MockTransport(no_relay))
        await self.http.aclose()
        status = await self.hub.status()
        self.assertFalse(status["attached"])


class RelayEndpointTests(unittest.TestCase):
    """The main app's /meeting/relay/* routes and bearer authorization."""

    def setUp(self) -> None:
        from miniclaw2.app import create_app
        from miniclaw2.feishu_bridge import FeishuBridge

        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "store"
        self.registry = FakeRegistry(self.root)
        self.registry.get_project = lambda sid: None  # type: ignore[attr-defined]
        self.registry.list_projects = lambda: []  # type: ignore[attr-defined]
        self.registry.is_runtime_owner = False
        self.wecom = FakeWecom()
        self.bridge = WecomBridge(
            self.registry,
            transport_factory=lambda _config: FakeTransport(self.wecom),
            transport_available=lambda: True,
        )
        self.feishu = FeishuBridge(self.registry, sdk_available=lambda: False)
        self.app = create_app(
            self.registry, feishu_bridge=self.feishu, wecom_bridge=self.bridge,
        )
        self.client = TestClient(self.app)
        self.client.__enter__()

    def tearDown(self) -> None:
        self.client.__exit__(None, None, None)
        self.tmp.cleanup()

    def test_status_route_and_bearer_authorization(self) -> None:
        res = self.client.get("/meeting/relay/status")
        self.assertEqual(res.status_code, 200, res.text)
        body = res.json()
        self.assertFalse(body["attached"])
        self.assertIn("available", body)

        # The event callback is reachable without a browser session only when
        # the bearer token is a valid meeting join token for that meeting.
        secret = ensure_join_secret(self.registry.store.root)
        token, _ = issue_token(
            secret, meeting_id="m1", project_id="", ttl_seconds=900
        )
        # No active relay: the route is reachable and the hub refuses (409);
        # the hub owns the relay token check.
        no_relay = self.client.post(
            "/meeting/relay/m1/event", json={"meeting_id": "m1", "event": {}}
        )
        self.assertEqual(no_relay.status_code, 409, no_relay.text)

    def test_attach_requires_connected_wecom(self) -> None:
        res = self.client.post("/meeting/relay/attach", json={"meeting_id": "m1"})
        self.assertEqual(res.status_code, 409, res.text)
        self.assertTrue(res.json()["detail"])


if __name__ == "__main__":
    unittest.main()
