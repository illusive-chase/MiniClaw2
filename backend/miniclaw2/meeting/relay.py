"""WeCom meeting relay: forward selected meeting events to the main app.

The meeting process stays the only owner of the meeting WebSocket, so the
WeCom relay does not take a client slot. Instead the main app registers a
callback target per meeting (``/meetings/{id}/relay/attach``); every server
event a connection emits is offered to :class:`RelaySink`, which filters it
down to what a WeCom reader needs and posts it in order over HTTP.

Delivery never blocks the meeting: events are queued and a single worker
posts them with bounded retries. A failed event is logged and dropped.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

try:  # the repo's test stack ships httpx2 under this import name
    import httpx2 as _httpx
except ImportError:  # pragma: no cover - fallback for a plain httpx install
    import httpx as _httpx  # type: ignore[no-redef]

#: Retry delays for one event; after these the event is dropped.
RELAY_RETRY_DELAYS = (1.0, 3.0, 9.0)
RELAY_TIMEOUT_SECONDS = 10.0

Sender = Callable[[str, dict[str, Any], str], Awaitable[None]]


@dataclass(frozen=True)
class RelayTarget:
    callback_url: str
    relay_token: str


def relay_event(envelope: dict[str, Any]) -> dict[str, Any] | None:
    """The envelope if a WeCom reader should see it, else ``None``.

    Only final, meaningful records cross: final agent replies (including
    interrupted ones), final web-side user inputs (never a ``wecom`` input,
    which would echo back), mutating agent actions, non-TTS errors and the
    closing minutes.
    """
    etype = envelope.get("type")
    data = envelope.get("data")
    if not isinstance(data, dict):
        return None
    if etype == "live.transcript":
        if not data.get("final"):
            return None
        if data.get("status") == "error":
            return None
        role = data.get("role")
        if role == "agent":
            return envelope
        if role != "user":
            return None
        if data.get("source") == "wecom":
            return None
        if data.get("modality") == "voice" and data.get("status") != "done":
            return None
        if not str(data.get("text") or "").strip():
            return None
        return envelope
    if etype == "meeting.action":
        return envelope if data.get("mutating") else None
    if etype == "error":
        return None if data.get("code") == "tts" else envelope
    if etype == "meeting.minutes":
        return envelope
    return None


class _HttpSender:
    """POST one relay event to the main app with its relay token."""

    def __init__(self) -> None:
        self._client: Any = None

    async def __call__(self, url: str, payload: dict[str, Any], token: str) -> None:
        if self._client is None:
            self._client = _httpx.AsyncClient(timeout=RELAY_TIMEOUT_SECONDS)
        response = await self._client.post(
            url,
            json=payload,
            headers={"Authorization": f"Bearer {token}"},
        )
        if response.status_code >= 400:
            raise RuntimeError(f"relay POST {url} -> {response.status_code}: {response.text[:200]}")

    async def aclose(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            await client.aclose()


class RelaySink:
    """Ordered, non-blocking forwarder of one meeting's relayed events."""

    def __init__(
        self,
        meeting_id: str,
        *,
        sender: Sender | None = None,
        retry_delays: tuple[float, ...] = RELAY_RETRY_DELAYS,
    ) -> None:
        self.meeting_id = meeting_id
        self._sender: Sender = sender if sender is not None else _HttpSender()
        self._owns_sender = sender is None
        self._retry_delays = retry_delays
        self._target: RelayTarget | None = None
        self._queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._worker: asyncio.Task[None] | None = None

    @property
    def attached(self) -> bool:
        return self._target is not None

    @property
    def target(self) -> RelayTarget | None:
        return self._target

    def attach(self, target: RelayTarget) -> None:
        self._target = target

    def detach(self) -> None:
        self._target = None

    def submit(self, envelope: dict[str, Any]) -> None:
        """Offer one emitted envelope; never raises, never blocks."""
        forwarded = relay_event(envelope)
        if forwarded is None or self._target is None:
            return
        self._queue.put_nowait(forwarded)
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(
                self._run(), name=f"meeting-relay-{self.meeting_id}"
            )

    async def _run(self) -> None:
        while True:
            try:
                envelope = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                return
            target = self._target
            if target is None:
                continue
            await self._deliver(target, envelope)

    async def _deliver(self, target: RelayTarget, envelope: dict[str, Any]) -> None:
        payload = {"meeting_id": self.meeting_id, "event": envelope}
        for delay in (0.0, *self._retry_delays):
            if delay:
                await asyncio.sleep(delay)
            if self._target is not target:
                return
            try:
                await self._sender(target.callback_url, payload, target.relay_token)
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - dropped after retries
                last = exc
        logger.warning(
            "meeting relay gave up on %s event %s: %s",
            self.meeting_id,
            envelope.get("type"),
            last,
        )

    async def close(self) -> None:
        self._target = None
        worker, self._worker = self._worker, None
        if worker is not None and not worker.done():
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
        if self._owns_sender:
            aclose = getattr(self._sender, "aclose", None)
            if aclose is not None:
                await aclose()
