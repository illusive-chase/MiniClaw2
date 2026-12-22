/**
 * Meeting mode pure logic: wire encoding/decoding, state reduction over server
 * events, and PCM helpers for push-to-talk. No React or browser globals here,
 * so the Node test runner can exercise it directly.
 */

export const MEETING_AUDIO_RATE = 24000;
export const MEDIA_AUDIO_IN = 2;
export const MEDIA_VOICE_OUT = 3;
export const MEDIA_HEADER_BYTES = 13;

export type MeetingRole = "user" | "agent";
export type MeetingModality = "text" | "voice";

export type MeetingEnvelope = {
  type: string;
  id?: string;
  session?: string;
  ts?: number;
  data?: Record<string, unknown>;
};

export type MeetingSpeechModel = {
  spec: string;
  label: string;
  size_bytes: number;
  languages: string[];
  installed: boolean;
  runtime_available: boolean;
};

export type MeetingLaneInfo = {
  lane_id: string;
  title: string;
  mode: "manual" | "auto";
  archived?: boolean;
};

export type MeetingGateInfo = {
  gate_id: string;
  node_id: string;
  subtype: "permission" | "ask_user";
  tool_name?: string;
  summary?: string;
};

export type MeetingModelOption = {
  preset_id: string;
  label: string;
  model: string;
  description?: string;
};

export type MeetingProviderOption = {
  provider: string;
  label: string;
  models: MeetingModelOption[];
};

export type MeetingModelCatalog = {
  default_model_preset_id: string;
  providers: MeetingProviderOption[];
};

export type MeetingTokenResponse = {
  meeting_id: string;
  project_id?: string;
  ws_url: string;
  meeting_server: string;
  join_token: string;
  expires_at: number;
  protocol: string;
  audio_rate: number;
  speech?: { stt: string; models: MeetingSpeechModel[] };
  models?: MeetingModelCatalog;
};

export type MeetingWorkspaceContext = {
  project_id: string;
  project_name: string;
  lane_id: string;
  lane_title: string;
  lane_mode: "manual" | "auto";
};

export type MeetingConfigView = {
  language?: string;
  agent?: { effort?: string; model_preset_id?: string };
  speech?: { stt?: string; tts?: string };
};

export type MeetingVoiceStatus = "transcribing" | "done" | "error";

export type MeetingTranscriptItem = {
  record_id: string;
  role: MeetingRole;
  modality: MeetingModality;
  text: string;
  final: boolean;
  ts: number;
  language: string;
  /** Client-chosen id of a recorded voice message; echoed by the server. */
  utterance_id?: string;
  /** Object URL of the recorded audio so the user can replay the message. */
  audio_url?: string;
  audio_duration_ms?: number;
  status?: MeetingVoiceStatus;
  error?: string;
};

export type MeetingDraftItem = {
  node_id: string;
  label: string;
  prompt_excerpt: string;
  lane_id: string;
  updated_fields: string[];
  promote?: { ok: boolean; code: string | null; message: string };
};

export type MeetingMinutes = {
  topic: string;
  summary: string;
  decisions: string[];
  drafts_created: string[];
  gates_open: number;
  records: number;
};

export type SpeechModelStatus = {
  spec: string;
  state: "downloading" | "loading" | "ready" | "error";
  progress: number;
  message: string;
};

export type MeetingPhase = "idle" | "connecting" | "live" | "ended" | "error";

export type MeetingState = {
  phase: MeetingPhase;
  meetingId: string;
  sessionId: string;
  provider: string | null;
  language: string;
  voiceLocal: boolean;
  activity: { who: MeetingRole; active: boolean; interrupted: boolean };
  transcripts: MeetingTranscriptItem[];
  drafts: MeetingDraftItem[];
  lane: { lane_id: string; title: string; mode: "manual" | "auto" } | null;
  workspace: MeetingWorkspaceContext | null;
  speechModel: SpeechModelStatus | null;
  config: MeetingConfigView | null;
  minutes: MeetingMinutes | null;
  gates: MeetingGateInfo[];
  errors: string[];
  lastSay: string;
};

