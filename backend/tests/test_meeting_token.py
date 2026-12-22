"""Meeting tokens, local secrets, sync exclusions and import isolation."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from miniclaw2.meeting.local_config import (
    ensure_join_secret,
    load_meeting_local,
    meeting_local_path,
)
from miniclaw2.meeting.token import (
    TokenError,
    issue_token,
    sign_token,
    verify_token,
)
from miniclaw2.migrations.inventory import EXCLUDED_ROOTS, IGNORED_PATTERNS


class MeetingTokenTests(unittest.TestCase):
    def test_sign_and_verify_roundtrip(self) -> None:
        token, exp = issue_token(
            "secret", meeting_id="m1", project_id="p1", ttl_seconds=60, now=1000
        )
        claims = verify_token("secret", token, now=1010)
        self.assertEqual(claims.meeting_id, "m1")
        self.assertEqual(claims.project_id, "p1")
        self.assertAlmostEqual(claims.exp, exp)

    def test_expired_token_rejected(self) -> None:
        token, _ = issue_token(
            "secret", meeting_id="m1", project_id="p1", ttl_seconds=60, now=1000
        )
        with self.assertRaises(TokenError):
            verify_token("secret", token, now=1061)

    def test_cross_project_and_cross_meeting_rejected(self) -> None:
        token, _ = issue_token(
            "secret", meeting_id="m1", project_id="p1", ttl_seconds=60, now=1000
        )
        with self.assertRaises(TokenError):
            verify_token("secret", token, now=1010, project_id="p2")
        with self.assertRaises(TokenError):
            verify_token("secret", token, now=1010, meeting_id="m2")

    def test_global_token_has_empty_project_and_matches_any_project(self) -> None:
        token, _ = issue_token(
            "secret", meeting_id="mg", project_id="", ttl_seconds=60, now=1000
        )
        claims = verify_token("secret", token, now=1010)
        self.assertEqual(claims.project_id, "")
        self.assertEqual(
            verify_token("secret", token, now=1010, project_id="p1").meeting_id,
            "mg",
        )

    def test_wrong_secret_and_tampering_rejected(self) -> None:
        token, _ = issue_token(
            "secret", meeting_id="m1", project_id="p1", ttl_seconds=60, now=1000
        )
        with self.assertRaises(TokenError):
            verify_token("other", token, now=1010)
        payload, signature = token.split(".", 1)
        with self.assertRaises(TokenError):
            verify_token("secret", payload + "." + signature[:-1] + "x", now=1010)
        with self.assertRaises(TokenError):
            verify_token("secret", "not-a-token", now=1010)

    def test_sign_requires_secret(self) -> None:
        with self.assertRaises(TokenError):
            sign_token("", meeting_id="m", project_id="p", exp=1)

    def test_join_secret_created_once_and_persisted(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            first = ensure_join_secret(root)
            self.assertTrue(first)
            self.assertEqual(ensure_join_secret(root), first)
            self.assertEqual(load_meeting_local(root).join_secret, first)
            self.assertTrue(meeting_local_path(root).exists())
            self.assertEqual(meeting_local_path(root).stat().st_mode & 0o777, 0o600)

    def test_meeting_local_never_syncs(self) -> None:
        self.assertIn("meeting.local.json", EXCLUDED_ROOTS)
        self.assertIn("/meeting.local.json", IGNORED_PATTERNS)


class ImportIsolationTests(unittest.TestCase):
    def test_import_meeting_uses_no_pipecat(self) -> None:
        code = (
            "import sys; import miniclaw2.meeting; "
            "import miniclaw2.meeting.adapters.memory; "
            "import miniclaw2.meeting.audio; "
            "import miniclaw2.meeting.brain.coordinator; "
            "import miniclaw2.meeting.protocol; "
            "import miniclaw2.meeting.session; "
            "import miniclaw2.meeting.server.app; "
            "assert 'pipecat' not in sys.modules, 'pipecat should be gone'; "
            "print('ok')"
        )
        result = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "ok")

    def test_meeting_extra_has_no_pipecat(self) -> None:
        pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
        text = pyproject.read_text(encoding="utf-8")
        self.assertNotIn("pipecat", text)
        self.assertNotIn("pillow", text.split("[project.optional-dependencies]", 1)[1])

    def test_meeting_does_not_import_registry(self) -> None:
        code = (
            "import sys; import miniclaw2.meeting, miniclaw2.meeting.adapters.http, "
            "miniclaw2.meeting.adapters.memory, miniclaw2.meeting.brain.coordinator, "
            "miniclaw2.meeting.brain.agent, miniclaw2.meeting.brain.tools, "
            "miniclaw2.meeting.session, miniclaw2.meeting.server.app; "
            "assert 'miniclaw2.registry' not in sys.modules; print('ok')"
        )
        result = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "ok")


if __name__ == "__main__":
    unittest.main()
