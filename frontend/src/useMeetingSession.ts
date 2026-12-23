/**
 * Meeting session WebSocket client: token bootstrap, live transcript state,
 * push-to-talk PCM16 capture, and reply playback.
 *
 * Each reply has exactly one playback path: the server streams voice_out
 * PCM frames when server TTS produced audio, and sends `say` (voiced here
 * with the browser's speech synthesis) only when it did not. The local
 * "speak replies" toggle mutes both.
 */

import { useCallback, useEffect, useRef, useState } from "react";

import {
  createMeetingToken,
  listMeetingModels,
  listMeetingSpeechModels,
} from "./api";
import {
  MEDIA_AUDIO_IN,
  MEDIA_VOICE_OUT,
  MEETING_AUDIO_RATE,
  appendVoiceMessage,
  createInitialMeetingState,
  decodeMediaFrame,
  downsampleToRate,
  emptyMeetingModelCatalog,
  encodeClientFrame,
  encodeMediaFrame,
  encodeWavPcm16,
  floatTo16BitPCM,
  newUtteranceId,
  parseMeetingEnvelope,
  pcm16ToFloat32,
  reduceMeetingEvent,
  type MeetingEnvelope,
  type MeetingModelCatalog,
  type MeetingSpeechModel,
  type MeetingState,
} from "./meeting";

type Capture = {
  ctx: AudioContext;
  stream: MediaStream;
  source: MediaStreamAudioSourceNode;
  processor: ScriptProcessorNode;
  gain: GainNode;
  chunks: Int16Array[];
};

function speechLang(language: string): string {
  if (language === "en") return "en-US";
  if (language === "ja") return "ja-JP";
  return "zh-CN";
}

