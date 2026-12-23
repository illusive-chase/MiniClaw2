"""Main-app side of the meeting × WeCom relay.

The meeting process owns the meeting WebSocket and one WeCom bot long
connection lives in :class:`~miniclaw2.wecom_bridge.WecomBridge`; this hub
wires the two over HTTP with the same HMAC join tokens the meeting already
uses:

- ``attach(meeting_id)`` asks the meeting server to POST selected meeting
  events to ``/meeting/relay/{meeting_id}/event`` and registers a WeCom
  message listener so plain text / voice-transcript messages from the bound
  user are forwarded to the meeting as input.
- ``handle_event`` maps each relayed event to a WeCom markdown message,
  deduplicating by record/action id, and detaches automatically when the
  meeting ends or the relay target disappears.

All relay state is memory only: one active meeting per host in this MVP.
"""

from __future__ import annotations

import hmac
import logging
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from . import wecom_cards as cards
from .meeting.local_config import ensure_join_secret
from .meeting.token import issue_token

logger = logging.getLogger(__name__)

try:  # the repo's test stack ships httpx2 under this import name
    import httpx2 as _httpx
except ImportError:  # pragma: no cover - fallback for a plain httpx install
    import httpx as _httpx  # type: ignore[no-redef]

RELAY_TOKEN_TTL_SECONDS = 12 * 3600
HTTP_TIMEOUT_SECONDS = 10.0
SEEN_LIMIT = 2000

#: Emoji per ``meeting.action`` status.
_ACTION_EMOJI = {"ok": "✅", "pending": "⏳", "rejected": "🚫", "error": "⚠️"}


