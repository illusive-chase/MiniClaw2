import assert from "node:assert/strict";

import {
  MEDIA_AUDIO_IN,
  MEDIA_VOICE_OUT,
  appendVoiceMessage,
  createInitialMeetingState,
  decodeMediaFrame,
  downsampleToRate,
  encodeClientFrame,
  encodeMediaFrame,
  encodeWavPcm16,
  floatTo16BitPCM,
  formatSpeechProgress,
  meetingCatalogFromPresets,
  meetingPresetForProvider,
  meetingProviderForPreset,
  parseMeetingEnvelope,
  pcm16ToFloat32,
  reduceMeetingEvent,
} from "../src/meeting";

/* Wire encoding: 13-byte big-endian header + payload. */
{
  const payload = new Uint8Array([1, 2, 3, 4]);
  const frame = encodeMediaFrame(MEDIA_AUDIO_IN, 7, payload, 123.5);
  assert.equal(frame.byteLength, 17);
  const decoded = decodeMediaFrame(frame);
  assert.ok(decoded);
  assert.equal(decoded.kind, MEDIA_AUDIO_IN);
  assert.equal(decoded.seq, 7);
  assert.equal(decoded.ts, 123.5);
  assert.deepEqual(Array.from(decoded.payload), [1, 2, 3, 4]);
  assert.equal(decodeMediaFrame(new ArrayBuffer(5)), null);
  assert.equal(JSON.parse(encodeClientFrame("input.text.append", { text: "hi" })).type, "input.text.append");
  assert.deepEqual(parseMeetingEnvelope('{"type":"say","data":{"text":"ok"}}'), {
    type: "say", id: undefined, session: undefined, ts: undefined, data: { text: "ok" },
  });
  assert.equal(parseMeetingEnvelope("not json"), null);
}

/* PCM helpers convert and downsample without clipping. */
{
  const pcm = floatTo16BitPCM(new Float32Array([0, 1, -1, 0.5]));
  assert.deepEqual(Array.from(pcm), [0, 32767, -32768, 16384]);
  const down = downsampleToRate(new Float32Array([0, 1, 0, -1, 0, 1]), 48000, 24000);
  assert.equal(down.length, 3);
  const floats = pcm16ToFloat32(new Uint8Array(new Int16Array([0, 16384]).buffer));
  assert.equal(floats.length, 2);
  assert.equal(floats[1], 0.5);
}

/* Transcript records upsert by record_id: streaming partial -> final. */
{
  let state = createInitialMeetingState();
  state = reduceMeetingEvent(state, {
    type: "session.created",
    data: { session: "s_m1", meeting_id: "m1", provider: "claude", language: "zh", voice_local: true },
  });
  assert.equal(state.phase, "live");
  state = reduceMeetingEvent(state, {
    type: "live.transcript",
    data: { record_id: "r1", role: "agent", modality: "text", text: "你", final: false, ts: 1 },
  });
  state = reduceMeetingEvent(state, {
    type: "live.transcript",
    data: { record_id: "r1", role: "agent", modality: "text", text: "你好", final: true, ts: 2 },
  });
  assert.equal(state.transcripts.length, 1);
  assert.equal(state.transcripts[0].text, "你好");
  assert.equal(state.transcripts[0].final, true);
  state = reduceMeetingEvent(state, {
    type: "live.transcript",
    data: { record_id: "r2", role: "user", modality: "voice", text: "在吗", final: true, ts: 3 },
  });
  assert.deepEqual(state.transcripts.map((item) => item.record_id), ["r1", "r2"]);
  assert.equal(state.transcripts[1].modality, "voice");
}

/* Drafts are created/updated/deleted and carry promote outcomes. */
{
  let state = createInitialMeetingState();
  state = reduceMeetingEvent(state, {
    type: "draft.created",
    data: { node_id: "n1", label: "检查登录", prompt_excerpt: "检查登录流程", lane_id: "L1" },
  });
  state = reduceMeetingEvent(state, {
    type: "draft.updated",
    data: { node_id: "n1", fields: ["prompt_draft", "motivation"], label: "新标题" },
  });
  assert.equal(state.drafts.length, 1);
  assert.equal(state.drafts[0].label, "新标题");
  assert.deepEqual(state.drafts[0].updated_fields, ["prompt_draft", "motivation"]);
  state = reduceMeetingEvent(state, {
    type: "promote.result",
    data: { node_id: "n1", ok: true, code: null, message: "" },
  });
  assert.equal(state.drafts[0].promote?.ok, true);
  state = reduceMeetingEvent(state, { type: "draft.deleted", data: { node_id: "n1" } });
  assert.equal(state.drafts.length, 0);
}

