"""One meeting WebSocket session (OpenSkydive protocol v1 shape).

The session owns no WebRTC transport and no Pipecat pipeline. It speaks the
OpenSkydive-style wire contract instead:

- JSON envelopes ``{type, id, session, ts, data}``
- binary media frames headed by ``>BdI`` (kind 2 = audio_in, kind 3 = voice_out)
- ``session.create``, ``input.text.append`` (text modality) and
  ``input.audio.end`` (voice modality, after PCM16 24 kHz chunks)
- real-time ``live.transcript`` records for both roles and both modalities

The single :class:`~miniclaw2.meeting.brain.agent.MeetingAgent` stays the
one brain; this module only moves bytes and records turns.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import threading
import time
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from .audio import (
    STT,
    TTS,
    build_stt,
    build_tts,
    clean_transcript,
    heard_speech,
    is_stop,
    prepare_for_stt,
    rms_dbfs,
    voice_stays_local,
)
from .audio import local_speech
from .brain.agent import AgentBackend, MeetingAgent, build_agent_backend
from .brain.coordinator import MeetingContext, MeetingCoordinator
from .config import MeetingConfig
from .ports import WorkspacePort
from .protocol import (
    AUDIO_RATE,
    MEDIA_AUDIO_IN,
    MEDIA_SCREEN_FRAME,
    MEDIA_VOICE_OUT,
    DraftCreatedEvent,
    DraftDeletedEvent,
    DraftPromoteMessage,
    DraftUpdatedEvent,
    ErrorEvent,
    InputAudioEndMessage,
    InputTextAppendMessage,
    LaneContextEvent,
    LaneFocusMessage,
    LiveActivityEvent,
    LiveStateEvent,
    LiveTranscriptEvent,
    MeetingActionEvent,
    MeetingConfigEvent,
    MeetingConfigUpdateMessage,
    MeetingControlMessage,
    MeetingMinutesEvent,
    PromoteResultEvent,
    ProtocolError,
    SayEvent,
    SessionCreatedEvent,
    SpeechModelEvent,
    SessionCreateMessage,
    WorkspaceContextEvent,
    decode_media,
    encode_envelope,
    encode_media,
    parse_client_envelope,
    pcm_valid,
)
from .history import MeetingAction, MeetingJournal, build_action
from .records import TranscriptLog, TranscriptRecord, new_record_id

logger = logging.getLogger(__name__)

EventSender = Callable[[dict[str, Any]], Awaitable[None]]
MediaSender = Callable[[bytes], Awaitable[None]]
VOICE_CHUNK_BYTES = 4800  # 100 ms of PCM16 24 kHz mono


async def _noop_event(event: dict[str, Any]) -> None:
    del event


async def _noop_media(frame: bytes) -> None:
    del frame


def _agent_changed(new: MeetingConfig, old: MeetingConfig) -> bool:
    return new.agent.model_preset_id != old.agent.model_preset_id


def _stt_changed(new: MeetingConfig, old: MeetingConfig) -> bool:
    return (
        new.speech.stt != old.speech.stt
        or new.speech.stt_language != old.speech.stt_language
        or new.speech.whisper_local_url != old.speech.whisper_local_url
        or new.language != old.language
    )


def _tts_changed(new: MeetingConfig, old: MeetingConfig) -> bool:
    return (
        new.speech.tts != old.speech.tts
        or new.speech.tts_voice != old.speech.tts_voice
        or new.speech.tts_model != old.speech.tts_model
    )


def _build_stt_for(config: MeetingConfig) -> STT:
    return build_stt(
        config.speech.stt,
        language=config.speech.stt_language or config.language,
        whisper_local_url=config.speech.whisper_local_url,
    )


def _build_tts_for(config: MeetingConfig) -> TTS:
    return build_tts(
        config.speech.tts,
        voice=config.speech.tts_voice,
        model=config.speech.tts_model,
    )


def engine_config_problems(
    new: MeetingConfig,
    previous: MeetingConfig,
    *,
    store_root: Path | None = None,
    agent: bool = True,
    stt: bool = True,
    tts: bool = True,
) -> list[str]:
    """Why the engines ``new`` selects cannot be built, empty when they can.

    Engine constructors are pure, so this builds and discards them. Callers
    use it to reject a config change outright instead of reporting a config
    whose engine never took effect.
    """
    problems: list[str] = []
    if agent and _agent_changed(new, previous):
        try:
            build_agent_backend(new.agent, store_root=store_root)
        except Exception as exc:  # noqa: BLE001 - reported to the caller
            problems.append(f"model preset: {exc}")
    if stt and _stt_changed(new, previous):
        try:
            _build_stt_for(new)
        except Exception as exc:  # noqa: BLE001
            problems.append(f"stt: {exc}")
    if tts and _tts_changed(new, previous):
        try:
            _build_tts_for(new)
        except Exception as exc:  # noqa: BLE001
            problems.append(f"tts: {exc}")
    return problems


class MeetingConnection:
    """Handles frames for one client WebSocket attached to a meeting."""

    def __init__(
        self,
        *,
        session_id: str,
        meeting_id: str,
        project_id: str,
        config: MeetingConfig,
        port: WorkspacePort,
        records: TranscriptLog | None = None,
        backend: AgentBackend | None = None,
        stt: STT | None = None,
        tts: TTS | None = None,
        store_root: Path | None = None,
        lane_id: str = "",
        send_event: EventSender | None = None,
        send_media: MediaSender | None = None,
        journal: MeetingJournal | None = None,
        relay_sink: Any | None = None,
    ) -> None:
        self.session_id = session_id
        self.meeting_id = meeting_id
        self.project_id = project_id
        self.config = config
        self.port = port
        self.records = records if records is not None else TranscriptLog()
        # Host-local history: records, recordings and actions survive the
        # connection and the meeting process (see ``meeting/history.py``).
        self.journal = journal
        if journal is not None:
            self.records.sink = journal.write_record
        self._send_event_raw = send_event or _noop_event
        self._send_media_raw = send_media or _noop_media
        self._send_lock = asyncio.Lock()
        # Optional WeCom relay: the sink offers every emitted envelope to the
        # main app without ever slowing the meeting down.
        self._relay_sink = relay_sink

        self.coordinator = MeetingCoordinator(
            port,
            default_category=config.default_category,
            allow_voice_permission_approval=(
                config.allow_voice_permission_approval
            ),
        )
        self.coordinator.bind(MeetingContext(
            project_id=project_id,
            lane_id=lane_id or "",
        ))

        self._store_root = store_root
        self._owns_backend = backend is None
        self._backend = backend or build_agent_backend(
            config.agent, store_root=store_root
        )
        self.agent = MeetingAgent(
            self.coordinator,
            self._backend,
            language=config.language,
            effort=config.agent.effort,
        )

        self._owns_stt = stt is None
        self._stt = stt or _build_stt_for(config)
        self._owns_tts = tts is None
        self._tts = tts or _build_tts_for(config)

        self.started = False
        self.ended = False
        self.end_requested = False
        self.paused = False
        self.capabilities: set[str] = set()
        self._audio = bytearray()
        self._audio_overflow = False
        self._media_seq = 0
        self._utterances: asyncio.Queue[tuple[bytes, str, str]] = asyncio.Queue()
        self._transcription_task: asyncio.Task[Any] | None = None
        self._turn_task: asyncio.Task[Any] | None = None
        self._speech_task: asyncio.Task[Any] | None = None
        self._speech_spec = ""
        self._speech_cancel: threading.Event | None = None
        self._drafts_created: list[str] = []
        self._actions: list[MeetingAction] = []
        self._node_labels: dict[str, str] = {}
        self._last_context_key: tuple[str, str, str, str, str] | None = None

    # ------------------------------------------------------------- output ---

    @property
    def provider_name(self) -> str:
        return str(
            getattr(self._backend, "name", None)
            or type(self._backend).__name__
        )

    @property
    def audio_rate(self) -> int:
        return int(self.config.speech.audio_rate)

    async def emit(self, event: BaseModel | dict[str, Any]) -> None:
        payload = event.model_dump() if isinstance(event, BaseModel) else dict(event)
        envelope = encode_envelope(
            payload,
            session=self.session_id,
            event_id="evt_" + uuid.uuid4().hex,
            ts=time.time(),
        )
        async with self._send_lock:
            await self._send_event_raw(envelope)
        if self._relay_sink is not None:
            try:
                self._relay_sink.submit(envelope)
            except Exception:  # noqa: BLE001 - relay never breaks the meeting
                logger.debug("meeting relay submit failed", exc_info=True)

    async def _emit_error(
        self, code: str, message: str, utterance_id: str = ""
    ) -> None:
        await self.emit(ErrorEvent(
            code=code, message=message, utterance_id=utterance_id
        ))

    async def emit_error(self, code: str, message: str) -> None:
        await self._emit_error(code, message)

    async def _send_voice(self, pcm: bytes) -> None:
        for start in range(0, len(pcm), VOICE_CHUNK_BYTES):
            chunk = pcm[start:start + VOICE_CHUNK_BYTES]
            if not chunk:
                continue
            self._media_seq += 1
            frame = encode_media(
                MEDIA_VOICE_OUT, time.time(), self._media_seq, chunk
            )
            async with self._send_lock:
                await self._send_media_raw(frame)

    # ------------------------------------------------------------ lifecycle ---

    async def start(
        self,
        *,
        stt: str | None = None,
        model_preset_id: str | None = None,
        effort: str | None = None,
        language: str | None = None,
    ) -> None:
        """Begin the session; the arguments are the client's initial choices.

        Applying the initial choices before preparing speech keeps the default
        on-device model from downloading when the client picked another one,
        and builds the requested brain backend once instead of switching after
        the first ``live.state``.
        """
        if self.started:
            return
        initial: MeetingConfig | None = None
        update = self.config.model_dump()
        changed = False
        if stt and stt != self.config.speech.stt:
            update["speech"]["stt"] = stt
            changed = True
        if model_preset_id and model_preset_id != self.config.agent.model_preset_id:
            update["agent"]["model_preset_id"] = model_preset_id
            changed = True
        if effort and effort != self.config.agent.effort:
            update["agent"]["effort"] = effort
            changed = True
        if language and language != self.config.language:
            update["language"] = language
            changed = True
        if changed:
            try:
                requested = MeetingConfig.model_validate(update)
            except Exception as exc:  # noqa: BLE001 - pydantic validation
                await self._emit_error("config", str(exc)[:300])
            else:
                initial = await self._apply_config(requested)
        self.started = True
        self._journal_engine()
        await self.emit(SessionCreatedEvent(
            session=self.session_id,
            project_id=self.project_id,
            meeting_id=self.meeting_id,
            language=self.config.language,
            voice_local=voice_stays_local(self.config.speech.stt),
            provider=self.provider_name,
        ))
        await self.emit(LiveStateEvent(
            on=True,
            provider=self.provider_name,
            audio_rate=self.audio_rate,
            language=self.config.language,
        ))
        await self._emit_workspace_context(force=True)
        if initial is not None:
            await self.emit(MeetingConfigEvent(config=initial.model_dump()))
        self._schedule_speech_prepare()

    async def close(self) -> None:
        self.ended = True
        # Stop a model download in its worker thread too: cancelling the
        # asyncio wrapper alone would leave it running (and holding the
        # install lock) after the meeting is gone.
        self._cancel_speech_prepare()
        for task in (
            self._transcription_task, self._turn_task, self._speech_task
        ):
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass
        self._transcription_task = None
        self._turn_task = None
        self._speech_task = None
        try:
            await self.agent.close()
        except Exception:  # noqa: BLE001
            logger.exception("failed to close meeting agent")

    async def wait_idle(self) -> None:
        """Await background transcription/agent work (tests and shutdown)."""
        for _ in range(50):
            pending = [
                task for task in (
                    self._transcription_task, self._turn_task, self._speech_task
                )
                if task is not None and not task.done()
            ]
            if not pending and self._utterances.empty():
                return
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            else:
                await asyncio.sleep(0)

    def config_problems(self, requested: MeetingConfig) -> list[str]:
        """Why ``requested`` cannot take effect on this connection."""
        return engine_config_problems(
            requested,
            self.config,
            store_root=self._store_root,
            agent=self._owns_backend,
            stt=self._owns_stt,
            tts=self._owns_tts,
        )

    def minutes(self) -> MeetingMinutesEvent:
        return MeetingMinutesEvent(
            drafts_created=list(self._drafts_created),
            records=len(self.records.list()),
            actions=len(self._actions),
            meeting_id=self.meeting_id,
            history=self.journal is not None,
        )

    def _journal_update(self, **fields: Any) -> None:
        if self.journal is not None:
            self.journal.update(**fields)

    # ------------------------------------------------------------- inbound ---

    async def handle_text_frame(self, raw: str) -> None:
        try:
            message = parse_client_envelope(raw)
        except ProtocolError as exc:
            await self._emit_error("bad_event", str(exc)[:300])
            return
        await self.handle_message(message)

    async def handle_message(self, message: Any) -> None:
        if not self.started:
            if not isinstance(message, SessionCreateMessage):
                await self._emit_error(
                    "bad_event", "session.create must be the first event"
                )
                return
            self.capabilities = set(message.capabilities)
            await self.start(
                stt=message.stt,
                model_preset_id=message.model_preset_id,
                effort=message.effort,
                language=message.language,
            )
            return
        if isinstance(message, SessionCreateMessage):
            await self.start()
            return
        if isinstance(message, InputTextAppendMessage):
            await self._handle_text_input(message)
            return
        if isinstance(message, InputAudioEndMessage):
            await self._handle_audio_end(message)
            return
        if isinstance(message, LaneFocusMessage):
            await self._handle_lane_focus(message)
            return
        if isinstance(message, MeetingConfigUpdateMessage):
            await self._handle_config_update(message)
            return
        if isinstance(message, MeetingControlMessage):
            await self._handle_control(message)
            return
        if isinstance(message, DraftPromoteMessage):
            await self._handle_promote_click(message)
            return
        await self._emit_error("bad_event", "unknown event")

    async def handle_binary(self, frame: bytes) -> None:
        try:
            kind, _ts, _seq, payload = decode_media(frame)
        except ProtocolError as exc:
            await self._emit_error("media", str(exc)[:300])
            return
        if kind == MEDIA_AUDIO_IN:
            if not pcm_valid(payload):
                self._audio.clear()
                self._audio_overflow = False
                await self._emit_error("media", "invalid PCM16 audio")
                return
            if self._audio_overflow:
                return
            limit = int(
                self.audio_rate * 2 * self.config.speech.max_talk_seconds
            )
            if len(self._audio) + len(payload) > limit:
                self._audio.clear()
                self._audio_overflow = True
                return
            self._audio.extend(payload)
            return
        if kind == MEDIA_SCREEN_FRAME:
            # Meeting mode does not consume screen frames yet; accept them so
            # OpenSkydive-shaped clients keep working.
            return
        await self._emit_error("media", "unexpected media kind from client")

    # ------------------------------------------------------------ handlers ---

    async def _handle_text_input(self, message: InputTextAppendMessage) -> None:
        text = (message.text or "").strip()
        if not text:
            await self._emit_error("input", "empty text")
            return
        await self._record_input(
            role=message.role, modality="text", text=text
        )
        if message.role != "user":
            return
        if self.paused:
            return
        await self._start_turn(text)

    async def receive_relay_input(self, text: str, source: str = "wecom") -> bool:
        """Input from the WeCom relay, recorded like a web text input.

        Returns ``False`` when the text is empty (nothing was recorded).
        """
        text = (text or "").strip()
        if not text:
            return False
        await self._record_input(role="user", modality="text", text=text, source=source)
        if self.paused:
            return True
        await self._start_turn(text)
        return True

    async def _handle_audio_end(self, message: InputAudioEndMessage) -> None:
        utterance_id = message.utterance_id or ""
        if self._audio_overflow:
            self._audio_overflow = False
            self._audio.clear()
            await self._record_voice_failure(
                role=message.role,
                utterance_id=utterance_id,
                error=(
                    f"录音超过 {self.config.speech.max_talk_seconds:.0f} 秒上限，"
                    "这段没有转写"
                ),
            )
            return
        if not self._audio:
            await self._emit_error(
                "audio", "没有收到语音，请按住按钮再说一次", utterance_id
            )
            return
        pcm = bytes(self._audio)
        self._audio.clear()
        # The recording becomes a record (and a saved file) before it is
        # transcribed, so it is kept in the history even if transcription
        # fails or the meeting ends first.
        record = await self._record_voice_received(
            role=message.role, utterance_id=utterance_id, pcm=pcm
        )
        self._utterances.put_nowait((pcm, record.record_id, utterance_id))
        if (
            self._transcription_task is None
            or self._transcription_task.done()
        ):
            self._transcription_task = asyncio.create_task(
                self._transcription_worker()
            )

    async def _transcription_worker(self) -> None:
        """Transcribe recordings one at a time, in the order they were sent."""
        while True:
            try:
                pcm, record_id, utterance_id = self._utterances.get_nowait()
            except asyncio.QueueEmpty:
                return
            await self._transcribe_and_handle(pcm, record_id, utterance_id)

    async def _transcribe_and_handle(
        self, pcm: bytes, record_id: str, utterance_id: str = ""
    ) -> None:
        record = self.records.get(record_id)
        if record is None:
            return
        rate = self.audio_rate
        min_bytes = int(rate * 2 * 0.1)
        if len(pcm) < min_bytes:
            await self._voice_failed(record, "录音太短，请按住按钮多说一会儿")
            return
        if not heard_speech(pcm, rate):
            logger.info(
                "meeting audio rejected as silence: %d bytes, rms %.1f dBFS",
                len(pcm), rms_dbfs(pcm),
            )
            await self._voice_failed(record, "没有检测到语音，请靠近麦克风再说一次")
            return
        prepared = prepare_for_stt(pcm, rate)
        try:
            text = await self._stt.transcribe(prepared, rate)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - surfaced over the wire
            logger.warning("meeting transcription failed: %s", exc)
            await self._voice_failed(record, f"转写失败：{str(exc)[:200]}")
            return
        text = clean_transcript(text)
        if not text:
            logger.info(
                "meeting audio transcribed empty: %d bytes, rms %.1f dBFS",
                len(pcm), rms_dbfs(pcm),
            )
            await self._voice_failed(record, "没有识别出语音内容，请再说一次")
            return
        await self._emit_record(self.records.upsert(record.model_copy(update={
            "text": text,
            "status": "done",
            "final": True,
            "error": "",
        })))
        if record.role != "user":
            return
        if is_stop(text):
            await self._cancel_turn()
            return
        if self.paused:
            return
        await self._start_turn(text)

    async def _record_voice_received(
        self, *, role: str, utterance_id: str, pcm: bytes
    ) -> TranscriptRecord:
        record_id = new_record_id()
        audio = ""
        if self.journal is not None:
            audio = self.journal.save_audio(record_id, pcm, self.audio_rate)
        record = self.records.append(
            role=role,  # type: ignore[arg-type]
            modality="voice",
            text="",
            ts=time.time(),
            language=self.config.language,
            final=False,
            record_id=record_id,
            utterance_id=utterance_id,
            status="transcribing",
            audio=audio,
            duration_ms=int(len(pcm) / 2 / max(1, self.audio_rate) * 1000),
        )
        await self._emit_record(record)
        return record

    async def _record_voice_failure(
        self, *, role: str, utterance_id: str, error: str
    ) -> None:
        """A recording rejected before transcription (no audio kept)."""
        record = self.records.append(
            role=role,  # type: ignore[arg-type]
            modality="voice",
            text="",
            ts=time.time(),
            language=self.config.language,
            final=True,
            utterance_id=utterance_id,
            status="error",
            error=error,
        )
        await self._emit_record(record)
        await self._emit_error("audio", error, utterance_id)

    async def _voice_failed(self, record: TranscriptRecord, error: str) -> None:
        updated = self.records.upsert(record.model_copy(update={
            "status": "error",
            "error": error,
            "final": True,
        }))
        await self._emit_record(updated)
        await self._emit_error("audio", error, record.utterance_id)

    async def _emit_record(self, record: TranscriptRecord) -> None:
        await self.emit(LiveTranscriptEvent(
            record_id=record.record_id,
            role=record.role,
            modality=record.modality,
            text=record.text,
            final=record.final,
            ts=record.ts,
            language=record.language,
            utterance_id=record.utterance_id,
            status=record.status,
            error=record.error,
            audio=record.audio,
            duration_ms=record.duration_ms,
            interrupted=record.interrupted,
            source=record.source,
        ))

    async def _record_input(
        self,
        *,
        role: str,
        modality: str,
        text: str,
        utterance_id: str = "",
        source: str = "web",
    ) -> TranscriptRecord:
        record = self.records.append(
            role=role,  # type: ignore[arg-type]
            modality=modality,  # type: ignore[arg-type]
            text=text,
            ts=time.time(),
            language=self.config.language,
            utterance_id=utterance_id,
            source=source,  # type: ignore[arg-type]
        )
        await self._emit_record(record)
        return record

    async def _handle_lane_focus(self, message: LaneFocusMessage) -> None:
        if not self.project_id:
            await self._emit_error(
                "lane", "no project selected; choose a project in the meeting first"
            )
            return
        lanes = await self.port.list_lanes(self.project_id)
        lane = next(
            (item for item in lanes if item.lane_id == message.lane_id), None
        )
        if lane is None:
            await self._emit_error(
                "lane", f"unknown lane: {message.lane_id}"
            )
            return
        self.coordinator.update_focus(
            lane_id=message.lane_id,
            selected_node_ids=message.selected_node_ids,
            viewport=message.viewport,
        )
        await self.emit(LaneContextEvent(
            lane_id=lane.lane_id,
            title=lane.title,
            mode=lane.mode,
        ))
        await self._emit_workspace_context(force=True)

    async def _emit_workspace_context(self, *, force: bool = False) -> None:
        ctx = self.coordinator.context
        project_id = ctx.project_id
        project_name = ctx.project_name or project_id
        lane_id = ctx.lane_id
        lane_title = ""
        lane_mode = "manual"
        if project_id and lane_id:
            try:
                lanes = await self.port.list_lanes(project_id)
            except Exception:  # noqa: BLE001 - context event is best-effort
                lanes = []
            lane = next(
                (item for item in lanes if item.lane_id == lane_id), None
            )
            if lane is not None:
                lane_title = lane.title
                lane_mode = lane.mode
        key = (project_id, project_name, lane_id, lane_title, lane_mode)
        if not force and key == self._last_context_key:
            return
        self._last_context_key = key
        self._journal_update(
            project_id=project_id,
            project_name=project_name if project_id else "",
            lane_id=lane_id,
            lane_title=lane_title,
        )
        await self.emit(WorkspaceContextEvent(
            project_id=project_id,
            project_name=project_name,
            lane_id=lane_id,
            lane_title=lane_title,
            lane_mode=lane_mode,  # type: ignore[arg-type]
        ))

    async def _handle_config_update(
        self, message: MeetingConfigUpdateMessage
    ) -> None:
        update = self.config.model_dump()
        if message.effort is not None:
            update["agent"]["effort"] = message.effort
        if message.model_preset_id is not None:
            update["agent"]["model_preset_id"] = message.model_preset_id
        if message.language is not None:
            update["language"] = message.language
        if message.stt is not None:
            update["speech"]["stt"] = message.stt
        if message.tts is not None:
            update["speech"]["tts"] = message.tts
        try:
            requested = MeetingConfig.model_validate(update)
        except Exception as exc:  # noqa: BLE001 - pydantic validation
            await self._emit_error("config", str(exc)[:300])
            return
        committed = await self._apply_config(requested)
        await self.emit(MeetingConfigEvent(config=committed.model_dump()))

    async def update_config(self, new_config: MeetingConfig) -> MeetingConfig:
        """Apply a live config change from the HTTP PATCH endpoint.

        Returns the config that actually took effect.
        """
        committed = await self._apply_config(new_config)
        await self.emit(MeetingConfigEvent(config=committed.model_dump()))
        return committed

    async def _apply_config(self, requested: MeetingConfig) -> MeetingConfig:
        """Switch to ``requested`` and return the config now in effect.

        Each engine (agent backend, STT, TTS) is built before its fields are
        committed. When a build fails, those fields keep their previous
        values alongside the engine still in use, and a ``config`` error is
        emitted, so ``meeting.config`` never names an engine that is not
        serving requests.
        """
        previous = self.config
        agent_config = requested.agent
        speech_config = requested.speech

        new_backend: AgentBackend | None = None
        if self._owns_backend and _agent_changed(requested, previous):
            try:
                new_backend = build_agent_backend(
                    requested.agent, store_root=self._store_root
                )
            except Exception:  # noqa: BLE001 - keep the previous backend
                logger.exception("failed to rebuild meeting agent backend")
                await self._emit_error(
                    "config", "cannot resolve the requested model preset"
                )
                agent_config = agent_config.model_copy(update={
                    "model_preset_id": previous.agent.model_preset_id,
                })

        new_stt: STT | None = None
        if self._owns_stt and _stt_changed(requested, previous):
            try:
                new_stt = _build_stt_for(requested)
            except Exception as exc:  # noqa: BLE001 - keep the previous STT
                await self._emit_error("config", str(exc)[:300])
                speech_config = speech_config.model_copy(update={
                    "stt": previous.speech.stt,
                    "stt_language": previous.speech.stt_language,
                    "whisper_local_url": previous.speech.whisper_local_url,
                })

        new_tts: TTS | None = None
        if self._owns_tts and _tts_changed(requested, previous):
            try:
                new_tts = _build_tts_for(requested)
            except Exception as exc:  # noqa: BLE001 - keep the previous TTS
                await self._emit_error("config", str(exc)[:300])
                speech_config = speech_config.model_copy(update={
                    "tts": previous.speech.tts,
                    "tts_voice": previous.speech.tts_voice,
                    "tts_model": previous.speech.tts_model,
                })

        committed = requested.model_copy(update={
            "agent": agent_config,
            "speech": speech_config,
        })
        self.config = committed
        self.agent.set_effort(committed.agent.effort)
        self.agent.language = committed.language

        if new_backend is not None:
            # Stop the in-flight turn on the old backend before swapping, so
            # a late reply from the old model can never execute tools or be
            # continued by the new one.
            await self._cancel_turn()
            previous_backend = self._backend
            self._backend = new_backend
            self.agent.set_backend(new_backend)
            if previous_backend is not new_backend:
                try:
                    await previous_backend.close()
                except Exception:  # noqa: BLE001 - best effort cleanup
                    logger.debug("closing previous meeting backend failed")
            if self.started:
                await self.emit(LiveStateEvent(
                    on=True,
                    provider=self.provider_name,
                    audio_rate=self.audio_rate,
                    language=committed.language,
                ))
        if new_stt is not None:
            self._stt = new_stt
            self._schedule_speech_prepare()
        if new_tts is not None:
            self._tts = new_tts
        self._journal_engine()
        return committed

    def _journal_engine(self) -> None:
        self._journal_update(
            provider=self.provider_name,
            model_preset_id=self.config.agent.model_preset_id,
            stt=self.config.speech.stt,
            language=self.config.language,
        )

    async def _handle_promote_click(self, message: DraftPromoteMessage) -> None:
        """Promote confirmed by an explicit click in the meeting panel."""
        node_id = (message.node_id or "").strip()
        if not node_id:
            return
        arguments = {"node_id": node_id, "confirmed": True}
        result = await self.coordinator.call_tool("promote_draft", arguments)
        await self._record_action(
            "promote_draft", arguments, result, source="panel"
        )
        await self.emit(PromoteResultEvent(
            node_id=node_id,
            ok=bool(result.get("ok")),
            code=result.get("code"),
            message=str(result.get("message") or result.get("status") or ""),
        ))

    # ------------------------------------------------------- local speech ---

    def _schedule_speech_prepare(self) -> None:
        """Prepare the selected on-device model, cancelling a superseded one.

        A preparation already running for the same model is kept (it warms
        whatever engine is current when it finishes). Any other running
        preparation is cancelled for real: its worker thread stops
        downloading at the next chunk and releases the install lock, also
        when the new selection is not an on-device model at all.
        """
        if not self.started:
            return
        spec = self.config.speech.stt
        wanted = spec if local_speech.is_local(spec) else ""
        running = self._speech_task is not None and not self._speech_task.done()
        if running and wanted and wanted == self._speech_spec:
            return
        if running:
            self._cancel_speech_prepare()
        self._speech_task = None
        self._speech_spec = ""
        self._speech_cancel = None
        if not wanted:
            return
        cancel = threading.Event()
        self._speech_spec = wanted
        self._speech_cancel = cancel
        self._speech_task = asyncio.create_task(
            self._prepare_speech(wanted, cancel)
        )

    def _cancel_speech_prepare(self) -> None:
        if self._speech_cancel is not None:
            self._speech_cancel.set()
        task = self._speech_task
        if task is not None and not task.done():
            task.cancel()

    async def _prepare_speech(self, spec: str, cancel: threading.Event) -> None:
        """Install (if needed) and warm the selected on-device speech model."""
        try:
            if not local_speech.installed(spec):
                await self.emit(SpeechModelEvent(
                    spec=spec, state="downloading", progress=0.0
                ))
                loop = asyncio.get_running_loop()
                last = {"value": -1.0}

                def on_progress(value: float) -> None:
                    if value - last["value"] < 0.05 and value < 1.0:
                        return
                    last["value"] = value
                    loop.call_soon_threadsafe(
                        lambda value=value: asyncio.create_task(
                            self._emit_speech_progress(spec, value)
                        )
                    )

                await asyncio.to_thread(functools.partial(
                    local_speech.ensure_installed,
                    spec,
                    on_progress,
                    cancel=cancel,
                ))
            await self.emit(SpeechModelEvent(
                spec=spec, state="loading", progress=1.0
            ))
            warm = getattr(self._stt, "warm", None)
            if warm is not None:
                await warm()
            await self.emit(SpeechModelEvent(
                spec=spec, state="ready", progress=1.0
            ))
        except asyncio.CancelledError:
            raise
        except local_speech.LocalSpeechCancelled:
            return
        except Exception as exc:  # noqa: BLE001 - surfaced over the wire
            logger.warning("local speech model %s failed: %s", spec, exc)
            await self.emit(SpeechModelEvent(
                spec=spec,
                state="error",
                progress=0.0,
                message=str(exc)[:300],
            ))

    async def _emit_speech_progress(self, spec: str, value: float) -> None:
        if self.ended or self.config.speech.stt != spec:
            return
        await self.emit(SpeechModelEvent(
            spec=spec, state="downloading", progress=value
        ))

    async def _handle_control(self, message: MeetingControlMessage) -> None:
        action = message.action
        if action == "pause_agent":
            self.paused = True
            return
        if action == "resume_agent":
            self.paused = False
            return
        if action == "interrupt":
            await self._cancel_turn()
            return
        if action == "end_meeting":
            await self._cancel_turn()
            await self.emit(self.minutes())
            self.end_requested = True
            self.ended = True
            return

    # --------------------------------------------------------------- turns ---

    async def _cancel_turn(self) -> None:
        task, self._turn_task = self._turn_task, None
        if task is None or task.done():
            return
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass

    async def _start_turn(self, user_text: str) -> None:
        await self._cancel_turn()
        self._turn_task = asyncio.create_task(self._run_turn(user_text))

    async def _run_turn(self, user_text: str) -> None:
        language = self.config.language
        spoken_parts: list[str] = []
        record_id: str | None = None
        # A reply keeps the time it started, so it sorts the same way live
        # and in the saved history relative to the actions it took.
        reply_ts = 0.0
        await self.emit(LiveActivityEvent(who="agent", active=True))

        async def on_text(chunk: str) -> None:
            nonlocal record_id, reply_ts
            if not chunk:
                return
            spoken_parts.append(chunk)
            if record_id is None:
                record_id = new_record_id()
                reply_ts = time.time()
            record = self.records.upsert(TranscriptRecord(
                record_id=record_id,
                role="agent",
                modality="text",
                text="".join(spoken_parts),
                final=False,
                ts=reply_ts,
                language=language,
            ))
            await self._emit_record(record)

        try:
            result = await self.agent.respond(
                user_text, on_text=on_text, on_tool=self._on_agent_tool
            )
        except asyncio.CancelledError:
            await self._finalize_partial(record_id, spoken_parts, language)
            await self.emit(LiveActivityEvent(
                who="agent", active=False, interrupted=True
            ))
            raise
        except Exception as exc:  # noqa: BLE001 - a failed turn must not die silently
            logger.exception("meeting agent turn failed")
            await self._emit_error("agent", str(exc)[:300])
            await self.emit(LiveActivityEvent(who="agent", active=False))
            return

        if result.cancelled:
            await self._finalize_partial(record_id, spoken_parts, language)
            await self._emit_tool_events(result.tool_results)
            await self.emit(LiveActivityEvent(
                who="agent", active=False, interrupted=True
            ))
            return

        final_text = (result.spoken or "").strip()
        if final_text:
            record_id = record_id or new_record_id()
            record = self.records.upsert(TranscriptRecord(
                record_id=record_id,
                role="agent",
                modality="text",
                text=final_text,
                final=True,
                ts=reply_ts or time.time(),
                language=language,
            ))
            await self._emit_record(record)
            await self._deliver_voice(final_text, language)
        if result.error:
            await self._emit_error("agent", result.error)
        await self._emit_tool_events(result.tool_results)
        await self._emit_workspace_context()
        await self.emit(LiveActivityEvent(who="agent", active=False))

    async def _finalize_partial(
        self,
        record_id: str | None,
        parts: list[str],
        language: str,
    ) -> None:
        text = "".join(parts).strip()
        if record_id is None or not text:
            return
        existing = self.records.get(record_id)
        record = self.records.upsert(TranscriptRecord(
            record_id=record_id,
            role="agent",
            modality="text",
            text=text,
            final=True,
            ts=existing.ts if existing is not None else time.time(),
            language=language,  # type: ignore[arg-type]
            interrupted=True,
        ))
        await self._emit_record(record)

    async def _deliver_voice(self, text: str, language: str) -> None:
        """Voice one reply through exactly one playback path.

        Server TTS audio goes out as ``voice_out`` frames. ``say`` asks the
        client to speak the text with its on-device voice and is sent only
        when the server produced no audio (``tts="off"`` or a failed
        synthesis), so a client never plays the same reply twice.
        """
        try:
            pcm = await self._tts.synthesize(text, language)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - fall back to client voice
            await self._emit_error("tts", str(exc)[:200])
            pcm = b""
        if pcm:
            await self._send_voice(pcm)
            return
        await self.emit(SayEvent(text=text))

    async def _on_agent_tool(self, item: dict[str, Any]) -> None:
        """Record each agent tool call as soon as it returns.

        Recording per call (not per turn) keeps actions that already changed
        the workspace even when the turn is interrupted afterwards.
        """
        name = item.get("name")
        if not isinstance(name, str) or not name:
            return
        result = item.get("result")
        await self._record_action(
            name,
            item.get("arguments") if isinstance(item.get("arguments"), dict) else {},
            result if isinstance(result, dict) else {},
            source="agent",
        )

    async def _record_action(
        self,
        tool: str,
        arguments: dict[str, Any],
        result: dict[str, Any],
        *,
        source: str,
    ) -> MeetingAction | None:
        try:
            ctx = self.coordinator.context
            action = build_action(
                tool,
                arguments,
                result,
                source=source,  # type: ignore[arg-type]
                project_id=ctx.project_id,
                lane_id=ctx.lane_id,
                known_labels=self._node_labels,
            )
            if action.node_id and action.label:
                self._node_labels[action.node_id] = action.label
            self._actions.append(action)
            if self.journal is not None:
                self.journal.write_action(action)
            await self.emit(MeetingActionEvent(**action.event_fields()))
            return action
        except Exception:  # noqa: BLE001 - history never breaks a turn
            logger.exception("failed to record meeting action")
            return None

    async def _emit_tool_events(self, tool_results: list[dict[str, Any]]) -> None:
        for item in tool_results:
            name = item.get("name")
            result = item.get("result")
            if not isinstance(result, dict):
                continue
            try:
                if name == "create_draft" and result.get("status") == "created":
                    node = result.get("node") or {}
                    node_id = str(node.get("node_id") or "")
                    if node_id:
                        self._drafts_created.append(node_id)
                        await self.emit(DraftCreatedEvent(
                            node_id=node_id,
                            label=str(node.get("label") or ""),
                            prompt_excerpt=str(
                                node.get("prompt_draft") or ""
                            )[:200],
                            lane_id=str(node.get("lane_id") or ""),
                        ))
                elif name == "update_draft" and result.get("status") == "updated":
                    node = result.get("node") or {}
                    node_id = str(node.get("node_id") or "")
                    if node_id:
                        arguments = item.get("arguments") or {}
                        await self.emit(DraftUpdatedEvent(
                            node_id=node_id,
                            fields=sorted(str(key) for key in arguments),
                            label=str(node.get("label") or ""),
                        ))
                elif name == "delete_draft" and result.get("status") == "deleted":
                    await self.emit(DraftDeletedEvent(
                        node_id=str(result.get("node_id") or "")
                    ))
                elif name == "promote_draft":
                    await self.emit(PromoteResultEvent(
                        node_id=str(result.get("node_id") or ""),
                        ok=bool(result.get("ok")),
                        code=result.get("code"),
                        message=str(result.get("message") or ""),
                    ))
                elif name == "rerun_node" and result.get("status") == "accepted":
                    node_id = str(result.get("created_draft_id") or "")
                    if node_id:
                        self._drafts_created.append(node_id)
                        await self.emit(DraftCreatedEvent(
                            node_id=node_id,
                            label=str(result.get("message") or "rerun"),
                            lane_id="",
                        ))
            except Exception:  # noqa: BLE001 - UI events never break a turn
                logger.exception("failed to emit meeting tool event")


__all__ = ["AUDIO_RATE", "MeetingConnection", "engine_config_problems"]
