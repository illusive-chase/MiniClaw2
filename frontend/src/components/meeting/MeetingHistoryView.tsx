import { useCallback, useEffect, useState } from "react";
import {
  ArrowLeft,
  CircleAlert,
  Eye,
  EyeOff,
  History,
  LoaderCircle,
  Mic,
  RotateCcw,
  Trash2,
} from "lucide-react";

import { deleteMeetingHistory, getMeetingHistory, listMeetingHistory } from "../../api";
import type { MeetingHistoryDetail, MeetingHistorySummary } from "../../meeting";
import { MeetingTimeline } from "./MeetingTimeline";

const STATUS_TEXT: Record<MeetingHistorySummary["status"], string> = {
  live: "进行中",
  ended: "已结束",
  disconnected: "连接中断",
};

export function formatMeetingTime(ts: number): string {
  if (!ts) return "";
  const date = new Date(ts * 1000);
  const now = new Date();
  const hm = `${String(date.getHours()).padStart(2, "0")}:${String(date.getMinutes()).padStart(2, "0")}`;
  if (date.toDateString() === now.toDateString()) return `今天 ${hm}`;
  return `${date.getMonth() + 1}月${date.getDate()}日 ${hm}`;
}

function formatSpan(meeting: MeetingHistorySummary): string {
  const end = meeting.ended_at ?? meeting.updated_at;
  const minutes = Math.max(0, Math.round((end - meeting.started_at) / 60));
  return minutes < 1 ? "不到 1 分钟" : `${minutes} 分钟`;
}

function contextLabel(meeting: MeetingHistorySummary): string {
  if (!meeting.project_id) return "纯聊天";
  const project = meeting.project_name || meeting.project_id;
  return meeting.lane_id ? `${project} · ${meeting.lane_title || meeting.lane_id}` : project;
}

