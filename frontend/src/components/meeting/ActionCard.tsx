import { useState } from "react";
import {
  ChevronDown,
  ChevronRight,
  CircleAlert,
  CircleCheck,
  CircleStop,
  FilePen,
  FilePlus,
  FolderOpen,
  Hand,
  Rocket,
  RotateCcw,
  Route,
  Search,
  ShieldAlert,
  Trash2,
  type LucideIcon,
} from "lucide-react";

import type { MeetingActionItem } from "../../meeting";

const TOOL_ICONS: Record<string, LucideIcon> = {
  create_draft: FilePlus,
  update_draft: FilePen,
  delete_draft: Trash2,
  promote_draft: Rocket,
  rerun_node: RotateCcw,
  stop_node: CircleStop,
  resolve_gate: ShieldAlert,
  select_project: FolderOpen,
  select_lane: Route,
};

const STATUS_STYLE: Record<MeetingActionItem["status"], string> = {
  ok: "border-line bg-surface text-ink",
  pending: "border-state-waiting/40 bg-state-waiting-soft text-ink",
  rejected: "border-state-error/30 bg-state-error-soft text-ink",
  error: "border-state-error/30 bg-state-error-soft text-ink",
};

const STATUS_LABEL: Record<MeetingActionItem["status"], string> = {
  ok: "完成",
  pending: "待确认",
  rejected: "未通过",
  error: "失败",
};

function formatClock(ts: number): string {
  if (!ts) return "";
  const date = new Date(ts * 1000);
  return `${String(date.getHours()).padStart(2, "0")}:${String(date.getMinutes()).padStart(2, "0")}:${String(date.getSeconds()).padStart(2, "0")}`;
}

/** One agent operation, shown inline in the meeting conversation. */
export function ActionCard({ action }: { action: MeetingActionItem }) {
  const [open, setOpen] = useState(false);
  const Icon = TOOL_ICONS[action.tool] ?? (action.mutating ? Hand : Search);
  const hasDetail = Boolean(action.detail || action.message || action.node_id);
  const StatusIcon = action.status === "ok" ? CircleCheck : CircleAlert;
  return (
    <div
      className={
        "w-full rounded-md border px-2 py-1.5 text-[11.5px] " + STATUS_STYLE[action.status]
      }
      data-meeting-action={action.tool}
    >
      <button
        type="button"
        onClick={() => hasDetail && setOpen(!open)}
        className={
          "flex w-full items-center gap-1.5 text-left " +
          (hasDetail ? "cursor-pointer" : "cursor-default")
        }
        aria-expanded={hasDetail ? open : undefined}
      >
        <Icon size={13} className="shrink-0 text-ink-muted" />
        <span className="min-w-0 flex-1 truncate font-medium">{action.summary}</span>
        <span
          className={
            "inline-flex shrink-0 items-center gap-0.5 text-[10px] " +
            (action.status === "ok" ? "text-state-done" : action.status === "pending" ? "text-ink-muted" : "text-state-error")
          }
        >
          <StatusIcon size={11} />
          {STATUS_LABEL[action.status]}
        </span>
        {hasDetail &&
          (open ? (
            <ChevronDown size={12} className="shrink-0 text-ink-subtle" />
          ) : (
            <ChevronRight size={12} className="shrink-0 text-ink-subtle" />
          ))}
      </button>
      <div className="mt-0.5 flex flex-wrap gap-x-2 pl-[19px] text-[10px] text-ink-subtle">
        <span>{action.source === "panel" ? "你在面板点击" : "Agent 操作"}</span>
        <span>{formatClock(action.ts)}</span>
        {action.node_id && <span className="font-mono">{action.node_id.slice(-8)}</span>}
      </div>
      {open && (
        <div className="mt-1.5 space-y-1 border-t border-line/60 pl-[19px] pt-1.5 text-[11px] text-ink-muted">
          {action.detail && (
            <pre className="max-h-40 overflow-y-auto whitespace-pre-wrap break-words font-sans text-[11px] leading-relaxed">
              {action.detail}
            </pre>
          )}
          {action.message && (
            <div className="break-words">
              {action.code ? `${action.code}：` : ""}
              {action.message}
            </div>
          )}
          {action.node_id && (
            <div className="break-all font-mono text-[10px] text-ink-subtle">{action.node_id}</div>
          )}
        </div>
      )}
    </div>
  );
}