class MeetingRelayError(Exception):
    """A relay request the hub refuses, with the HTTP status that fits it."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


@dataclass
class RelayState:
    meeting_id: str
    meeting_url: str
    relay_token: str
    userid: str
    callback_url: str


class MeetingRelayHub:
    def __init__(
        self,
        *,
        registry: Any,
        wecom: Any,
        server_url: Callable[[], str],
        callback_base_url: Callable[[], str],
        client: Any | None = None,
    ) -> None:
        self._registry = registry
        self._wecom = wecom
        self._server_url = server_url
        self._callback_base_url = callback_base_url
        self._client = client
        self._owns_client = client is None
        self._active: RelayState | None = None
        self._seen: OrderedDict[str, bool] = OrderedDict()
        self._listener: Callable[[Any], Awaitable[bool]] | None = None

    # ---- http ----

    def _http(self) -> Any:
        if self._client is None:
            self._client = _httpx.AsyncClient(timeout=HTTP_TIMEOUT_SECONDS)
        return self._client

    async def _post(
        self, url: str, payload: dict[str, Any], token: str | None = None
    ) -> Any:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        response = await self._http().post(url, json=payload, headers=headers)
        if response.status_code >= 400:
            detail = response.text[:200]
            raise MeetingRelayError(
                f"会议服务返回 {response.status_code}：{detail}",
                status=502 if response.status_code >= 500 else response.status_code,
            )
        if not response.content:
            return None
        return response.json()

    async def _get(self, url: str, token: str) -> Any:
        response = await self._http().get(
            url, headers={"Authorization": f"Bearer {token}"}
        )
        if response.status_code >= 400:
            raise MeetingRelayError(
                f"会议服务返回 {response.status_code}：{response.text[:200]}",
                status=502 if response.status_code >= 500 else response.status_code,
            )
        return response.json() if response.content else None

    async def aclose(self) -> None:
        await self.detach()
        if self._owns_client and self._client is not None:
            client, self._client = self._client, None
            await client.aclose()

    # ---- attach / detach ----

    @property
    def active_meeting_id(self) -> str | None:
        return self._active.meeting_id if self._active is not None else None

    async def attach(self, meeting_id: str) -> dict[str, Any]:
        if not meeting_id:
            raise MeetingRelayError("缺少会议 id")
        ok, reason = self._wecom.can_relay()
        if not ok:
            raise MeetingRelayError(reason, status=409)
        if self._active is not None and self._active.meeting_id != meeting_id:
            await self.detach()
        try:
            server_url = self._server_url().rstrip("/")
        except Exception as exc:  # noqa: BLE001 - surfaced to the UI
            raise MeetingRelayError(f"会议服务不可用：{exc}", status=503) from exc
        secret = ensure_join_secret(self._registry.store.root)
        token, _expires_at = issue_token(
            secret,
            meeting_id=meeting_id,
            project_id="",
            ttl_seconds=RELAY_TOKEN_TTL_SECONDS,
        )
        callback_url = (
            f"{self._callback_base_url().rstrip('/')}/meeting/relay/{meeting_id}/event"
        )
        await self._post(
            f"{server_url}/meetings/{meeting_id}/relay/attach",
            {"callback_url": callback_url, "relay_token": token},
            token,
        )
        self._active = RelayState(
            meeting_id=meeting_id,
            meeting_url=server_url,
            relay_token=token,
            userid=str(getattr(self._wecom.config, "bound_userid", "") or ""),
            callback_url=callback_url,
        )
        self._register_listener()
        return await self.status()

    async def detach(self, meeting_id: str | None = None) -> dict[str, Any]:
        active = self._active
        if active is None:
            self._unregister_listener()
            return await self.status()
        if meeting_id is not None and meeting_id != active.meeting_id:
            return await self.status()
        self._active = None
        self._unregister_listener()
        try:
            await self._post(
                f"{active.meeting_url}/meetings/{active.meeting_id}/relay/detach",
                {},
                active.relay_token,
            )
        except Exception as exc:  # noqa: BLE001 - local state is already cleared
            logger.info("meeting relay detach for %s failed: %s", active.meeting_id, exc)
        return await self.status()

    async def status(self) -> dict[str, Any]:
        active = self._active
        if active is not None:
            # Detect a meeting that ended or a meeting server that restarted:
            # its in-memory relay registration is gone, so drop ours too.
            try:
                remote = await self._get(
                    f"{active.meeting_url}/meetings/{active.meeting_id}/relay",
                    active.relay_token,
                )
            except MeetingRelayError:
                # Meeting ended, server restarted or unreachable: the relay
                # cannot deliver, so drop the stale attachment.
                await self._clear_stale()
                return self._status_payload()
            if not isinstance(remote, dict) or not remote.get("attached"):
                await self._clear_stale()
        return self._status_payload()

    async def _clear_stale(self) -> None:
        self._active = None
        self._unregister_listener()

    def _status_payload(self) -> dict[str, Any]:
        ok, reason = self._wecom.can_relay()
        return {
            "attached": self._active is not None,
            "meeting_id": self._active.meeting_id if self._active is not None else None,
            "bound_userid": getattr(self._wecom.config, "bound_userid", None),
            "connection": getattr(self._wecom, "_connection", "off"),
            "available": ok,
            "reason": reason,
        }

    # ---- wecom inbound -> meeting ----

    def _register_listener(self) -> None:
        if self._listener is not None:
            return
        listener = self._on_wecom_message
        self._listener = listener
        self._wecom.add_message_listener(listener)

    def _unregister_listener(self) -> None:
        listener, self._listener = self._listener, None
        if listener is not None:
            remove = getattr(self._wecom, "remove_message_listener", None)
            if remove is not None:
                remove(listener)

    async def _on_wecom_message(self, message: Any) -> bool:
        active = self._active
        if active is None:
            return False
        if message.msgtype == "text":
            text = (message.text or "").strip()
            voice = False
        elif message.msgtype == "voice":
            text = (getattr(message, "voice_text", "") or "").strip()
            voice = True
        else:
            return False
        if not text:
            if voice:
                # WeCom voice with no transcript: tell the user, never guess.
                await self._wecom.send_markdown_to_bound("暂不支持这条企微语音（没有转写文本）")
                return True
            return False
        try:
            await self._post(
                f"{active.meeting_url}/meetings/{active.meeting_id}/relay/input",
                {"text": text, "source": "wecom"},
                active.relay_token,
            )
        except Exception as exc:  # noqa: BLE001 - meeting gone or unreachable
            logger.info("meeting relay input failed: %s", exc)
            await self._clear_stale()
            await self._wecom.send_markdown_to_bound("会议未连接，消息未送达")
            return True
        return True

    # ---- meeting events -> wecom ----

    async def handle_event(
        self, meeting_id: str, envelope: dict[str, Any], token: str
    ) -> dict[str, Any]:
        active = self._active
        if active is None or active.meeting_id != meeting_id:
            raise MeetingRelayError("通知未开启企微同步", status=409)
        if not hmac.compare_digest(token, active.relay_token):
            raise MeetingRelayError("relay token 不匹配", status=401)
        etype = envelope.get("type")
        data = envelope.get("data")
        if not isinstance(data, dict):
            return {"ok": True, "skipped": True}
        dedup_key = _dedup_key(etype, data)
        if dedup_key is not None and not self._remember(dedup_key):
            return {"ok": True, "duplicate": True}
        if etype == "meeting.minutes":
            await self._send(cards_chunk("📝 会议已结束"))
            await self._clear_stale()
            # Best-effort: the meeting is over, nothing left to detach remotely.
            return {"ok": True, "detached": True}
        message = map_event(etype, data)
        if message is not None:
            await self._send(message)
        return {"ok": True}

    def _remember(self, key: str) -> bool:
        """True when the key is new (first time seen)."""
        if key in self._seen:
            return False
        self._seen[key] = True
        while len(self._seen) > SEEN_LIMIT:
            self._seen.popitem(last=False)
        return True

    async def _send(self, content: str) -> None:
        for chunk in chunk_markdown(content):
            error = await self._wecom.send_markdown_to_bound(chunk)
            if error is not None:
                logger.warning("meeting relay wecom send failed: %s", error)


def _dedup_key(etype: str | None, data: dict[str, Any]) -> str | None:
    """Identity of a relayed event that must reach WeCom at most once."""
    if etype == "live.transcript":
        record_id = data.get("record_id")
        return f"record:{record_id}" if record_id else None
    if etype == "meeting.action":
        action_id = data.get("action_id")
        return f"action:{action_id}" if action_id else None
    if etype == "meeting.minutes":
        return "minutes"
    return None


def map_event(etype: str | None, data: dict[str, Any]) -> str | None:
    """The WeCom markdown for one relayed meeting event, or ``None``."""
    if etype == "live.transcript":
        if not data.get("final"):
            return None
        if data.get("status") == "error":
            return None
        text = str(data.get("text") or "").strip()
        if not text:
            return None
        role = data.get("role")
        if role == "agent":
            return text + ("（已打断）" if data.get("interrupted") else "")
        if role == "user":
            if data.get("source") == "wecom":
                return None
            if data.get("modality") == "voice":
                return f"🎤 你（语音）：{text}"
            return f"🖥️ 你：{text}"
        return None
    if etype == "meeting.action":
        if not data.get("mutating"):
            return None
        summary = str(data.get("summary") or data.get("tool") or "").strip()
        if not summary:
            return None
        emoji = _ACTION_EMOJI.get(str(data.get("status") or "ok"), "🛠️")
        return f"{emoji} {summary}"
    if etype == "error":
        if data.get("code") == "tts":
            return None
        message = str(data.get("message") or "").strip()
        return f"⚠️ {message}" if message else None
    if etype == "meeting.minutes":
        topic = str(data.get("topic") or "").strip()
        return f"📝 会议已结束：{topic}" if topic else "📝 会议已结束"
    return None


def cards_chunk(content: str) -> str:
    """WeCom markdown text with markup neutralized like WeCom cards do."""
    return cards.plain(content)


def chunk_markdown(content: str, limit: int = cards.MARKDOWN_LIMIT) -> list[str]:
    """Split content into WeCom markdown parts, numbered when several."""
    encoded = content.encode("utf-8")
    if len(encoded) <= limit:
        return [content]
    parts: list[str] = []
    remaining = content
    while remaining:
        # Leave room for a "（i/n）" suffix inside the byte budget.
        budget = limit - 32
        raw = remaining.encode("utf-8")
        if len(raw) <= budget:
            parts.append(remaining)
            break
        clipped = raw[:budget].decode("utf-8", errors="ignore")
        parts.append(clipped)
        remaining = remaining[len(clipped):]
    total = len(parts)
    return [f"{part}\n（{index}/{total}）" for index, part in enumerate(parts, 1)]
