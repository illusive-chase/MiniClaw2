import { useEffect, useRef, useState } from "react";
import {
  CircleAlert,
  Eye,
  EyeOff,
  History,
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

import {
  attachMeetingRelay,
  detachMeetingRelay,
  getMeetingRelayStatus,
  listMeetingGates,
} from "../../api";
import {
  formatSpeechProgress,
  meetingCatalogFromPresets,
  meetingModelOptions,
  type MeetingGateInfo,
} from "../../meeting";
import type { MeetingRelayStatus, ModelPreset } from "../../types";
import { useMeetingSession } from "../../useMeetingSession";
import { DraftCard } from "./DraftCard";
import { MeetingHistoryView } from "./MeetingHistoryView";
import { MeetingTimeline } from "./MeetingTimeline";
import { MicMeter } from "./MicMeter";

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
  const [showHistory, setShowHistory] = useState(false);
  const [showReadOnly, setShowReadOnly] = useState(false);
  const [relay, setRelay] = useState<MeetingRelayStatus | null>(null);
  const [relayBusy, setRelayBusy] = useState(false);
  const [relayError, setRelayError] = useState("");
  const transcriptEndRef = useRef<HTMLDivElement | null>(null);
  const sttTouchedRef = useRef(false);
  const composingRef = useRef(false);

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
    if (state.phase !== "live" || !state.meetingId) {
      setRelay(null);
      return;
    }
    let cancelled = false;
    const load = () => {
      void getMeetingRelayStatus()
        .then((status) => {
          if (!cancelled) setRelay(status);
        })
        .catch(() => undefined);
    };
    load();
    return () => {
      cancelled = true;
    };
  }, [state.phase, state.meetingId]);

  const toggleRelay = () => {
    if (relayBusy || !state.meetingId) return;
    setRelayBusy(true);
    setRelayError("");
    const action = relay?.attached
      ? detachMeetingRelay(state.meetingId)
      : attachMeetingRelay(state.meetingId);
    void action
      .then((status) => setRelay(status))
      .catch((error: unknown) => {
        setRelayError(error instanceof Error ? error.message : "企微同步操作失败");
        return getMeetingRelayStatus().then(setRelay).catch(() => undefined);
      })
      .finally(() => setRelayBusy(false));
  };

  useEffect(() => {
    if (showHistory) return;
    transcriptEndRef.current?.scrollIntoView({ block: "end" });
  }, [
    showHistory,
    state.actions.length,
    state.transcripts.length,
    state.transcripts[state.transcripts.length - 1]?.text,
  ]);

  const begin = () => {
    setPaused(false);
    void start({
      stt,
      modelPresetId: effectiveModelPreset,
      effort,
      language,
    });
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
  const modelOptions = meetingModelOptions(catalog);
  const wantedPreset =
    modelPreset || defaultModelPresetId || catalog.default_model_preset_id;
  const effectiveModelPreset = modelOptions.some(
    (option) => option.preset_id === wantedPreset,
  )
    ? wantedPreset
    : modelOptions[0]?.preset_id ?? "";
  const chooseModel = (presetId: string) => {
    if (!presetId) return;
    setModelPreset(presetId);
    if (phase === "live") updateConfig({ model_preset_id: presetId });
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
        <div className="flex items-center gap-0.5">
          {phase === "live" && (
            <button
              type="button"
              onClick={toggleRelay}
              disabled={relayBusy || !relay?.available}
              className={
                "inline-flex h-7 items-center gap-1 rounded-md px-1.5 text-[11px] transition hover:bg-surface-sunken " +
                (relay?.attached
                  ? "bg-brand-soft text-brand-ink"
                  : "text-ink-muted hover:text-ink") +
                (relay && !relay.available ? " cursor-not-allowed opacity-50" : "")
              }
              title={
                relay?.attached
                  ? "关闭企微同步"
                  : relay && !relay.available
                    ? relay.reason || "企业微信未就绪"
                    : "开启企微同步"
              }
              aria-pressed={Boolean(relay?.attached)}
            >
              {relayBusy ? (
                <LoaderCircle size={13} className="animate-spin" />
              ) : (
                <Send size={13} />
              )}
              {relay?.attached ? "企微同步中" : "企微同步"}
            </button>
          )}
          <button
            type="button"
            onClick={() => setShowHistory(!showHistory)}
            className={
              "inline-flex h-7 items-center gap-1 rounded-md px-1.5 text-[11px] transition hover:bg-surface-sunken hover:text-ink " +
              (showHistory ? "bg-surface-sunken text-ink" : "text-ink-muted")
            }
            title="历史会议"
            aria-label="历史会议"
            aria-pressed={showHistory}
          >
            <History size={14} /> 历史
          </button>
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
      </div>

      {relayError && (
        <div className="border-b border-line px-3 py-1.5 text-[11px] text-state-error">
          {relayError}
        </div>
      )}

      <div className="flex min-h-0 flex-1 flex-col gap-3 overflow-y-auto px-3 py-3">
        {showHistory && (
          <MeetingHistoryView
            currentMeetingId={state.meetingId}
            onBack={() => setShowHistory(false)}
          />
        )}
        {!showHistory && (phase === "idle" || phase === "error" || phase === "connecting") && (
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
                  {modelOptions.length > 0 && (
                    <label className="flex items-center gap-2 text-[11px] text-ink-muted">
                      <span className="w-14 shrink-0">大脑模型</span>
                      <select
                        className={inputClass + " min-w-0 flex-1"}
                        value={effectiveModelPreset}
                        onChange={(event) => chooseModel(event.target.value)}
                        title="会议大脑模型"
                        aria-label="会议大脑模型"
                      >
                        {modelOptions.map((option) => (
                          <option key={option.preset_id} value={option.preset_id}>
                            {option.provider_label} · {option.label}
                          </option>
                        ))}
                      </select>
                    </label>
                  )}
                  <div className="flex items-center gap-2">
                    <label className="flex min-w-0 flex-1 items-center gap-2 text-[11px] text-ink-muted">
                      <span className="w-14 shrink-0">思考强度</span>
                      <select
                        className={inputClass + " min-w-0 flex-1"}
                        value={effort}
                        onChange={(event) => setEffort(event.target.value)}
                        title="思考强度"
                      >
                        <option value="fast">快速</option>
                        <option value="standard">标准</option>
                        <option value="deep">深入</option>
                      </select>
                    </label>
                    <label className="flex min-w-0 flex-1 items-center gap-2 text-[11px] text-ink-muted">
                      <span className="shrink-0">语言</span>
                      <select
                        className={inputClass + " min-w-0 flex-1"}
                        value={language}
                        onChange={(event) => setLanguage(event.target.value)}
                        title="会议语言"
                      >
                        <option value="zh">中文</option>
                        <option value="en">English</option>
                        <option value="ja">日本語</option>
                      </select>
                    </label>
                  </div>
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

        {!showHistory && phase === "ended" && (
          <div className="rounded-lg border border-line bg-surface p-3">
            <div className="text-[12.5px] font-medium text-ink-strong">会议已结束</div>
            <div className="mt-1 space-y-1 text-[11.5px] text-ink-muted">
              {state.minutes ? (
                <div className="flex flex-wrap gap-x-3">
                  <span>记录 {state.minutes.records} 条</span>
                  <span>操作 {state.minutes.actions} 次</span>
                  <span>新建草稿 {state.minutes.drafts_created.length} 个</span>
                </div>
              ) : (
                <div>连接已关闭。</div>
              )}
              <div className="text-[10.5px] text-ink-subtle">
                {state.minutes && !state.minutes.history
                  ? "这场会议没有保存到本机历史。"
                  : "下面的对话、录音和操作已保存在本机，可随时从「历史」打开复盘。"}
              </div>
            </div>
            <div className="mt-2.5 flex flex-wrap gap-1.5">
              <button
                type="button"
                onClick={() => {
                  reset();
                  setPaused(false);
                }}
                className="inline-flex h-7 items-center gap-1.5 rounded-md border border-line bg-surface px-2.5 text-[11.5px] text-ink transition hover:bg-surface-sunken"
              >
                <RotateCcw size={13} /> 开始新会议
              </button>
              <button
                type="button"
                onClick={() => setShowHistory(true)}
                className="inline-flex h-7 items-center gap-1.5 rounded-md border border-line bg-surface px-2.5 text-[11.5px] text-ink transition hover:bg-surface-sunken"
              >
                <History size={13} /> 历史会议
              </button>
            </div>
          </div>
        )}

        {!showHistory && phase === "live" && (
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
              {modelOptions.length > 0 && (
                <select
                  className={inputClass + " max-w-[200px]"}
                  value={effectiveModelPreset}
                  onChange={(event) => chooseModel(event.target.value)}
                  title="会议大脑模型"
                  aria-label="会议大脑模型"
                >
                  {modelOptions.map((option) => (
                    <option key={option.preset_id} value={option.preset_id}>
                      {option.provider_label} · {option.label}
                    </option>
                  ))}
                </select>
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

          </>
        )}

        {!showHistory && (phase === "live" || phase === "ended") && (
          <>
            {state.actions.some((action) => !action.mutating) && (
              <button
                type="button"
                onClick={() => setShowReadOnly(!showReadOnly)}
                className="inline-flex items-center gap-1 self-start text-[10.5px] text-ink-subtle transition hover:text-ink"
              >
                {showReadOnly ? <EyeOff size={12} /> : <Eye size={12} />}
                {showReadOnly ? "隐藏只读查询" : "显示只读查询"}
              </button>
            )}
            <div className="flex min-h-[120px] flex-1 flex-col gap-2 rounded-lg border border-line bg-surface p-2.5">
              <MeetingTimeline
                transcripts={state.transcripts}
                actions={state.actions}
                showReadOnly={showReadOnly}
                emptyText={
                  phase === "live"
                    ? "还没有对话。输入文字，或按住下方按钮说话。"
                    : "这场会议没有留下对话。"
                }
              />
              {phase === "live" && active && (
                <div className="self-start text-[11px] text-ink-muted">
                  <LoaderCircle size={12} className="mr-1 inline animate-spin" />
                  Agent 正在处理…
                </div>
              )}
              <div ref={transcriptEndRef} />
            </div>
          </>
        )}

        {!showHistory && phase === "live" && (
          <>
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

        {!showHistory && state.errors.length > 0 && phase !== "live" && (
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

      {phase === "live" && !showHistory && (
        <div className="border-t border-line px-3 py-2.5">
          <div className="flex items-center gap-1.5">
            <input
              value={text}
              onChange={(event) => setText(event.target.value)}
              onCompositionStart={() => {
                composingRef.current = true;
              }}
              onCompositionEnd={() => {
                composingRef.current = false;
              }}
              onKeyDown={(event) => {
                /* Enter while an IME composition is active (e.g. Chinese
                   pinyin confirming raw English) must not send. */
                if (
                  event.nativeEvent.isComposing ||
                  composingRef.current ||
                  event.keyCode === 229
                ) {
                  return;
                }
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