export function createInitialMeetingState(): MeetingState {
  return {
    phase: "idle",
    meetingId: "",
    sessionId: "",
    provider: null,
    language: "zh",
    voiceLocal: true,
    activity: { who: "agent", active: false, interrupted: false },
    transcripts: [],
    drafts: [],
    lane: null,
    workspace: null,
    speechModel: null,
    config: null,
    minutes: null,
    gates: [],
    errors: [],
    lastSay: "",
  };
}

function str(value: unknown, fallback = ""): string {
  return typeof value === "string" ? value : fallback;
}

function num(value: unknown, fallback = 0): number {
  return typeof value === "number" && Number.isFinite(value) ? value : fallback;
}

function bool(value: unknown, fallback = false): boolean {
  return typeof value === "boolean" ? value : fallback;
}

function strList(value: unknown): string[] {
  return Array.isArray(value) ? value.filter((item): item is string => typeof item === "string") : [];
}

function asRecord(value: unknown): Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {};
}


const MEETING_PROVIDER_ORDER = ["claude", "tclaude", "codex", "agy"];
const MEETING_PROVIDER_LABELS: Record<string, string> = {
  claude: "Claude Code",
  tclaude: "TClaude",
  codex: "Codex",
  agy: "Antigravity",
};

export function emptyMeetingModelCatalog(): MeetingModelCatalog {
  return { default_model_preset_id: "", providers: [] };
}

export function meetingCatalogFromPresets(
  presets: Array<{
    id: string;
    label?: string;
    provider: string;
    model: string;
    description?: string;
    status?: string;
  }>,
  defaultPresetId = "",
): MeetingModelCatalog {
  const grouped = new Map<string, MeetingModelOption[]>();
  for (const preset of presets) {
    if (preset.status && preset.status !== "active") continue;
    const list = grouped.get(preset.provider) ?? [];
    list.push({
      preset_id: preset.id,
      label: preset.label || preset.id,
      model: preset.model,
      description: preset.description ?? "",
    });
    grouped.set(preset.provider, list);
  }
  const providers: MeetingProviderOption[] = [];
  for (const provider of MEETING_PROVIDER_ORDER) {
    const models = grouped.get(provider);
    if (models && models.length > 0) {
      providers.push({
        provider,
        label: MEETING_PROVIDER_LABELS[provider] ?? provider,
        models,
      });
    }
  }
  for (const [provider, models] of grouped) {
    if (!MEETING_PROVIDER_ORDER.includes(provider)) {
      providers.push({
        provider,
        label: MEETING_PROVIDER_LABELS[provider] ?? provider,
        models,
      });
    }
  }
  return { default_model_preset_id: defaultPresetId, providers };
}

export function meetingProviderForPreset(
  catalog: MeetingModelCatalog,
  presetId: string,
): string {
  if (!presetId) return "";
  for (const provider of catalog.providers) {
    if (provider.models.some((model) => model.preset_id === presetId)) {
      return provider.provider;
    }
  }
  return "";
}

export function meetingPresetForProvider(
  catalog: MeetingModelCatalog,
  providerId: string,
): string {
  const provider = catalog.providers.find((item) => item.provider === providerId);
  if (!provider || provider.models.length === 0) return "";
  const preferred = provider.models.find(
    (model) => model.preset_id === catalog.default_model_preset_id,
  );
  return (preferred ?? provider.models[0]).preset_id;
}

export function encodeClientFrame(type: string, data: Record<string, unknown> = {}): string {
  return JSON.stringify({ type, data });
}

export function parseMeetingEnvelope(raw: string): MeetingEnvelope | null {
  try {
    const parsed = JSON.parse(raw) as unknown;
    const record = asRecord(parsed);
    const type = str(record.type);
    if (!type) return null;
    return {
      type,
      id: typeof record.id === "string" ? record.id : undefined,
      session: typeof record.session === "string" ? record.session : undefined,
      ts: typeof record.ts === "number" ? record.ts : undefined,
      data: asRecord(record.data),
    };
  } catch {
    return null;
  }
}

export function encodeMediaFrame(
  kind: number,
  seq: number,
  payload: Uint8Array,
  ts: number = Date.now() / 1000,
): ArrayBuffer {
  const buffer = new ArrayBuffer(MEDIA_HEADER_BYTES + payload.byteLength);
  const view = new DataView(buffer);
  view.setUint8(0, kind);
  view.setFloat64(1, ts, false);
  view.setUint32(9, seq >>> 0, false);
  new Uint8Array(buffer, MEDIA_HEADER_BYTES).set(payload);
  return buffer;
}