/* Speech model progress, lane context, errors, and minutes. */
{
  let state = createInitialMeetingState();
  state = reduceMeetingEvent(state, {
    type: "speech.model",
    data: { spec: "whisper:small", state: "downloading", progress: 0.25 },
  });
  assert.match(formatSpeechProgress(state.speechModel), /25%/);
  state = reduceMeetingEvent(state, {
    type: "speech.model",
    data: { spec: "whisper:small", state: "ready", progress: 1 },
  });
  assert.match(formatSpeechProgress(state.speechModel), /已就绪/);
  state = reduceMeetingEvent(state, {
    type: "lane.context",
    data: { lane_id: "L1", title: "Work", mode: "auto" },
  });
  assert.equal(state.lane?.mode, "auto");
  state = reduceMeetingEvent(state, {
    type: "workspace.context",
    data: {
      project_id: "p1",
      project_name: "Demo",
      lane_id: "L1",
      lane_title: "Work",
      lane_mode: "auto",
    },
  });
  assert.equal(state.workspace?.project_id, "p1");
  assert.equal(state.workspace?.project_name, "Demo");
  assert.equal(state.workspace?.lane_title, "Work");
  assert.equal(state.lane?.mode, "auto");
  state = reduceMeetingEvent(state, {
    type: "workspace.context",
    data: { project_id: "", project_name: "", lane_id: "", lane_title: "", lane_mode: "manual" },
  });
  assert.equal(state.workspace?.project_id, "");
  assert.equal(state.lane, null);
  state = reduceMeetingEvent(state, {
    type: "error",
    data: { code: "audio", message: "No speech heard" },
  });
  assert.deepEqual(state.errors, ["audio: No speech heard"]);
  state = reduceMeetingEvent(state, {
    type: "meeting.minutes",
    data: { drafts_created: ["n1"], records: 2, gates_open: 1 },
  });
  assert.equal(state.phase, "ended");
  assert.deepEqual(state.minutes?.drafts_created, ["n1"]);
}

/* Voice-out frames decode as kind 3. */
{
  const frame = encodeMediaFrame(MEDIA_VOICE_OUT, 1, new Uint8Array([0, 0]));
  assert.equal(decodeMediaFrame(frame)?.kind, MEDIA_VOICE_OUT);
}

console.log("会议事件与 PCM 编解码回归通过");

/* Brain model catalog: presets grouped by predefined provider, with fallbacks. */
{
  const catalog = meetingCatalogFromPresets(
    [
      { id: "c1", label: "Claude", provider: "claude", model: "opus" },
      { id: "x1", label: "Codex", provider: "codex", model: "gpt" },
      { id: "a1", label: "AGY", provider: "agy", model: "gemini" },
      { id: "old", label: "Old", provider: "codex", model: "gpt-old", status: "compatibility" },
    ],
    "x1",
  );
  assert.deepEqual(catalog.providers.map((item) => item.provider), ["claude", "codex", "agy"]);
  assert.deepEqual(catalog.providers[1].models.map((item) => item.preset_id), ["x1"]);
  assert.equal(meetingProviderForPreset(catalog, "a1"), "agy");
  assert.equal(meetingProviderForPreset(catalog, "missing"), "");
  assert.equal(meetingPresetForProvider(catalog, "codex"), "x1");
  assert.equal(meetingPresetForProvider(catalog, "claude"), "c1");
  assert.equal(meetingPresetForProvider(catalog, "unknown"), "");
}

/* Voice messages: local playback bubble, then transcript or failure on it. */
{
  let state = createInitialMeetingState();
  state = reduceMeetingEvent(state, {
    type: "session.created",
    data: { session: "s_m1", meeting_id: "m1", provider: "claude", language: "zh", voice_local: true },
  });
  state = appendVoiceMessage(state, {
    utterance_id: "u_1",
    audio_url: "blob:voice-1",
    duration_ms: 1500,
  });
  assert.equal(state.transcripts.length, 1);
  assert.equal(state.transcripts[0].status, "transcribing");
  assert.equal(state.transcripts[0].audio_url, "blob:voice-1");
  assert.equal(state.transcripts[0].text, "");

  state = reduceMeetingEvent(state, {
    type: "live.transcript",
    data: {
      record_id: "r_server",
      role: "user",
      modality: "voice",
      text: "你好",
      final: true,
      ts: 5,
      language: "zh",
      utterance_id: "u_1",
    },
  });
  assert.equal(state.transcripts.length, 1);
  assert.equal(state.transcripts[0].record_id, "local_u_1");
  assert.equal(state.transcripts[0].status, "done");
  assert.equal(state.transcripts[0].text, "你好");
  assert.equal(state.transcripts[0].audio_url, "blob:voice-1");
  assert.equal(state.transcripts[0].audio_duration_ms, 1500);

  state = appendVoiceMessage(state, {
    utterance_id: "u_2",
    audio_url: "blob:voice-2",
    duration_ms: 900,
  });
  state = reduceMeetingEvent(state, {
    type: "error",
    data: { code: "audio", message: "没有检测到语音，请靠近麦克风再说一次", utterance_id: "u_2" },
  });
  assert.equal(state.transcripts.length, 2);
  assert.equal(state.transcripts[1].status, "error");
  assert.equal(state.transcripts[1].error, "没有检测到语音，请靠近麦克风再说一次");
  assert.deepEqual(state.errors, []);
  assert.equal(state.transcripts[0].status, "done");

  /* Errors without an utterance id stay in the global error list. */
  state = reduceMeetingEvent(state, {
    type: "error",
    data: { code: "audio", message: "没有收到语音" },
  });
  assert.deepEqual(state.errors, ["audio: 没有收到语音"]);
}

/* WAV container: RIFF header, PCM16 mono at the meeting rate. */
{
  const pcm = new Int16Array([0, 1000, -1000, 32767]);
  const blob = encodeWavPcm16([pcm], 24000);
  assert.equal(blob.size, 44 + 8);
  const bytes = new Uint8Array(await blob.arrayBuffer());
  const view = new DataView(bytes.buffer);
  const ascii = (start: number, length: number) =>
    String.fromCharCode(...bytes.slice(start, start + length));
  assert.equal(ascii(0, 4), "RIFF");
  assert.equal(ascii(8, 4), "WAVE");
  assert.equal(ascii(36, 4), "data");
  assert.equal(view.getUint32(24, true), 24000);
  assert.equal(view.getUint16(22, true), 1);
  assert.equal(view.getUint32(40, true), 8);
  assert.equal(view.getInt16(44, true), 0);
  assert.equal(view.getInt16(48, true), -1000);
}