/** Past meetings on this host: a list, and a read-only replay of one. */
export function MeetingHistoryView({
  currentMeetingId,
  onBack,
}: {
  currentMeetingId: string;
  onBack: () => void;
}) {
  const [items, setItems] = useState<MeetingHistorySummary[] | null>(null);
  const [error, setError] = useState("");
  const [detail, setDetail] = useState<MeetingHistoryDetail | null>(null);
  const [loadingId, setLoadingId] = useState("");
  const [showReadOnly, setShowReadOnly] = useState(false);

  const refresh = useCallback(() => {
    setError("");
    void listMeetingHistory()
      .then(setItems)
      .catch((err: unknown) => {
        setItems([]);
        setError(err instanceof Error ? err.message : String(err));
      });
  }, []);

  useEffect(() => {
    refresh();
  }, [refresh]);

  const open = (meetingId: string) => {
    setLoadingId(meetingId);
    setError("");
    void getMeetingHistory(meetingId)
      .then((loaded) => {
        setDetail(loaded);
        setShowReadOnly(false);
      })
      .catch((err: unknown) => setError(err instanceof Error ? err.message : String(err)))
      .finally(() => setLoadingId(""));
  };

  const remove = (meeting: MeetingHistorySummary) => {
    const label = meeting.title || formatMeetingTime(meeting.started_at);
    if (!window.confirm(`删除会议「${label}」的记录和录音？此操作不能撤销。`)) return;
    void deleteMeetingHistory(meeting.meeting_id)
      .then(() => {
        setDetail(null);
        refresh();
      })
      .catch((err: unknown) => setError(err instanceof Error ? err.message : String(err)));
  };

  if (detail) {
    const meeting = detail.meeting;
    const readOnlyCount = detail.actions.filter((action) => !action.mutating).length;
    return (
      <div className="flex min-h-0 flex-1 flex-col gap-2">
        <div className="flex items-center gap-1.5">
          <button
            type="button"
            onClick={() => setDetail(null)}
            className="inline-flex h-7 items-center gap-1 rounded-md border border-line bg-surface px-2 text-[11.5px] text-ink-muted transition hover:bg-surface-sunken hover:text-ink"
          >
            <ArrowLeft size={13} /> 历史列表
          </button>
          <button
            type="button"
            onClick={() => open(meeting.meeting_id)}
            className="inline-flex h-7 w-7 items-center justify-center rounded-md text-ink-muted transition hover:bg-surface-sunken hover:text-ink"
            title="刷新"
            aria-label="刷新"
          >
            <RotateCcw size={13} />
          </button>
          <div className="flex-1" />
          <button
            type="button"
            onClick={() => remove(meeting)}
            className="inline-flex h-7 w-7 items-center justify-center rounded-md text-ink-muted transition hover:bg-state-error-soft hover:text-state-error"
            title="删除这场会议的记录"
            aria-label="删除这场会议的记录"
          >
            <Trash2 size={13} />
          </button>
        </div>
        <div className="rounded-lg border border-line bg-surface p-2.5">
          <div className="truncate text-[12.5px] font-medium text-ink-strong">
            {meeting.title || "（没有文字内容）"}
          </div>
          <div className="mt-1 flex flex-wrap gap-x-2 gap-y-0.5 text-[10.5px] text-ink-subtle">
            <span>{formatMeetingTime(meeting.started_at)}</span>
            <span>{formatSpan(meeting)}</span>
            <span>{STATUS_TEXT[meeting.status]}</span>
            <span>{contextLabel(meeting)}</span>
            {meeting.provider && <span>{meeting.provider}</span>}
          </div>
          <div className="mt-1 flex flex-wrap gap-x-2 text-[10.5px] text-ink-muted">
            <span>{meeting.record_count} 条记录</span>
            <span>{meeting.voice_count} 段语音</span>
            {meeting.voice_error_count > 0 && (
              <span className="text-state-error">{meeting.voice_error_count} 段转写失败</span>
            )}
            <span>{meeting.change_count} 项改动</span>
          </div>
        </div>
        {readOnlyCount > 0 && (
          <button
            type="button"
            onClick={() => setShowReadOnly(!showReadOnly)}
            className="inline-flex items-center gap-1 self-start text-[10.5px] text-ink-subtle transition hover:text-ink"
          >
            {showReadOnly ? <EyeOff size={12} /> : <Eye size={12} />}
            {showReadOnly ? "隐藏" : "显示"} {readOnlyCount} 次只读查询
          </button>
        )}
        <div className="flex min-h-[120px] flex-col gap-2 rounded-lg border border-line bg-surface p-2.5">
          <MeetingTimeline
            transcripts={detail.transcripts}
            actions={detail.actions}
            showReadOnly={showReadOnly}
            emptyText="这场会议没有留下记录。"
          />
        </div>
      </div>
    );
  }

  return (
    <div className="flex min-h-0 flex-1 flex-col gap-2">
      <div className="flex items-center gap-1.5">
        <button
          type="button"
          onClick={onBack}
          className="inline-flex h-7 items-center gap-1 rounded-md border border-line bg-surface px-2 text-[11.5px] text-ink-muted transition hover:bg-surface-sunken hover:text-ink"
        >
          <ArrowLeft size={13} /> 返回会议
        </button>
        <span className="inline-flex items-center gap-1 text-[12px] font-medium text-ink-strong">
          <History size={13} /> 历史会议
        </span>
        <div className="flex-1" />
        <button
          type="button"
          onClick={refresh}
          className="inline-flex h-7 w-7 items-center justify-center rounded-md text-ink-muted transition hover:bg-surface-sunken hover:text-ink"
          title="刷新"
          aria-label="刷新"
        >
          <RotateCcw size={13} />
        </button>
      </div>
      <p className="text-[10.5px] leading-relaxed text-ink-subtle">
        会议记录、录音和 Agent 操作只保存在这台机器上，不参与同步。
      </p>
      {error && (
        <div className="flex items-start gap-1 rounded-md border border-state-error/30 bg-state-error-soft px-2.5 py-1.5 text-[11px] text-state-error">
          <CircleAlert size={12} className="mt-0.5 shrink-0" />
          <span className="break-words">{error}</span>
        </div>
      )}
      {items === null ? (
        <div className="flex items-center gap-2 text-[12px] text-ink-muted">
          <LoaderCircle size={14} className="animate-spin" /> 正在加载…
        </div>
      ) : items.length === 0 ? (
        <p className="text-[11.5px] text-ink-subtle">还没有会议记录。</p>
      ) : (
        <ul className="flex flex-col gap-1.5">
          {items.map((meeting) => (
            <li key={meeting.meeting_id}>
              <button
                type="button"
                onClick={() => open(meeting.meeting_id)}
                className="w-full rounded-lg border border-line bg-surface p-2.5 text-left transition hover:border-line-strong hover:bg-surface-sunken"
              >
                <div className="flex items-center gap-1.5">
                  {meeting.voice_count > 0 && <Mic size={12} className="shrink-0 text-ink-subtle" />}
                  <span className="min-w-0 flex-1 truncate text-[12px] font-medium text-ink-strong">
                    {meeting.title || "（没有文字内容）"}
                  </span>
                  {meeting.meeting_id === currentMeetingId && (
                    <span className="shrink-0 rounded bg-brand-soft px-1.5 py-0.5 text-[10px] text-brand-ink">
                      本场
                    </span>
                  )}
                  {loadingId === meeting.meeting_id && (
                    <LoaderCircle size={12} className="shrink-0 animate-spin text-ink-muted" />
                  )}
                </div>
                <div className="mt-1 flex flex-wrap gap-x-2 text-[10.5px] text-ink-subtle">
                  <span>{formatMeetingTime(meeting.started_at)}</span>
                  <span>{STATUS_TEXT[meeting.status]}</span>
                  <span className="truncate">{contextLabel(meeting)}</span>
                </div>
                <div className="mt-0.5 flex flex-wrap gap-x-2 text-[10.5px] text-ink-muted">
                  <span>{meeting.record_count} 条记录</span>
                  {meeting.voice_error_count > 0 && (
                    <span className="text-state-error">{meeting.voice_error_count} 段转写失败</span>
                  )}
                  {meeting.change_count > 0 && <span>{meeting.change_count} 项改动</span>}
                </div>
              </button>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