export function decodeMediaFrame(
  buffer: ArrayBuffer,
): { kind: number; ts: number; seq: number; payload: Uint8Array } | null {
  if (buffer.byteLength < MEDIA_HEADER_BYTES) return null;
  const view = new DataView(buffer);
  return {
    kind: view.getUint8(0),
    ts: view.getFloat64(1, false),
    seq: view.getUint32(9, false),
    payload: new Uint8Array(buffer, MEDIA_HEADER_BYTES),
  };
}

export function floatTo16BitPCM(input: Float32Array): Int16Array {
  const out = new Int16Array(input.length);
  for (let i = 0; i < input.length; i += 1) {
    const sample = Math.max(-1, Math.min(1, input[i]));
    out[i] = sample < 0 ? Math.round(sample * 0x8000) : Math.round(sample * 0x7fff);
  }
  return out;
}

export function downsampleToRate(
  input: Float32Array,
  fromRate: number,
  toRate: number,
): Float32Array {
  if (fromRate <= 0 || toRate <= 0) return new Float32Array(0);
  if (fromRate === toRate || input.length === 0) return input;
  const ratio = fromRate / toRate;
  const length = Math.max(1, Math.floor(input.length / ratio));
  const out = new Float32Array(length);
  for (let i = 0; i < length; i += 1) {
    const x = i * ratio;
    const j = Math.floor(x);
    const frac = x - j;
    const s0 = input[Math.min(j, input.length - 1)];
    const s1 = input[Math.min(j + 1, input.length - 1)];
    out[i] = s0 + (s1 - s0) * frac;
  }
  return out;
}

export function newUtteranceId(): string {
  const cryptoObj = typeof globalThis !== "undefined" ? globalThis.crypto : undefined;
  if (cryptoObj && typeof cryptoObj.randomUUID === "function") {
    return "u_" + cryptoObj.randomUUID().replace(/-/g, "").slice(0, 16);
  }
  return "u_" + Math.random().toString(36).slice(2, 10) + Date.now().toString(36);
}

/** Wrap mono PCM16LE chunks in a RIFF/WAVE container for chat-style playback. */
export function encodeWavPcm16(
  chunks: Int16Array[],
  sampleRate: number = MEETING_AUDIO_RATE,
): Blob {
  let sampleCount = 0;
  for (const chunk of chunks) sampleCount += chunk.length;
  const dataBytes = sampleCount * 2;
  const buffer = new ArrayBuffer(44 + dataBytes);
  const view = new DataView(buffer);
  const writeAscii = (offset: number, text: string) => {
    for (let i = 0; i < text.length; i += 1) view.setUint8(offset + i, text.charCodeAt(i));
  };
  writeAscii(0, "RIFF");
  view.setUint32(4, 36 + dataBytes, true);
  writeAscii(8, "WAVE");
  writeAscii(12, "fmt ");
  view.setUint32(16, 16, true);
  view.setUint16(20, 1, true);
  view.setUint16(22, 1, true);
  view.setUint32(24, sampleRate, true);
  view.setUint32(28, sampleRate * 2, true);
  view.setUint16(32, 2, true);
  view.setUint16(34, 16, true);
  writeAscii(36, "data");
  view.setUint32(40, dataBytes, true);
  let offset = 44;
  for (const chunk of chunks) {
    const bytes = new Uint8Array(chunk.buffer, chunk.byteOffset, chunk.byteLength);
    new Uint8Array(buffer, offset, bytes.byteLength).set(bytes);
    offset += bytes.byteLength;
  }
  return new Blob([buffer], { type: "audio/wav" });
}

export function appendVoiceMessage(
  state: MeetingState,
  input: {
    utterance_id: string;
    audio_url: string;
    duration_ms: number;
    ts?: number;
  },
): MeetingState {
  const item: MeetingTranscriptItem = {
    record_id: `local_${input.utterance_id}`,
    role: "user",
    modality: "voice",
    text: "",
    final: false,
    ts: input.ts ?? Date.now() / 1000,
    language: state.language,
    utterance_id: input.utterance_id,
    audio_url: input.audio_url,
    audio_duration_ms: Math.max(0, Math.round(input.duration_ms)),
    status: "transcribing",
  };
  return { ...state, transcripts: [...state.transcripts, item] };
}

