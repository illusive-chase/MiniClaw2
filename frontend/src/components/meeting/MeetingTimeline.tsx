import { CircleAlert } from "lucide-react";

import {
  buildMeetingTimeline,
  type MeetingActionItem,
  type MeetingTranscriptItem,
} from "../../meeting";
import { ActionCard } from "./ActionCard";
import { VoiceMessage } from "./VoiceMessage";

/** The meeting conversation: messages, voice recordings and agent actions
 *  interleaved by time. Shared by the live meeting and history replay. */
export function MeetingTimeline({
  transcripts,
  actions,
  showReadOnly = false,
  emptyText,
}: {
  transcripts: MeetingTranscriptItem[];
  actions: MeetingActionItem[];
  showReadOnly?: boolean;
  emptyText: string;
}) {
  const entries = buildMeetingTimeline(transcripts, actions, showReadOnly);
  if (entries.length === 0) {
    return <p className="text-[11.5px] text-ink-subtle">{emptyText}</p>;
  }
  return (
    <>
      {entries.map((entry) => {
        if (entry.kind === "action") {
          return <ActionCard key={entry.action.action_id} action={entry.action} />;
        }
        const item = entry.record;
        const isVoice = item.role === "user" && item.modality === "voice";
        return (
          <div
            key={item.record_id || item.utterance_id}
            className={
              "max-w-[92%] rounded-lg px-2.5 py-1.5 text-[12px] leading-relaxed " +
              (item.role === "user"
                ? "self-end bg-brand-soft text-brand-ink"
                : "self-start bg-surface-sunken text-ink-strong") +
              (item.final || isVoice ? "" : " opacity-75")
            }
          >
            <div className="mb-0.5 text-[10px] text-ink-subtle">
              {item.role === "user" ? "你" : "助手"} · {item.modality === "voice" ? "语音" : "文字"}
              {item.source === "wecom" ? " · 企微" : ""}
              {!item.final && !isVoice ? " · 生成中" : ""}
              {item.interrupted ? " · 已打断" : ""}
            </div>
            {isVoice ? (
              item.audio_url ? (
                <VoiceMessage
                  src={item.audio_url}
                  durationMs={item.audio_duration_ms ?? 0}
                  text={item.text}
                  status={item.status ?? "done"}
                  error={item.error}
                />
              ) : item.status === "error" ? (
                <div className="flex items-start gap-1 text-[11px] text-state-error">
                  <CircleAlert size={11} className="mt-0.5 shrink-0" />
                  <span className="break-words">
                    转写失败：{item.error || "未知错误"}（录音未保存）
                  </span>
                </div>
              ) : (
                <div className="whitespace-pre-wrap break-words">{item.text}</div>
              )
            ) : (
              <div className="whitespace-pre-wrap break-words">{item.text}</div>
            )}
          </div>
        );
      })}
    </>
  );
}
