"""On-demand meeting server launcher and meeting-token auth on main routes."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from miniclaw2.meeting import launcher as launcher_module
from miniclaw2.meeting.launcher import (
    MeetingServerConflict,
    MeetingServerLauncher,
    default_workspace_url,
    meeting_python,
)


def _expected(root: Path, workspace: str) -> str:
    from miniclaw2.meeting.local_config import ensure_join_secret
    from miniclaw2.meeting.token import instance_fingerprint

    return instance_fingerprint(
        ensure_join_secret(root), store_root=root, workspace_url=workspace
    )


def _health(instance: str | None) -> dict:
    payload = {"ok": True, "protocol": "openskydive-v1"}
    if instance is not None:
        payload["instance"] = instance
    return payload


class _LiveProc:
    """Stand-in for a child process this launcher spawned."""

    def __init__(self) -> None:
        self.terminated = False

    def poll(self):
        return 0 if self.terminated else None

    def terminate(self) -> None:
        self.terminated = True

    def wait(self, timeout=None) -> int:
        return 0


class LauncherTests(unittest.TestCase):
    def test_server_with_matching_identity_is_reused_without_spawning(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            workspace = "http://127.0.0.1:8000"
            inst = MeetingServerLauncher(store_root=root, port=9999)
            with mock.patch.object(
                launcher_module, "_probe",
                return_value=_health(_expected(root, workspace)),
            ), mock.patch.object(
                launcher_module.subprocess, "Popen",
                side_effect=AssertionError("must not spawn"),
            ):
                url = inst.ensure_running(workspace_url=workspace)
            self.assertEqual(url, "http://127.0.0.1:9999")

    def test_foreign_server_on_the_port_is_rejected_not_reused(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            inst = MeetingServerLauncher(store_root=root, port=9997)
            for foreign in (
                _health(None),  # an older meeting server without identity
                _health("someone-else"),  # another instance / store / secret
                # Same store and secret, but calling back another main app.
                _health(_expected(root, "http://127.0.0.1:9100")),
            ):
                with mock.patch.object(
                    launcher_module, "_probe", return_value=foreign
                ), mock.patch.object(
                    inst, "_spawn",
                    side_effect=AssertionError("must not spawn"),
                ):
                    with self.assertRaises(MeetingServerConflict):
                        inst.ensure_running(workspace_url="http://127.0.0.1:8000")

    def test_own_stale_child_is_restarted_with_current_identity(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            workspace = "http://127.0.0.1:8123"
            inst = MeetingServerLauncher(store_root=root, port=9996)
            stale = _LiveProc()
            inst._proc = stale  # noqa: SLF001 - a child this launcher spawned
            spawned: list[str] = []
            fresh = _LiveProc()

            def fake_spawn(workspace_url: str) -> None:
                spawned.append(workspace_url)
                inst._proc = fresh  # noqa: SLF001

            answers = iter([
                _health("stale-config"),
                _health(_expected(root, workspace)),
            ])
            with mock.patch.object(
                launcher_module, "_probe", side_effect=lambda _url: next(answers)
            ), mock.patch.object(inst, "_spawn", side_effect=fake_spawn):
                url = inst.ensure_running(workspace_url=workspace)
            self.assertEqual(url, "http://127.0.0.1:9996")
            self.assertTrue(stale.terminated)
            self.assertEqual(spawned, [workspace])

    def test_unhealthy_server_spawns_with_workspace_and_store_args(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            inst = MeetingServerLauncher(store_root=root, port=9998)
            spawned: list[str] = []

            def fake_spawn(workspace_url: str) -> None:
                spawned.append(workspace_url)

            answers = iter([None, _health(_expected(root, "http://127.0.0.1:8123"))])
            with mock.patch.object(
                launcher_module, "_probe", side_effect=lambda _url: next(answers)
            ), mock.patch.object(inst, "_spawn", side_effect=fake_spawn):
                url = inst.ensure_running(workspace_url="http://127.0.0.1:8123")
            self.assertEqual(url, "http://127.0.0.1:9998")
            self.assertEqual(spawned, ["http://127.0.0.1:8123"])

    def test_meeting_app_health_reports_the_launcher_identity(self) -> None:
        from fastapi.testclient import TestClient

        from miniclaw2.meeting.local_config import ensure_join_secret
        from miniclaw2.meeting.server.app import create_meeting_app

        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            workspace = "http://127.0.0.1:8000"
            app = create_meeting_app(
                ensure_join_secret(root),
                store_root=root,
                workspace_url=workspace,
            )
            payload = TestClient(app).get("/health").json()
            self.assertEqual(payload["instance"], _expected(root, workspace))
            self.assertNotIn(ensure_join_secret(root), str(payload))

    def test_workspace_url_and_python_override(self) -> None:
        with mock.patch.dict(
            os.environ,
            {"MINICLAW_MEETING_WORKSPACE_URL": "http://127.0.0.1:9001/"},
            clear=False,
        ):
            self.assertEqual(default_workspace_url(), "http://127.0.0.1:9001")
        with mock.patch.dict(
            os.environ,
            {"MINICLAW_MEETING_PYTHON": "/tmp/custom-python"},
            clear=False,
        ):
            self.assertEqual(meeting_python(), "/tmp/custom-python")


class MeetingBearerAuthTests(unittest.TestCase):
    def test_meeting_routes_accept_valid_join_token_when_passcode_enabled(self) -> None:
        from fastapi.testclient import TestClient

        from miniclaw2 import app as app_module
        from miniclaw2.meeting.local_config import ensure_join_secret
        from miniclaw2.meeting.token import issue_token

        with mock.patch.dict(os.environ, {"MINICLAW_PASSCODE": "1234"}):
            client = TestClient(app_module.create_app())
            root = Path(os.environ["MINICLAW_HOME"])
            secret = ensure_join_secret(root)
            token, _ = issue_token(
                secret, meeting_id="m1", project_id="p1", ttl_seconds=900
            )
            route = "/sessions/p1/meeting/lanes"
            self.assertEqual(client.get(route).status_code, 401)
            self.assertEqual(
                client.get(route, headers={"Authorization": "Bearer bad"}).status_code,
                401,
            )
            # Authorized by bearer, then the nonexistent session is a 404.
            ok = client.get(
                route, headers={"Authorization": f"Bearer {token}"}
            )
            self.assertEqual(ok.status_code, 404)
            # A valid token for another project must not authorize this one.
            other, _ = issue_token(
                secret, meeting_id="m2", project_id="p2", ttl_seconds=900
            )
            self.assertEqual(
                client.get(route, headers={"Authorization": f"Bearer {other}"}).status_code,
                401,
            )
            # A global meeting token (empty project) authorizes any project.
            global_token, _ = issue_token(
                secret, meeting_id="m3", project_id="", ttl_seconds=900
            )
            self.assertEqual(
                client.get(
                    route,
                    headers={"Authorization": f"Bearer {global_token}"},
                ).status_code,
                404,
            )
            self.assertEqual(
                client.get(
                    "/meeting/projects",
                    headers={"Authorization": f"Bearer {global_token}"},
                ).status_code,
                200,
            )
            # Token issuance itself still requires the passcode cookie.
            token_route = "/sessions/p1/meeting/token"
            self.assertEqual(
                client.post(
                    token_route, headers={"Authorization": f"Bearer {token}"}
                ).status_code,
                401,
            )


if __name__ == "__main__":
    unittest.main()
