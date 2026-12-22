import { Check, CircleAlert, LoaderCircle } from "lucide-react";

import type { MeetingDraftItem } from "../../meeting";

export function DraftCard({
  draft,
  disabled,
  onPromote,
}: {
  draft: MeetingDraftItem;
  disabled?: boolean;
  onPromote: (nodeId: string) => void;
}) {
  const promote = draft.promote;
  return (
    <div className="rounded-lg border border-line bg-surface p-2.5">
      <div className="flex items-start justify-between gap-2">
        <div className="min-w-0 flex-1">
          <div className="truncate text-[12.5px] font-medium text-ink-strong">
            {draft.label || `草稿 ${draft.node_id.slice(0, 6)}`}
          </div>
          <div className="mt-0.5 truncate font-mono text-[10px] text-ink-subtle">
            {draft.node_id}
          </div>
        </div>
        {!promote?.ok && (
          <button
            type="button"
            disabled={disabled}
            onClick={() => onPromote(draft.node_id)}
            className="shrink-0 rounded-md border border-brand/40 bg-brand-soft px-2 py-1 text-[11px] font-medium text-brand-ink transition hover:brightness-95 disabled:cursor-not-allowed disabled:opacity-40"
          >
            提升执行
          </button>
        )}
      </div>
      {draft.prompt_excerpt && (
        <p className="mt-1.5 line-clamp-3 whitespace-pre-wrap text-[11.5px] leading-relaxed text-ink-muted">
          {draft.prompt_excerpt}
        </p>
      )}
      {promote && (
        <div
          className={
            "mt-1.5 flex items-center gap-1 text-[11px] " +
            (promote.ok ? "text-state-done" : "text-state-error")
          }
        >
          {promote.ok ? <Check size={12} /> : <CircleAlert size={12} />}
          <span>
            {promote.ok
              ? "已进入执行队列"
              : `未能提升${promote.code ? `（${promote.code}）` : ""}${promote.message ? `：${promote.message}` : ""}`}
          </span>
        </div>
      )}
      {!promote && disabled && (
        <div className="mt-1.5 flex items-center gap-1 text-[11px] text-ink-subtle">
          <LoaderCircle size={12} className="animate-spin" />
          <span>等待确认…</span>
        </div>
      )}
    </div>
  );
}