export function pcm16ToFloat32(payload: Uint8Array): Float32Array {
  const length = Math.floor(payload.byteLength / 2);
  const view = new DataView(payload.buffer, payload.byteOffset, length * 2);
  const out = new Float32Array(length);
  for (let i = 0; i < length; i += 1) {
    out[i] = view.getInt16(i * 2, true) / 0x8000;
  }
  return out;
}

function upsertById<T extends { record_id?: string; node_id?: string; gate_id?: string }>(
  list: T[],
  key: "record_id" | "node_id" | "gate_id",
  id: string,
  update: (current: T | undefined) => T,
): T[] {
  const index = list.findIndex((item) => item[key] === id);
  if (index < 0) return [...list, update(undefined)];
  const next = list.slice();
  next[index] = update(list[index]);
  return next;
}

function capErrors(errors: string[]): string[] {
  return errors.length > 6 ? errors.slice(-6) : errors;
}

export function reduceMeetingEvent(state: MeetingState, event: MeetingEnvelope): MeetingState {
  const data = asRecord(event.data);
  switch (event.type) {
    case "session.created":
      return {
        ...state,
        phase: "live",
        sessionId: str(data.session, state.sessionId),
        meetingId: str(data.meeting_id, state.meetingId),
        provider: typeof data.provider === "string" ? data.provider : state.provider,
        language: str(data.language, state.language),
        voiceLocal: bool(data.voice_local, state.voiceLocal),
      };
    case "live.state":
      return {
        ...state,
        provider: typeof data.provider === "string" ? data.provider : state.provider,
        language: str(data.language, state.language),
      };
    case "live.activity":
      return {
        ...state,
        activity: {
          who: data.who === "user" ? "user" : "agent",
          active: bool(data.active),
          interrupted: bool(data.interrupted),
        },
      };
    case "live.transcript": {
      const recordId = str(data.record_id);
      const utteranceId = str(data.utterance_id);
      const role: MeetingRole = data.role === "agent" ? "agent" : "user";
      const modality: MeetingModality = data.modality === "voice" ? "voice" : "text";
      const final = bool(data.final, false);
      const apply = (current: MeetingTranscriptItem | undefined): MeetingTranscriptItem => ({
        record_id: current?.record_id ?? recordId,
        role: current?.role ?? role,
        modality: current?.modality ?? modality,
        text: str(data.text, current?.text ?? ""),
        final: bool(data.final, current?.final ?? false),
        ts: num(data.ts, current?.ts ?? 0),
        language: str(data.language, current?.language ?? state.language),
        utterance_id: current?.utterance_id ?? (utteranceId || undefined),
        audio_url: current?.audio_url,
        audio_duration_ms: current?.audio_duration_ms,
        status: current?.status === "error"
          ? "error"
          : final || !utteranceId
            ? (modality === "voice" ? "done" : current?.status)
            : current?.status,
        error: current?.error,
      });
      if (utteranceId) {
        const index = state.transcripts.findIndex((item) => item.utterance_id === utteranceId);
        if (index >= 0) {
          const next = state.transcripts.slice();
          next[index] = apply(state.transcripts[index]);
          return { ...state, transcripts: next };
        }
      }
      if (!recordId) return state;
      return {
        ...state,
        transcripts: upsertById(state.transcripts, "record_id", recordId, apply),
      };
    }
    case "say": {
      const text = str(data.text);
      return text ? { ...state, lastSay: text } : state;
    }
    case "error": {
      const message = str(data.message, "unknown error");
      const code = str(data.code);
      const utteranceId = str(data.utterance_id);
      if (utteranceId) {
        const index = state.transcripts.findIndex((item) => item.utterance_id === utteranceId);
        if (index >= 0) {
          const next = state.transcripts.slice();
          next[index] = {
            ...next[index],
            status: "error",
            error: message,
            final: true,
          };
          return { ...state, transcripts: next };
        }
      }
      const line = code ? `${code}: ${message}` : message;
      return { ...state, errors: capErrors([...state.errors, line]) };
    }
    case "lane.context":
      return {
        ...state,
        lane: {
          lane_id: str(data.lane_id),
          title: str(data.title, str(data.lane_id)),
          mode: data.mode === "auto" ? "auto" : "manual",
        },
      };
    case "workspace.context":
      return {
        ...state,
        workspace: {
          project_id: str(data.project_id),
          project_name: str(data.project_name, str(data.project_id)),
          lane_id: str(data.lane_id),
          lane_title: str(data.lane_title, str(data.lane_id)),
          lane_mode: data.lane_mode === "auto" ? "auto" : "manual",
        },
        lane: data.lane_id
          ? {
              lane_id: str(data.lane_id),
              title: str(data.lane_title, str(data.lane_id)),
              mode: data.lane_mode === "auto" ? "auto" : "manual",
            }
          : null,
      };
    case "meeting.config":
      return { ...state, config: asRecord(data.config) as MeetingConfigView };
    case "meeting.minutes":
      return {
        ...state,
        phase: "ended",
        minutes: {
          topic: str(data.topic),
          summary: str(data.summary),
          decisions: strList(data.decisions),
          drafts_created: strList(data.drafts_created),
          gates_open: num(data.gates_open),
          records: num(data.records),
        },
      };
    case "speech.model":
      return {
        ...state,
        speechModel: {
          spec: str(data.spec),
          state:
            data.state === "loading" ||
            data.state === "ready" ||
            data.state === "error" ||
            data.state === "downloading"
              ? data.state
              : "downloading",
          progress: Math.max(0, Math.min(1, num(data.progress))),
          message: str(data.message),
        },
      };
    case "draft.created": {
      const nodeId = str(data.node_id);
      if (!nodeId) return state;
      return {
        ...state,
        drafts: upsertById(state.drafts, "node_id", nodeId, (current) => ({
          node_id: nodeId,
          label: str(data.label, current?.label ?? ""),
          prompt_excerpt: str(data.prompt_excerpt, current?.prompt_excerpt ?? ""),
          lane_id: str(data.lane_id, current?.lane_id ?? ""),
          updated_fields: current?.updated_fields ?? [],
          promote: current?.promote,
        })),
      };
    }
    case "draft.updated": {
      const nodeId = str(data.node_id);
      if (!nodeId) return state;
      return {
        ...state,
        drafts: upsertById(state.drafts, "node_id", nodeId, (current) => ({
          node_id: nodeId,
          label: str(data.label, current?.label ?? ""),
          prompt_excerpt: current?.prompt_excerpt ?? "",
          lane_id: current?.lane_id ?? "",
          updated_fields: strList(data.fields),
          promote: current?.promote,
        })),
      };
    }
    case "draft.deleted": {
      const nodeId = str(data.node_id);
      return nodeId
        ? { ...state, drafts: state.drafts.filter((draft) => draft.node_id !== nodeId) }
        : state;
    }
    case "promote.result": {
      const nodeId = str(data.node_id);
      if (!nodeId) return state;
      const result = {
        ok: bool(data.ok),
        code: typeof data.code === "string" ? data.code : null,
        message: str(data.message),
      };
      return {
        ...state,
        drafts: upsertById(state.drafts, "node_id", nodeId, (current) => ({
          node_id: nodeId,
          label: current?.label ?? "",
          prompt_excerpt: current?.prompt_excerpt ?? "",
          lane_id: current?.lane_id ?? "",
          updated_fields: current?.updated_fields ?? [],
          promote: result,
        })),
      };
    }
    default:
      return state;
  }
}

export function formatSpeechProgress(model: SpeechModelStatus | null): string {
  if (!model) return "";
  switch (model.state) {
    case "downloading":
      return `正在下载语音模型 ${model.spec}… ${Math.round(model.progress * 100)}%`;
    case "loading":
      return `正在加载语音模型 ${model.spec}…`;
    case "ready":
      return `语音模型 ${model.spec} 已就绪`;
    case "error":
      return `语音模型 ${model.spec} 不可用：${model.message || "未知错误"}`;
  }
}
