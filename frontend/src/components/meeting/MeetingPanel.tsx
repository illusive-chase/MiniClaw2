import { useEffect, useRef, useState } from "react";
import {
  CircleAlert,
  LoaderCircle,
  Mic,
  Pause,
  PhoneOff,
  Play,
  Radio,
  RotateCcw,
  Send,
  Square,
  Volume2,
  VolumeX,
  X,
} from "lucide-react";

import { listMeetingGates } from "../../api";
import {
  formatSpeechProgress,
  meetingCatalogFromPresets,
  meetingPresetForProvider,
  meetingProviderForPreset,
  type MeetingGateInfo,
} from "../../meeting";
import type { ModelPreset } from "../../types";
import { useMeetingSession } from "../../useMeetingSession";
import { DraftCard } from "./DraftCard";
import { MicMeter } from "./MicMeter";
import { VoiceMessage } from "./VoiceMessage";

const inputClass =
  "h-7 rounded-md border border-line bg-surface px-1.5 text-[11px] text-ink outline-none focus:border-line-strong";

export function MeetingPanel({
  open,
  onClose,
  modelPresets,
  defaultModelPresetId,
}: {
  open: boolean;
  onClose: () => void;
  modelPresets: ModelPreset[];
  defaultModelPresetId?: string;
}) {
  const meeting = useMeetingSession();
  const {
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
  } = meeting;

  const [text, setText] = useState("");
  const [stt, setStt] = useState(defaultStt);
  const [effort, setEffort] = useState("standard");
  const [language, setLanguage] = useState("zh");
  const [modelPreset, setModelPreset] = useState(defaultModelPresetId ?? "");
  const [paused, setPaused] = useState(false);
  const [gates, setGates] = useState<MeetingGateInfo[]>([]);
  const transcriptEndRef = useRef<HTMLDivElement | null>(null);
  const sttTouchedRef = useRef(false);
  const syncedRef = useRef(false);

  useEffect(() => {
    if (!sttTouchedRef.current) setStt(defaultStt);
  }, [defaultStt]);

  useEffect(() => {
    if (defaultModelPresetId && !modelPreset) setModelPreset(defaultModelPresetId);
  }, [defaultModelPresetId, modelPreset]);

  const activeProjectId = state.workspace?.project_id ?? "";

  useEffect(() => {
    if (!activeProjectId || state.phase !== "live") {
      setGates([]);
      return;
    }
    let cancelled = false;
    const load = () => {
      void listMeetingGates(activeProjectId)
        .then((items) => {
          if (!cancelled) setGates(items);
        })
        .catch(() => undefined);
    };
    load();
    const timer = window.setInterval(load, 4000);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [activeProjectId, state.phase]);

  useEffect(() => {
    transcriptEndRef.current?.scrollIntoView({ block: "end" });
  }, [state.transcripts.length, state.transcripts[state.transcripts.length - 1]?.text]);

  /* Send the panel's initial choices once the session is live, so the
     meeting brain follows the project's model preset rather than only the
     global default. */
  useEffect(() => {
    if (state.phase === "idle" || state.phase === "ended" || state.phase === "error") {
      syncedRef.current = false;
      return;
    }
    if (state.phase !== "live" || syncedRef.current) return;
    syncedRef.current = true;
    const patch: { model_preset_id?: string; language?: string; effort?: string } = {};
    if (modelPreset) patch.model_preset_id = modelPreset;
    if (language !== "zh") patch.language = language;
    if (effort !== "standard") patch.effort = effort;
    if (Object.keys(patch).length > 0) updateConfig(patch);
  }, [state.phase, modelPreset, language, effort, updateConfig]);

  const begin = () => {
    setPaused(false);
    void start(stt);
  };

  const submitText = () => {
    if (sendText(text)) setText("");
  };

  const phase = state.phase;
  const active = state.activity.active;
  const modelLabel = (spec: string) =>
    speechModels.find((model) => model.spec === spec)?.label ?? spec;
  const catalog =
    modelCatalog.providers.length > 0
      ? modelCatalog
      : meetingCatalogFromPresets(modelPresets, defaultModelPresetId ?? "");
  const effectivePreset =
    modelPreset || defaultModelPresetId || catalog.default_model_preset_id;
  const activeProvider =
    meetingProviderForPreset(catalog, effectivePreset) ||
    catalog.providers[0]?.provider ||
    "";
  const providerModels =
    catalog.providers.find((item) => item.provider === activeProvider)?.models ??
    [];
  const activeModelPreset = providerModels.some(
    (model) => model.preset_id === effectivePreset,
  )
    ? effectivePreset
    : providerModels[0]?.preset_id ?? "";
  const chooseProvider = (providerId: string) => {
    const nextPreset = meetingPresetForProvider(catalog, providerId);
    if (!nextPreset) return;
    setModelPreset(nextPreset);
    updateConfig({ model_preset_id: nextPreset });
  };
  const chooseModel = (presetId: string) => {
    if (!presetId) return;
    setModelPreset(presetId);
    updateConfig({ model_preset_id: presetId });
  };

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div className="flex items-center justify-between border-b border-line px-3 py-2.5">
        <div className="flex min-w-0 items-center gap-2">
          <Radio size={15} className={phase === "live" ? "text-state-running" : "text-ink-subtle"} />
          <span className="text-[12.5px] font-semibold text-ink-strong">会议模式</span>
          {phase === "live" && (
            <span className="truncate text-[10.5px] text-ink-subtle">
              {state.provider ?? "agent"} · {state.language}
            </span>
          )}
        </div>
        <button
          type="button"
          onClick={onClose}
          className="inline-flex h-7 w-7 items-center justify-center rounded-md text-ink-muted transition hover:bg-surface-sunken hover:text-ink"
          title="收起会议面板"
          aria-label="收起会议面板"
        >
          <X size={15} />
        </button>
      </div>

      <div className="flex min-h-0 flex-1 flex-col gap-3 overflow-y-auto px-3 py-3">
        {(phase === "idle" || phase === "error" || phase === "connecting") && (
          <div className="rounded-lg border border-line bg-surface p-3">
            {phase === "connecting" ? (
              <div className="flex items-center gap-2 text-[12px] text-ink-muted">
                <LoaderCircle size={14} className="animate-spin" /> 正在连接会议服务…
              </div>
            ) : (
              <>
                <p className="text-[12px] leading-relaxed text-ink-muted">
                  这是全局会议，可直接和 Agent 聊天；在对话中说出项目与车道后，
                  它可以读画布、写草稿、在你确认后提升执行。语音模型在本机运行。
                </p>
                <div className="mt-2.5 flex flex-col gap-2">
                  <label className="flex items-center gap-2 text-[11px] text-ink-muted">
                    <span className="w-14 shrink-0">语音模型</span>
                    <select
                      className={inputClass + " min-w-0 flex-1"}
                      value={stt}
                      onChange={(event) => {
                        sttTouchedRef.current = true;
                        setStt(event.target.value);
                      }}
                    >
                      {(speechModels.length > 0
                        ? speechModels
                        : [{ spec: defaultStt, label: defaultStt, installed: false }]
                      ).map((model) => (
                        <option key={model.spec} value={model.spec}>
                          {modelLabel(model.spec)}
                          {model.installed ? " · 已下载" : " · 首次使用自动下载"}
                        </option>
                      ))}
                    </select>
                  </label>
                  <button
                    type="button"
                    onClick={begin}
                    className="mt-1 inline-flex h-8 items-center justify-center gap-1.5 rounded-md bg-brand px-3 text-[12px] font-medium text-white transition hover:brightness-95 disabled:cursor-not-allowed disabled:opacity-40"
                  >
                    <Mic size={14} /> 开始会议
                  </button>
                </div>
              </>
            )}
          </div>
        )}

        {phase === "ended" && (
          <div className="rounded-lg border border-line bg-surface p-3">
            <div className="text-[12.5px] font-medium text-ink-strong">会议已结束</div>
            {state.minutes ? (
              <div className="mt-1.5 space-y-1 text-[11.5px] text-ink-muted">
                <div>记录条数：{state.minutes.records}</div>
                <div>创建草稿：{state.minutes.drafts_created.length}</div>
                {state.minutes.drafts_created.length > 0 && (
                  <div className="flex flex-wrap gap-1">
                    {state.minutes.drafts_created.map((id) => (
                      <span key={id} className="rounded bg-surface-sunken px-1.5 py-0.5 font-mono text-[10px]">
                        {id.slice(0, 8)}
                      </span>
                    ))}
                  </div>
                )}
              </div>
            ) : (
              <p className="mt-1 text-[11.5px] text-ink-muted">连接已关闭。</p>
            )}
            <button
              type="button"
              onClick={() => {
                reset();
                setPaused(false);
              }}
              className="mt-2.5 inline-flex h-7 items-center gap-1.5 rounded-md border border-line bg-surface px-2.5 text-[11.5px] text-ink transition hover:bg-surface-sunken"
            >
              <RotateCcw size={13} /> 重新开始
            </button>
          </div>
        )}

        {phase === "live" && (
          <>
            <div className="flex flex-wrap items-center gap-1.5">
              <span className="rounded-full bg-surface-sunken px-2 py-0.5 text-[10.5px] text-ink-muted">
                {state.workspace?.project_id
                  ? `${state.workspace.project_name}${state.workspace.lane_id ? ` · ${state.workspace.lane_title}` : " · 未选车道"}`
                  : "未选项目 · 可直接聊天"}
              </span>
              {state.workspace?.lane_id && (
                <span className="rounded-full bg-surface-sunken px-2 py-0.5 text-[10.5px] text-ink-muted">
                  {state.workspace.lane_mode === "auto" ? "自动车道" : "手动车道"}
                </span>
              )}
              <select
                className={inputClass}
                value={effort}
                onChange={(event) => {
                  setEffort(event.target.value);
                  updateConfig({ effort: event.target.value });
                }}
                title="思考强度"
              >
                <option value="fast">快速</option>
                <option value="standard">标准</option>
                <option value="deep">深入</option>
              </select>
              <select
                className={inputClass}
                value={language}
                onChange={(event) => {
                  setLanguage(event.target.value);
                  updateConfig({ language: event.target.value });
                }}
                title="会议语言"
              >
                <option value="zh">中文</option>
                <option value="en">English</option>
                <option value="ja">日本語</option>
              </select>
            </div>
            <div className="flex flex-wrap items-center gap-1.5">
              {catalog.providers.length > 0 && (
                <>
                  <select
                    className={inputClass + " max-w-[130px]"}
                    value={activeProvider}
                    onChange={(event) => chooseProvider(event.target.value)}
                    title="会议大脑 Provider"
                    aria-label="会议大脑 Provider"
                  >
                    {catalog.providers.map((provider) => (
                      <option key={provider.provider} value={provider.provider}>
                        {provider.label}
                      </option>
                    ))}
                  </select>
                  <select
                    className={inputClass + " max-w-[170px]"}
                    value={activeModelPreset}
                    onChange={(event) => chooseModel(event.target.value)}
                    title="会议大脑模型"
                    aria-label="会议大脑模型"
                  >
                    {providerModels.map((model) => (
                      <option key={model.preset_id} value={model.preset_id}>
                        {model.label || model.model}
                      </option>
                    ))}
                  </select>
                </>
              )}
              <select
                className={inputClass + " max-w-[180px]"}
                value={stt}
                onChange={(event) => {
                  sttTouchedRef.current = true;
                  setStt(event.target.value);
                  updateConfig({ stt: event.target.value });
                }}
                title="本地语音模型"
              >
                {(speechModels.length > 0
                  ? speechModels
                  : [{ spec: defaultStt, label: defaultStt }]
                ).map((model) => (
                  <option key={model.spec} value={model.spec}>
                    {modelLabel(model.spec)}
                  </option>
                ))}
              </select>
              <button
                type="button"
                onClick={() => setSpeak(!speakReplies)}
                className="inline-flex h-7 items-center gap-1 rounded-md border border-line bg-surface px-2 text-[11px] text-ink-muted transition hover:bg-surface-sunken hover:text-ink"
                title={speakReplies ? "关闭本机朗读" : "开启本机朗读"}
              >
                {speakReplies ? <Volume2 size={13} /> : <VolumeX size={13} />}
                {speakReplies ? "朗读开" : "朗读关"}
              </button>
            </div>

            {state.speechModel && state.speechModel.state !== "ready" && (
              <div
                className={
                  "rounded-md border px-2.5 py-1.5 text-[11px] " +
                  (state.speechModel.state === "error"
                    ? "border-state-error/40 bg-state-error-soft text-state-error"
                    : "border-line bg-surface text-ink-muted")
                }
              >
                <div>{formatSpeechProgress(state.speechModel)}</div>
                {state.speechModel.state === "downloading" && (
                  <div className="mt-1 h-1 overflow-hidden rounded-full bg-surface-sunken">
                    <div
                      className="h-full rounded-full bg-brand transition-[width]"
                      style={{ width: `${Math.round(state.speechModel.progress * 100)}%` }}
                    />
                  </div>
                )}
              </div>
            )}

            <div className="flex min-h-[120px] flex-1 flex-col gap-2 rounded-lg border border-line bg-surface p-2.5">
              {state.transcripts.length === 0 ? (
                <p className="text-[11.5px] text-ink-subtle">
                  还没有对话。输入文字，或按住下方按钮说话。
                </p>
              ) : (
                state.transcripts.map((item) => {
                  const isVoiceMessage =
                    item.role === "user" && item.modality === "voice" && Boolean(item.audio_url);
                  return (
                    <div
                      key={item.record_id}
                      className={
                        "max-w-[92%] rounded-lg px-2.5 py-1.5 text-[12px] leading-relaxed " +
                        (item.role === "user"
                          ? "self-end bg-brand-soft text-brand-ink"
                          : "self-start bg-surface-sunken text-ink-strong") +
                        (item.final || isVoiceMessage ? "" : " opacity-75")
                      }
                    >
                      <div className="mb-0.5 text-[10px] text-ink-subtle">
                        {item.role === "user" ? "你" : "助手"} · {item.modality === "voice" ? "语音" : "文字"}
                        {!item.final && !isVoiceMessage ? " · 生成中" : ""}
                      </div>
                      {isVoiceMessage ? (
                        <VoiceMessage
                          src={item.audio_url as string}
                          durationMs={item.audio_duration_ms ?? 0}
                          text={item.text}
                          status={item.status ?? "done"}
                          error={item.error}
                        />
                      ) : (
                        <div className="whitespace-pre-wrap break-words">{item.text}</div>
                      )}
                    </div>
                  );
                })
              )}
              {active && (
                <div className="self-start text-[11px] text-ink-muted">
                  <LoaderCircle size={12} className="mr-1 inline animate-spin" />
                  Agent 正在处理…
                </div>
              )}
              <div ref={transcriptEndRef} />
            </div>

            {state.drafts.length > 0 && (
              <div className="space-y-1.5">
                <div className="text-[11px] font-medium text-ink-muted">草稿</div>
                {state.drafts.map((draft) => (
                  <DraftCard
                    key={draft.node_id}
                    draft={draft}
                    onPromote={promoteDraft}
                  />
                ))}
              </div>
            )}

            {gates.length > 0 && (
              <div className="rounded-lg border border-state-waiting/40 bg-state-waiting-soft p-2.5 text-[11.5px] text-ink">
                <div className="font-medium">有 {gates.length} 个等待处理的门控</div>
                <ul className="mt-1 space-y-0.5 text-[11px] text-ink-muted">
                  {gates.slice(0, 4).map((gate) => (
                    <li key={gate.gate_id} className="truncate">
                      {gate.subtype === "permission" ? "权限" : "提问"}：{gate.summary || gate.tool_name}
                    </li>
                  ))}
                </ul>
                <div className="mt-1 text-[10.5px] text-ink-subtle">
                  权限类门控需要在画布处理，不能通过会议放行。
                </div>
              </div>
            )}

            {state.errors.length > 0 && (
              <div className="rounded-md border border-state-error/30 bg-state-error-soft px-2.5 py-1.5 text-[11px] text-state-error">
                {state.errors.map((error, index) => (
                  <div key={index} className="flex items-start gap-1">
                    <CircleAlert size={12} className="mt-0.5 shrink-0" />
                    <span className="break-words">{error}</span>
                  </div>
                ))}
              </div>
            )}
          </>
        )}

        {state.errors.length > 0 && phase !== "live" && (
          <div className="rounded-md border border-state-error/30 bg-state-error-soft px-2.5 py-1.5 text-[11px] text-state-error">
            {state.errors.map((error, index) => (
              <div key={index} className="flex items-start gap-1">
                <CircleAlert size={12} className="mt-0.5 shrink-0" />
                <span className="break-words">{error}</span>
              </div>
            ))}
          </div>
        )}
      </div>

      {phase === "live" && (
        <div className="border-t border-line px-3 py-2.5">
          <div className="flex items-center gap-1.5">
            <input
              value={text}
              onChange={(event) => setText(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === "Enter" && !event.shiftKey) {
                  event.preventDefault();
                  submitText();
                }
              }}
              placeholder="输入文字对会议说…"
              className="h-8 min-w-0 flex-1 rounded-md border border-line bg-surface px-2.5 text-[12px] text-ink outline-none placeholder:text-ink-subtle focus:border-line-strong"
            />
            <button
              type="button"
              onClick={submitText}
              disabled={!text.trim()}
              className="inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-md bg-brand text-white transition hover:brightness-95 disabled:cursor-not-allowed disabled:opacity-40"
              title="发送文字"
              aria-label="发送文字"
            >
              <Send size={14} />
            </button>
          </div>
          <div className="mt-2 flex items-center gap-1.5">
            <button
              type="button"
              onPointerDown={(event) => {
                event.preventDefault();
                try {
                  event.currentTarget.setPointerCapture(event.pointerId);
                } catch {
                  /* pointer capture unavailable */
                }
                void startTalking();
              }}
              onPointerUp={(event) => {
                event.preventDefault();
                stopTalking();
              }}
              onPointerCancel={() => {
                stopTalking();
              }}
              disabled={!open}
              className={
                "inline-flex h-8 flex-1 touch-none select-none items-center justify-center gap-1.5 rounded-md border text-[12px] font-medium transition " +
                (recording
                  ? "border-state-error bg-state-error-soft text-state-error"
                  : "border-line bg-surface text-ink hover:bg-surface-sunken")
              }
              title="按住说话"
            >
              {recording ? <Square size={13} /> : <Mic size={13} />}
              {recording ? "松开结束" : "按住说话"}
            </button>
            <button
              type="button"
              onClick={() => control("interrupt")}
              className="inline-flex h-8 items-center gap-1 rounded-md border border-line bg-surface px-2 text-[11.5px] text-ink-muted transition hover:bg-surface-sunken hover:text-ink"
              title="打断当前回复"
            >
              <Square size={12} /> 打断
            </button>
            <button
              type="button"
              onClick={() => {
                control(paused ? "resume_agent" : "pause_agent");
                setPaused(!paused);
              }}
              className="inline-flex h-8 items-center gap-1 rounded-md border border-line bg-surface px-2 text-[11.5px] text-ink-muted transition hover:bg-surface-sunken hover:text-ink"
              title={paused ? "继续 Agent" : "暂停 Agent"}
            >
              {paused ? <Play size={12} /> : <Pause size={12} />}
            </button>
            <button
              type="button"
              onClick={() => control("end_meeting")}
              className="inline-flex h-8 items-center gap-1 rounded-md border border-line bg-surface px-2 text-[11.5px] text-ink-muted transition hover:border-state-error/50 hover:text-state-error"
              title="结束会议"
            >
              <PhoneOff size={12} />
            </button>
          </div>
          <div className="mt-2">
            <MicMeter level={meter} recording={recording} />
          </div>
        </div>
      )}
    </div>
  );
}