export function useMeetingSession() {
  const [state, setState] = useState<MeetingState>(createInitialMeetingState);
  const [speechModels, setSpeechModels] = useState<MeetingSpeechModel[]>([]);
  const [defaultStt, setDefaultStt] = useState("whisper:small");
  const [modelCatalog, setModelCatalog] = useState<MeetingModelCatalog>(
    emptyMeetingModelCatalog,
  );
  const [recording, setRecording] = useState(false);
  const [meter, setMeter] = useState(0);
  const [speakReplies, setSpeakReplies] = useState<boolean>(() => {
    try {
      return window.localStorage.getItem("miniclaw.meeting.speak") !== "off";
    } catch {
      return true;
    }
  });

  const wsRef = useRef<WebSocket | null>(null);
  const recordingRef = useRef<Capture | null>(null);
  const pendingStartRef = useRef<Promise<void> | null>(null);
  const audioUrlsRef = useRef<Set<string>>(new Set());
  const seqRef = useRef(1);
  const speakRef = useRef(speakReplies);
  speakRef.current = speakReplies;
  const languageRef = useRef("zh");
  const audioRef = useRef<{ ctx: AudioContext; nextTime: number } | null>(null);

  const addError = useCallback((code: string, message: string) => {
    setState((prev) => reduceMeetingEvent(prev, {
      type: "error",
      data: { code, message },
    }));
  }, []);

  const revokeAudioUrls = useCallback(() => {
    for (const url of audioUrlsRef.current) {
      try {
        URL.revokeObjectURL(url);
      } catch {
        /* ignore */
      }
    }
    audioUrlsRef.current.clear();
  }, []);

  const stopPlayback = useCallback(() => {
    const player = audioRef.current;
    audioRef.current = null;
    if (player) {
      void player.ctx.close().catch(() => undefined);
    }
    if (typeof window !== "undefined" && window.speechSynthesis) {
      try {
        window.speechSynthesis.cancel();
      } catch {
        /* ignore */
      }
    }
  }, []);

  const stopCapture = useCallback((sendEnd: boolean) => {
    const capture = recordingRef.current;
    recordingRef.current = null;
    setRecording(false);
    setMeter(0);
    if (capture) {
      capture.processor.onaudioprocess = null;
      try {
        capture.source.disconnect();
        capture.processor.disconnect();
        capture.gain.disconnect();
      } catch {
        /* already disconnected */
      }
      for (const track of capture.stream.getTracks()) track.stop();
      void capture.ctx.close().catch(() => undefined);
    }
    const ws = wsRef.current;
    if (!sendEnd || !ws || ws.readyState !== WebSocket.OPEN) return;
    /* A quick tap that captured no audio has nothing to end on the server. */
    if (!capture || capture.chunks.length === 0) return;
    let samples = 0;
    for (const chunk of capture.chunks) samples += chunk.length;
    const utteranceId = newUtteranceId();
    const url = URL.createObjectURL(encodeWavPcm16(capture.chunks, MEETING_AUDIO_RATE));
    audioUrlsRef.current.add(url);
    setState((prev) => appendVoiceMessage(prev, {
      utterance_id: utteranceId,
      audio_url: url,
      duration_ms: (samples / MEETING_AUDIO_RATE) * 1000,
    }));
    ws.send(encodeClientFrame("input.audio.end", {
      role: "user",
      utterance_id: utteranceId,
    }));
  }, []);

  const closeSocket = useCallback(() => {
    const ws = wsRef.current;
    wsRef.current = null;
    if (ws) {
      ws.onopen = null;
      ws.onmessage = null;
      ws.onclose = null;
      ws.onerror = null;
      try {
        ws.close();
      } catch {
        /* ignore */
      }
    }
  }, []);

  const playVoiceOut = useCallback((payload: Uint8Array) => {
    if (!speakRef.current || !payload.byteLength) return;
    try {
      const Ctor: typeof AudioContext =
        window.AudioContext ??
        (window as unknown as { webkitAudioContext: typeof AudioContext }).webkitAudioContext;
      if (!audioRef.current || audioRef.current.ctx.state === "closed") {
        audioRef.current = {
          ctx: new Ctor({ sampleRate: MEETING_AUDIO_RATE }),
          nextTime: 0,
        };
      }
      const player = audioRef.current;
      const floats = pcm16ToFloat32(payload);
      const buffer = player.ctx.createBuffer(1, floats.length, MEETING_AUDIO_RATE);
      const channel = new Float32Array(floats.length);
      channel.set(floats);
      buffer.copyToChannel(channel, 0);
      const source = player.ctx.createBufferSource();
      source.buffer = buffer;
      source.connect(player.ctx.destination);
      const start = Math.max(player.ctx.currentTime, player.nextTime);
      source.start(start);
      player.nextTime = start + buffer.duration;
    } catch {
      /* playback is best-effort */
    }
  }, []);

  const speak = useCallback((text: string) => {
    if (!speakRef.current || !text) return;
    if (typeof window === "undefined" || !window.speechSynthesis) return;
    try {
      window.speechSynthesis.cancel();
      const utterance = new SpeechSynthesisUtterance(text);
      utterance.lang = speechLang(languageRef.current);
      window.speechSynthesis.speak(utterance);
    } catch {
      /* no on-device speech available */
    }
  }, []);

  const handleEnvelope = useCallback((event: MeetingEnvelope) => {
    if (
      (event.type === "session.created" || event.type === "live.state") &&
      typeof event.data?.language === "string"
    ) {
      languageRef.current = event.data.language;
    }
    setState((prev) => reduceMeetingEvent(prev, event));
    if (event.type === "say") speak(String(event.data?.text ?? ""));
    if (event.type === "meeting.minutes") {
      stopPlayback();
      stopCapture(false);
      closeSocket();
    }
  }, [closeSocket, speak, stopCapture, stopPlayback]);

  const refreshOptions = useCallback(async () => {
    try {
      const modelInfo = await listMeetingSpeechModels();
      setSpeechModels(modelInfo.models);
      setDefaultStt(modelInfo.default_stt);
    } catch {
      /* options load lazily when a meeting starts */
    }
    try {
      const catalog = await listMeetingModels();
      if (catalog.providers?.length) setModelCatalog(catalog);
    } catch {
      /* the panel falls back to the project's model preset list */
    }
  }, []);

  useEffect(() => {
    void refreshOptions();
    return () => {
      stopCapture(false);
      stopPlayback();
      closeSocket();
      revokeAudioUrls();
    };
  }, [closeSocket, refreshOptions, revokeAudioUrls, stopCapture, stopPlayback]);

  const start = useCallback(async (options?: {
    stt?: string;
    modelPresetId?: string;
    effort?: string;
    language?: string;
  }) => {
    const stt = options?.stt;
    stopCapture(false);
    stopPlayback();
    closeSocket();
    revokeAudioUrls();
    setState({ ...createInitialMeetingState(), phase: "connecting" });
    try {
      const token = await createMeetingToken();
      /* Known before session.created so saved recordings resolve at once. */
      setState((prev) => ({ ...prev, meetingId: token.meeting_id }));
      if (token.speech?.models?.length) setSpeechModels(token.speech.models);
      if (token.speech?.stt) setDefaultStt(token.speech.stt);
      if (token.models?.providers?.length) setModelCatalog(token.models);
      const wsUrl = new URL(token.ws_url);
      wsUrl.searchParams.set("meeting_token", token.join_token);
      const ws = new WebSocket(wsUrl.toString());
      ws.binaryType = "arraybuffer";
      wsRef.current = ws;
      ws.onopen = () => {
        /* Initial choices ride on session.create so the server builds the
           requested brain once and prepares only the selected speech model,
           never the defaults first. */
        ws.send(encodeClientFrame("session.create", {
          client: "miniclaw2-web",
          capabilities: ["voice.out", "text"],
          ...(stt && stt !== token.speech?.stt ? { stt } : {}),
          ...(options?.modelPresetId ? { model_preset_id: options.modelPresetId } : {}),
          ...(options?.effort ? { effort: options.effort } : {}),
          ...(options?.language ? { language: options.language } : {}),
        }));
      };
      ws.onmessage = (message) => {
        if (typeof message.data === "string") {
          const envelope = parseMeetingEnvelope(message.data);
          if (envelope) handleEnvelope(envelope);
          return;
        }
        if (message.data instanceof ArrayBuffer) {
          const frame = decodeMediaFrame(message.data);
          if (frame && frame.kind === MEDIA_VOICE_OUT) playVoiceOut(frame.payload);
        }
      };
      ws.onerror = () => addError("connection", "会议服务连接失败");
      ws.onclose = (event) => {
        stopCapture(false);
        setState((prev) => {
          if (prev.phase === "ended" || prev.phase === "idle") {
            return prev.phase === "idle" && prev.errors.length === 0
              ? { ...prev, phase: "error", errors: [`connection: 会议连接已关闭（${event.code}）`] }
              : prev;
          }
          return {
            ...prev,
            phase: "ended",
            errors: event.wasClean ? prev.errors : [...prev.errors, `connection: 连接断开（${event.code}）`],
          };
        });
      };
    } catch (error) {
      const message = error instanceof Error ? error.message : String(error);
      setState((prev) => ({
        ...reduceMeetingEvent(prev, { type: "error", data: { code: "start", message } }),
        phase: "error",
      }));
    }
  }, [addError, closeSocket, handleEnvelope, playVoiceOut, revokeAudioUrls, stopCapture, stopPlayback]);

  const sendText = useCallback((text: string) => {
    const trimmed = text.trim();
    const ws = wsRef.current;
    if (!trimmed || !ws || ws.readyState !== WebSocket.OPEN) return false;
    ws.send(encodeClientFrame("input.text.append", { text: trimmed, role: "user" }));
    return true;
  }, []);

  const promoteDraft = useCallback((nodeId: string) => {
    const ws = wsRef.current;
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(encodeClientFrame("draft.promote", { node_id: nodeId }));
    }
  }, []);

  const updateConfig = useCallback((patch: {
    effort?: string;
    model_preset_id?: string;
    language?: string;
    stt?: string;
  }) => {
    const ws = wsRef.current;
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(encodeClientFrame("meeting.config_update", patch));
    }
  }, []);

  const control = useCallback((action: "pause_agent" | "resume_agent" | "interrupt" | "end_meeting") => {
    const ws = wsRef.current;
    if (action === "interrupt" || action === "end_meeting") {
      stopPlayback();
    }
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(encodeClientFrame("meeting.control", { action }));
    }
  }, [stopPlayback]);

  const startTalking = useCallback(async () => {
    const ws = wsRef.current;
    if (
      !ws ||
      ws.readyState !== WebSocket.OPEN ||
      recordingRef.current ||
      pendingStartRef.current
    ) {
      return;
    }
    if (typeof navigator === "undefined" || !navigator.mediaDevices?.getUserMedia) {
      addError(
        "mic",
        "当前环境不能使用麦克风（需要 localhost 或 HTTPS，且浏览器支持 getUserMedia）",
      );
      return;
    }
    const pending = (async () => {
      try {
        const stream = await navigator.mediaDevices.getUserMedia({
          audio: {
            echoCancellation: true,
            noiseSuppression: true,
            autoGainControl: true,
          },
        });
        const Ctor: typeof AudioContext =
          window.AudioContext ??
          (window as unknown as { webkitAudioContext: typeof AudioContext }).webkitAudioContext;
        const ctx = new Ctor();
        if (ctx.state === "suspended") {
          void ctx.resume().catch(() => undefined);
        }
        const source = ctx.createMediaStreamSource(stream);
        const processor = ctx.createScriptProcessor(4096, 1, 1);
        const gain = ctx.createGain();
        gain.gain.value = 0;
        const chunks: Int16Array[] = [];
        processor.onaudioprocess = (ev) => {
          if (ws.readyState !== WebSocket.OPEN) return;
          const input = ev.inputBuffer.getChannelData(0);
          const down = downsampleToRate(input, ctx.sampleRate, MEETING_AUDIO_RATE);
          const pcm = floatTo16BitPCM(down);
          chunks.push(pcm);
          const bytes = new Uint8Array(pcm.buffer, pcm.byteOffset, pcm.byteLength);
          ws.send(encodeMediaFrame(MEDIA_AUDIO_IN, seqRef.current++, bytes));
          let energy = 0;
          for (let i = 0; i < input.length; i += 1) energy += input[i] * input[i];
          const rms = Math.sqrt(energy / Math.max(1, input.length));
          setMeter(Math.min(1, rms * 6));
        };
        source.connect(processor);
        processor.connect(gain);
        gain.connect(ctx.destination);
        recordingRef.current = { ctx, stream, source, processor, gain, chunks };
        setRecording(true);
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error);
        addError("mic", `无法打开麦克风：${message}`);
      }
    })();
    pendingStartRef.current = pending;
    try {
      await pending;
    } finally {
      if (pendingStartRef.current === pending) pendingStartRef.current = null;
    }
  }, [addError]);

  const stopTalking = useCallback(() => {
    const pending = pendingStartRef.current;
    if (pending) {
      /* Released before getUserMedia resolved: stop as soon as it starts. */
      void pending.then(() => stopCapture(true));
      return;
    }
    stopCapture(true);
  }, [stopCapture]);

  const reset = useCallback(() => {
    stopCapture(false);
    stopPlayback();
    closeSocket();
    revokeAudioUrls();
    setState(createInitialMeetingState());
  }, [closeSocket, revokeAudioUrls, stopCapture, stopPlayback]);

  const setSpeak = useCallback((enabled: boolean) => {
    setSpeakReplies(enabled);
    if (!enabled) stopPlayback();
    try {
      window.localStorage.setItem("miniclaw.meeting.speak", enabled ? "on" : "off");
    } catch {
      /* localStorage unavailable */
    }
  }, [stopPlayback]);

  return {
    state,
    speechModels,
    defaultStt,
    modelCatalog,
    recording,
    meter,
    speakReplies,
    setSpeak,
    start,
    sendText,
    promoteDraft,
    updateConfig,
    control,
    startTalking,
    stopTalking,
    reset,
    refreshOptions,
  };
}
