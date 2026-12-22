"""Start the standalone meeting server on demand from the main application.

The meeting server is a separate process bound to ``127.0.0.1:8765`` by
default (never the human's ``5173``/``8000``). When the UI asks for a meeting
token and nothing healthy answers there, the main app spawns
``python -m miniclaw2.meeting`` and waits for ``/health``. The child is owned
by this object and stopped on shutdown; a server that was already running is
used as-is and never killed.
"""

from __future__ import annotations

import atexit
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener

LOOPBACK_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
_HEALTH_TIMEOUT = 0.6
_START_TIMEOUT = 20.0
_PROXY_FREE = build_opener(ProxyHandler({}))
_RUNTIME_CACHE: dict[str, bool] = {}


def meeting_host() -> str:
    return os.environ.get("MINICLAW_MEETING_HOST", LOOPBACK_HOST)


def meeting_port() -> int:
    raw = os.environ.get("MINICLAW_MEETING_PORT", "")
    if raw:
        try:
            return int(raw)
        except ValueError:
            pass
    return DEFAULT_PORT


def default_workspace_url() -> str:
    """The main app's own HTTP base URL, as seen by the meeting process."""
    override = os.environ.get("MINICLAW_MEETING_WORKSPACE_URL")
    if override:
        return override.rstrip("/")
    port = (
        os.environ.get("MINICLAW2_HOOK_PORT")
        or os.environ.get("MINICLAW2_PORT")
        or "8000"
    )
    return f"http://{LOOPBACK_HOST}:{port}"


def meeting_python() -> str:
    """Interpreter for the meeting process: prefer the repo's venv."""
    override = os.environ.get("MINICLAW_MEETING_PYTHON")
    if override:
        return override
    candidate = Path(__file__).resolve().parents[2] / ".venv" / "bin" / "python"
    if candidate.is_file():
        return str(candidate)
    return sys.executable


def meeting_runtime_available() -> bool:
    """Whether the meeting interpreter has onnx-asr/onnxruntime/numpy."""
    python = meeting_python()
    cached = _RUNTIME_CACHE.get(python)
    if cached is not None:
        return cached
    try:
        result = subprocess.run(
            [python, "-c", "import onnx_asr, onnxruntime, numpy"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=8,
        )
        ok = result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        ok = False
    _RUNTIME_CACHE[python] = ok
    return ok


def _healthy(base_url: str) -> bool:
    try:
        with _PROXY_FREE.open(f"{base_url}/health", timeout=_HEALTH_TIMEOUT) as res:
            if getattr(res, "status", 200) != 200:
                return False
            payload = json.loads(res.read(4096).decode("utf-8"))
            return payload.get("ok") is True and payload.get("protocol") == "openskydive-v1"
    except (OSError, URLError, ValueError, TimeoutError):
        return False


class MeetingServerLauncher:
    """Lazily starts and owns one meeting-server child process."""

    def __init__(
        self,
        *,
        store_root: Path,
        host: str | None = None,
        port: int | None = None,
        log_path: Path | None = None,
    ) -> None:
        self.store_root = Path(store_root)
        self.host = host or meeting_host()
        self.port = int(port or meeting_port())
        self.log_path = log_path or (self.store_root / "cache" / "meeting-server.log")
        self._proc: subprocess.Popen[bytes] | None = None
        self._lock = threading.Lock()
        atexit.register(self.stop)

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    @property
    def ws_url(self) -> str:
        return f"ws://{self.host}:{self.port}/v1/session"

    def ensure_running(self, *, workspace_url: str | None = None) -> str:
        """Return the base URL, spawning the meeting server if needed."""
        with self._lock:
            if _healthy(self.base_url):
                return self.base_url
            if self._proc is None or self._proc.poll() is not None:
                self._spawn(workspace_url or default_workspace_url())
            deadline = time.monotonic() + _START_TIMEOUT
            while time.monotonic() < deadline:
                if _healthy(self.base_url):
                    return self.base_url
                if self._proc is not None and self._proc.poll() is not None:
                    break
                time.sleep(0.1)
            exit_code = self._proc.poll() if self._proc is not None else None
            self.stop()
            tail = self._log_tail()
            detail = f" (exit {exit_code})" if exit_code is not None else ""
            if tail:
                detail += f": {tail}"
            raise RuntimeError(
                f"meeting server did not become healthy at {self.base_url}{detail}"
            )

    def _spawn(self, workspace_url: str) -> None:
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            log = self.log_path.open("ab")
        except OSError:
            log = subprocess.DEVNULL  # type: ignore[assignment]
        argv = [
            meeting_python(),
            "-m",
            "miniclaw2.meeting",
            "--host",
            self.host,
            "--port",
            str(self.port),
            "--store-root",
            str(self.store_root),
            "--workspace-url",
            workspace_url,
        ]
        try:
            self._proc = subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                cwd=str(Path(__file__).resolve().parents[2]),
            )
        except OSError as exc:
            raise RuntimeError(f"cannot start meeting server: {exc}") from exc
        finally:
            if log is not subprocess.DEVNULL:
                log.close()

    def _log_tail(self) -> str:
        try:
            data = self.log_path.read_bytes()[-600:]
            return data.decode("utf-8", errors="replace").strip().replace("\n", " | ")
        except OSError:
            return ""

    def stop(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None or proc.poll() is not None:
            return
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
                proc.wait(timeout=2)
            except Exception:  # noqa: BLE001 - best effort on shutdown
                pass
        except Exception:  # noqa: BLE001
            pass


__all__ = [
    "MeetingServerLauncher",
    "default_workspace_url",
    "meeting_host",
    "meeting_port",
    "meeting_python",
    "meeting_runtime_available",
]
