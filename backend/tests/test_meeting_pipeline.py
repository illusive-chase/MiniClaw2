"""RTVI schema, TurnAwareInjector, speaker tracking, throttle and dry-run."""

from __future__ import annotations

import json
import subprocess
import sys
import unittest

from pydantic import ValidationError

from miniclaw2.meeting.pipeline.injector import TurnAwareInjector
from miniclaw2.meeting.pipeline.speaker import SpeakerTracker
from miniclaw2.meeting.rtvi import parse_client_message, parse_server_event
from miniclaw2.meeting.server.app import create_meeting_app
from miniclaw2.meeting.server.sessions import SessionRegistry
from miniclaw2.meeting.token import TokenError, issue_token


class RtviTests(unittest.TestCase):
    def test_server_event_roundtrip(self) -> None:
        event = parse_server_event({
            "type": "promote.result",
            "node_id": "n1",
            "ok": False,
            "code": "dependencies_not_terminal",
            "message": "waiting",
        })
        self.assertEqual(event.code, "dependencies_not_terminal")
        self.assertEqual(event.model_dump()["type"], "promote.result")

    def test_client_message_roundtrip(self) -> None:
        msg = parse_client_message({
            "type": "lane.focus",
            "lane_id": "l1",
            "selected_node_ids": ["n1"],
            "viewport": {"x": 1.0},
        })
        self.assertEqual(msg.lane_id, "l1")

    def test_unknown_type_and_fields_rejected(self) -> None:
        with self.assertRaises(ValidationError):
            parse_server_event({"type": "workspace.patch_applied"})
        with self.assertRaises(ValidationError):
            parse_client_message({"type": "gate.ack", "gate_id": "g", "allow": True})
        with self.assertRaises(ValidationError):
            parse_client_message({"type": "gate.ack"})


class InjectorTests(unittest.TestCase):
    def test_queues_while_speaking_and_fires_after_quiet(self) -> None:
        injector = TurnAwareInjector(quiet_seconds=0.4)
        injector.note_voice(now=10.0)
        self.assertTrue(injector.enqueue("gate:g1", "gate pending", now=10.1))
        self.assertIsNone(injector.poll(now=10.2))
        self.assertIsNone(injector.poll(now=10.39))
        item = injector.poll(now=10.51)
        self.assertIsNotNone(item)
        self.assertEqual(item.key, "gate:g1")
        self.assertIsNone(injector.poll(now=11.0))

    def test_dedupes_same_key(self) -> None:
        injector = TurnAwareInjector()
        self.assertTrue(injector.enqueue("k", "first", now=1.0))
        self.assertFalse(injector.enqueue("k", "second", now=1.1))
        self.assertEqual(len(injector.pending), 1)
        self.assertIsNotNone(injector.poll(now=2.0))
        # Released keys are not re-announced.
        self.assertFalse(injector.enqueue("k", "third", now=2.1))


class SpeakerTests(unittest.TestCase):
    def test_register_and_anonymous(self) -> None:
        from miniclaw2.meeting.models import ParticipantInfo

        tracker = SpeakerTracker()
        tracker.register(ParticipantInfo(
            speaker_id="s1", speaker_name="Alice", language="en"
        ))
        self.assertEqual(tracker.identify("s1").speaker_name, "Alice")
        guest = tracker.identify("s9", language="ja")
        self.assertEqual(guest.role, "guest")
        self.assertEqual(guest.language, "ja")
        # stable for subsequent lookups
        self.assertEqual(tracker.identify("s9").speaker_name, guest.speaker_name)


class ThrottleTests(unittest.TestCase):
    def test_resize_dhash_dedupe_freshness_and_openai_block(self) -> None:
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("pillow not installed")
        from miniclaw2.meeting.pipeline.throttle import (
            ScreenThrottle,
            dhash,
            hamming,
            resize_to_long_edge,
        )

        image = Image.new("RGB", (2048, 1024), (10, 10, 10))
        resized = resize_to_long_edge(image, 1024)
        self.assertEqual(max(resized.size), 1024)
        self.assertEqual(dhash(resized), dhash(Image.new("RGB", (512, 256), (10, 10, 10))))

        other = Image.new("RGB", (64, 64), (0, 0, 0))
        for x in range(32):
            other.putpixel((x, 0), (255, 255, 255))
        self.assertGreater(hamming(dhash(image), dhash(other)), 0)

        throttle = ScreenThrottle(refresh_seconds=15.0)
        first = throttle.process(image, now=100.0)
        self.assertTrue(first.send)
        second = throttle.process(image, now=101.0)
        self.assertFalse(second.send)
        self.assertEqual(second.reason, "deduped")
        # freshness: same image after refresh goes through again
        third = throttle.process(image, now=120.0)
        self.assertTrue(third.send)
        self.assertIsNotNone(throttle.latest_visual_frame)

        openai = ScreenThrottle(voice_provider="openai_realtime")
        decision = openai.process(image, now=100.0)
        self.assertFalse(decision.send)
        self.assertEqual(decision.reason, "openai_realtime_no_video")
        self.assertIsNotNone(openai.latest_visual_frame)


class ServerTests(unittest.TestCase):
    def test_sessions_registry_token_gating(self) -> None:
        registry = SessionRegistry("secret")
        token, exp = issue_token(
            "secret", meeting_id="m1", project_id="p1", ttl_seconds=60, now=1000
        )
        claims = registry.authorize(token, now=1010)
        session = registry.ensure_for_claims(claims)
        self.assertEqual(session.project_id, "p1")
        with self.assertRaises(TokenError):
            registry.authorize(token, now=2000)

    def test_health_and_auth_over_asgi(self) -> None:
        try:
            from fastapi.testclient import TestClient
        except ImportError:
            self.skipTest("fastapi test client unavailable")
        client = TestClient(create_meeting_app("secret"))
        res = client.get("/health")
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.json()["ok"])
        res = client.get("/meetings/m1")
        self.assertEqual(res.status_code, 401)
        token, _ = issue_token(
            "secret", meeting_id="m1", project_id="p1", ttl_seconds=900
        )
        res = client.get("/meetings/m1", headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(res.status_code, 200)
        res = client.get("/meetings/m2", headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(res.status_code, 401)
        res = client.post(
            "/meetings/m1/offer",
            json={"sdp": "v=0", "type": "offer"},
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertIn(res.status_code, (200, 501))


class CliTests(unittest.TestCase):
    def test_dry_run_prints_config(self) -> None:
        result = subprocess.run(
            [sys.executable, "-m", "miniclaw2.meeting", "--dry-run"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["bind_host"], "127.0.0.1")
        self.assertEqual(payload["bind_port"], 8765)


if __name__ == "__main__":
    unittest.main()
