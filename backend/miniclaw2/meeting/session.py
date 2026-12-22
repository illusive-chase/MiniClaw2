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
import logging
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
from .records import TranscriptLog, TranscriptRecord, new_record_id

logger = logging.getLogger(__name__)

EventSender = Callable[[dict[str, Any]], Awaitable[None]]
MediaSender = Callable[[bytes], Awaitable[None]]
VOICE_CHUNK_BYTES = 4800  # 100 ms of PCM16 24 kHz mono


async def _noop_event(event: dict[str, Any]) -> None:
    del event


async def _noop_media(frame: bytes) -> None:
    del frame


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
    ) -> None:
        self.session_id = session_id
        self.meeting_id = meeting_id
        self.project_id = project_id
        self.config = config
        self.port = port
        self.records = records if records is not None else TranscriptLog()
        self._send_event_raw = send_event or _noop_event
        self._send_media_raw = send_media or _noop_media
        self._send_lock = asyncio.Lock()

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
        self._stt = stt or build_stt(
            config.speech.stt,
            language=config.speech.stt_language or config.language,
            whisper_local_url=config.speech.whisper_local_url,
        )
        self._owns_tts = tts is None
        self._tts = tts or build_tts(
            config.speech.tts,
            voice=config.speech.tts_voice,
            model=config.speech.tts_model,
        )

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
        self._drafts_created: list[str] = []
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

    async def start(self) -> None:
        if self.started:
            return
        self.started = True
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
        self._schedule_speech_prepare()

    async def close(self) -> None:
        self.ended = True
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

    def minutes(self) -> MeetingMinutesEvent:
        return MeetingMinutesEvent(
            drafts_created=list(self._drafts_created),
            records=len(self.records.list()),
        )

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
            await self.start()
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

    async def _handle_audio_end(self, message: InputAudioEndMessage) -> None:
        utterance_id = message.utterance_id or ""
        if self._audio_overflow:
            self._audio_overflow = False
            self._audio.clear()
            await self._emit_error(
                "audio",
                f"录音超过 {self.config.speech.max_talk_seconds:.0f} 秒上限，"
                "这段没有转写",
                utterance_id,
            )
            return
        if not self._audio:
            await self._emit_error(
                "audio", "没有收到语音，请按住按钮再说一次", utterance_id
            )
            return
        pcm = bytes(self._audio)
        self._audio.clear()
        self._utterances.put_nowait((pcm, message.role, utterance_id))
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
                pcm, role, utterance_id = self._utterances.get_nowait()
            except asyncio.QueueEmpty:
                return
            await self._transcribe_and_handle(pcm, role, utterance_id)

    async def _transcribe_and_handle(
        self, pcm: bytes, role: str, utterance_id: str = ""
    ) -> None:
        rate = self.audio_rate
        min_bytes = int(rate * 2 * 0.1)
        if len(pcm) < min_bytes:
            await self._emit_error(
                "audio", "录音太短，请按住按钮多说一会儿", utterance_id
            )
            return
        if not heard_speech(pcm, rate):
            logger.info(
                "meeting audio rejected as silence: %d bytes, rms %.1f dBFS",
                len(pcm), rms_dbfs(pcm),
            )
            await self._emit_error(
                "audio", "没有检测到语音，请靠近麦克风再说一次", utterance_id
            )
            return
        prepared = prepare_for_stt(pcm, rate)
        try:
            text = await self._stt.transcribe(prepared, rate)
        except Exception as exc:  # noqa: BLE001 - surfaced over the wire
            logger.warning("meeting transcription failed: %s", exc)
            await self._emit_error(
                "audio", f"转写失败：{str(exc)[:200]}", utterance_id
            )
            return
        text = clean_transcript(text)
        if not text:
            logger.info(
                "meeting audio transcribed empty: %d bytes, rms %.1f dBFS",
                len(pcm), rms_dbfs(pcm),
            )
            await self._emit_error(
                "audio", "没有识别出语音内容，请再说一次", utterance_id
            )
            return
        await self._record_input(
            role=role, modality="voice", text=text, utterance_id=utterance_id
        )  # type: ignore[arg-type]
        if role != "user":
            return
        if is_stop(text):
            await self._cancel_turn()
            return
        if self.paused:
            return
        await self._start_turn(text)

    async def _record_input(
        self, *, role: str, modality: str, text: str, utterance_id: str = ""
    ) -> TranscriptRecord:
        now = time.time()
        record = self.records.append(
            role=role,  # type: ignore[arg-type]
            modality=modality,  # type: ignore[arg-type]
            text=text,
            ts=now,
            language=self.config.language,
        )
        await self.emit(LiveTranscriptEvent(
            record_id=record.record_id,
            role=record.role,
            modality=record.modality,
            text=record.text,
            final=True,
            ts=record.ts,
            language=record.language,
            utterance_id=utterance_id,
        ))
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
        previous = self.config
        update = previous.model_dump()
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
            new_config = MeetingConfig.model_validate(update)
        except Exception as exc:  # noqa: BLE001 - pydantic validation
            await self._emit_error("config", str(exc)[:300])
            return
        await self._apply_config(new_config, previous)
        await self.emit(MeetingConfigEvent(config=new_config.model_dump()))

    async def update_config(self, new_config: MeetingConfig) -> None:
        """Apply a live config change from the HTTP PATCH endpoint."""
        previous = self.config
        await self._apply_config(new_config, previous)
        await self.emit(MeetingConfigEvent(config=new_config.model_dump()))

    async def _apply_config(
        self, new_config: MeetingConfig, previous: MeetingConfig
    ) -> None:
        self.config = new_config
        self.agent.set_effort(new_config.agent.effort)
        self.agent.language = new_config.language
        if (
            self._owns_backend
            and new_config.agent.model_preset_id
            != previous.agent.model_preset_id
        ):
            try:
                backend = build_agent_backend(
                    new_config.agent, store_root=self._store_root
                )
            except Exception:  # noqa: BLE001 - keep the previous backend
                logger.exception("failed to rebuild meeting agent backend")
                await self._emit_error(
                    "config", "cannot resolve the requested model preset"
                )
            else:
                previous_backend = self._backend
                self._backend = backend
                self.agent.set_backend(backend)
                if previous_backend is not backend:
                    try:
                        await previous_backend.close()
                    except Exception:  # noqa: BLE001 - best effort cleanup
                        logger.debug("closing previous meeting backend failed")
                await self.emit(LiveStateEvent(
                    on=True,
                    provider=self.provider_name,
                    audio_rate=self.audio_rate,
                    language=new_config.language,
                ))
        if self._owns_stt and (
            new_config.speech.stt != previous.speech.stt
            or new_config.speech.stt_language
            != previous.speech.stt_language
            or new_config.language != previous.language
        ):
            try:
                self._stt = build_stt(
                    new_config.speech.stt,
                    language=(
                        new_config.speech.stt_language
                        or new_config.language
                    ),
                    whisper_local_url=new_config.speech.whisper_local_url,
                )
            except Exception as exc:  # noqa: BLE001
                await self._emit_error("config", str(exc)[:300])
            else:
                self._schedule_speech_prepare()
        if (
            self._owns_tts
            and (
                new_config.speech.tts != previous.speech.tts
                or new_config.speech.tts_voice != previous.speech.tts_voice
                or new_config.speech.tts_model != previous.speech.tts_model
            )
        ):
            try:
                self._tts = build_tts(
                    new_config.speech.tts,
                    voice=new_config.speech.tts_voice,
                    model=new_config.speech.tts_model,
                )
            except Exception as exc:  # noqa: BLE001
                await self._emit_error("config", str(exc)[:300])

    async def _handle_promote_click(self, message: DraftPromoteMessage) -> None:
        """Promote confirmed by an explicit click in the meeting panel."""
        node_id = (message.node_id or "").strip()
        if not node_id:
            return
        result = await self.coordinator.call_tool(
            "promote_draft", {"node_id": node_id, "confirmed": True}
        )
        await self.emit(PromoteResultEvent(
            node_id=node_id,
            ok=bool(result.get("ok")),
            code=result.get("code"),
            message=str(result.get("message") or result.get("status") or ""),
        ))

    # ------------------------------------------------------- local speech ---

    def _schedule_speech_prepare(self) -> None:
        if not local_speech.is_local(self.config.speech.stt):
            return
        if self._speech_task is not None and not self._speech_task.done():
            self._speech_task.cancel()
        self._speech_task = asyncio.create_task(self._prepare_speech())

    async def _prepare_speech(self) -> None:
        """Install (if needed) and warm the selected on-device speech model."""
        spec = self.config.speech.stt
        if not local_speech.is_local(spec):
            return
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

                await asyncio.to_thread(
                    local_speech.ensure_installed, spec, on_progress
                )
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
        except Exception as exc:  # noqa: BLE001 - surfaced over the wire
            logger.warning("local speech model %s failed: %s", spec, exc)
            await self.emit(SpeechModelEvent(
                spec=spec,
                state="error",
                progress=0.0,
                message=str(exc)[:300],
            ))

    async def _emit_speech_progress(self, spec: str, value: float) -> None:
        if self.config.speech.stt != spec:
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
        await self.emit(LiveActivityEvent(who="agent", active=True))

        async def on_text(chunk: str) -> None:
            nonlocal record_id
            if not chunk:
                return
            spoken_parts.append(chunk)
            if record_id is None:
                record_id = new_record_id()
            record = self.records.upsert(TranscriptRecord(
                record_id=record_id,
                role="agent",
                modality="text",
                text="".join(spoken_parts),
                final=False,
                ts=time.time(),
                language=language,
            ))
            await self.emit(LiveTranscriptEvent(
                record_id=record.record_id,
                role="agent",
                modality="text",
                text=record.text,
                final=False,
                ts=record.ts,
                language=record.language,
            ))

        try:
            result = await self.agent.respond(user_text, on_text=on_text)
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

        final_text = (result.spoken or "").strip()
        if final_text:
            record_id = record_id or new_record_id()
            record = self.records.upsert(TranscriptRecord(
                record_id=record_id,
                role="agent",
                modality="text",
                text=final_text,
                final=True,
                ts=time.time(),
                language=language,
            ))
            await self.emit(LiveTranscriptEvent(
                record_id=record.record_id,
                role="agent",
                modality="text",
                text=record.text,
                final=True,
                ts=record.ts,
                language=record.language,
            ))
            # Client-side on-device voice speaks `say`; optional server TTS
            # additionally streams PCM16 24 kHz voice_out frames.
            await self.emit(SayEvent(text=final_text))
            await self._speak(final_text, language)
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
        record = self.records.upsert(TranscriptRecord(
            record_id=record_id,
            role="agent",
            modality="text",
            text=text,
            final=True,
            ts=time.time(),
            language=language,  # type: ignore[arg-type]
        ))
        await self.emit(LiveTranscriptEvent(
            record_id=record.record_id,
            role="agent",
            modality="text",
            text=record.text,
            final=True,
            ts=record.ts,
            language=record.language,
        ))

    async def _speak(self, text: str, language: str) -> None:
        try:
            pcm = await self._tts.synthesize(text, language)
        except Exception as exc:  # noqa: BLE001 - text reply already delivered
            await self._emit_error("tts", str(exc)[:200])
            return
        if pcm:
            await self._send_voice(pcm)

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


__all__ = ["AUDIO_RATE", "MeetingConnection"]
