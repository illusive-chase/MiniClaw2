import { useEffect, useMemo, useState } from "react";
import { CalendarClock, Check, ExternalLink, Link2, Send, Trash2, X } from "lucide-react";

import {
  DISPATCH_LABEL,
  ENTRY_LABEL,
  addDays,
  dayDiff,
  formatDay,
  isTodoDone,
  nextMonday,
  todayKey,
  todoUrgency,
  type DayCell,
  type EntryFields,
  type EntryType,
  type ProjectRow,
  type ScheduleEntry,
  type WaitingStep,
} from "../../timeline";
import { ProjectGlyph } from "../ProjectGlyph";

const INPUT =
  "h-9 w-full rounded-[9px] border border-line bg-surface-sunken px-[11px] text-[13px] text-ink-strong outline-none transition-colors duration-[140ms] focus:border-brand focus:bg-surface-raised disabled:opacity-55";
const BUTTON =
  "inline-flex h-[32px] items-center justify-center gap-1.5 rounded-[9px] border border-line bg-surface-raised px-3 text-[12.5px] font-medium text-ink transition-[border-color,color,background-color,transform] duration-[140ms] hover:border-line-strong hover:text-ink-strong active:scale-[.97] disabled:cursor-not-allowed disabled:opacity-45";
const PRIMARY =
  "inline-flex h-[32px] items-center justify-center gap-1.5 rounded-[9px] bg-brand px-3 text-[12.5px] font-medium text-white transition-[filter,transform] duration-[90ms] hover:brightness-95 active:scale-[.97] disabled:opacity-50";

export type PanelSubject =
  | { kind: "entry"; entryId: string }
  | { kind: "day"; projectId: string; planspaceId: string | null; day: string }
  | { kind: "waiting"; projectId: string }
  | null;

type Props = {
  subject: PanelSubject;
  rows: ProjectRow[];
  entries: ScheduleEntry[];
  busy: boolean;
  onClose: () => void;
  onSave: (entry: ScheduleEntry, fields: Partial<EntryFields>) => Promise<void>;
  onDelete: (entry: ScheduleEntry) => Promise<void>;
  onDispatch: (
    entry: ScheduleEntry,
    target: { planspace_id: string } | { new_direction_title: string },
  ) => Promise<void>;
  onOpenNode: (projectId: string, nodeId: string) => void;
  onSelectEntry: (entryId: string) => void;
};

function Field({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <label className="mb-3.5 block">
      <span className="mb-1.5 block text-[11.5px] font-semibold text-ink-strong">{label}</span>
      {children}
    </label>
  );
}

export function TimelinePanel(props: Props) {
  const { subject, onClose } = props;
  const title = subject?.kind === "entry"
    ? "日程条目"
    : subject?.kind === "day"
      ? "这一天"
      : subject?.kind === "waiting"
        ? "等你处理"
        : "";
  return (
    <aside
      className="home-sidebar absolute bottom-0 right-0 top-0 z-40 flex w-full flex-col border-l border-line bg-surface-raised shadow-[-12px_0_32px_rgb(var(--shadow)/0.08)] min-[720px]:w-[360px]"
      data-open={subject ? "true" : "false"}
      aria-label={title || "详情"}
      aria-hidden={!subject}
    >
      <div className="flex h-[52px] flex-none items-center justify-between border-b border-line pl-5 pr-3">
        <span className="text-[10.5px] font-semibold uppercase tracking-[0.14em] text-ink-subtle">{title}</span>
        <button
          type="button"
          onClick={onClose}
          title="关闭（Esc）"
          aria-label="关闭"
          className="inline-grid h-[34px] w-[34px] place-items-center rounded-[9px] text-ink-muted transition-colors duration-[140ms] hover:bg-surface-sunken hover:text-ink-strong"
        >
          <X size={16} />
        </button>
      </div>
      <div className="flex-1 overflow-y-auto p-5">
        {subject?.kind === "entry" && <EntryDetail key={subject.entryId} {...props} entryId={subject.entryId} />}
        {subject?.kind === "day" && (
          <DayDetail key={`${subject.projectId}:${subject.planspaceId}:${subject.day}`} {...props} {...subject} />
        )}
        {subject?.kind === "waiting" && <WaitingDetail {...props} projectId={subject.projectId} />}
      </div>
    </aside>
  );
}

/* ---- one entry ---- */

function EntryDetail({
  entryId,
  rows,
  entries,
  busy,
  onSave,
  onDelete,
  onDispatch,
  onOpenNode,
}: Props & { entryId: string }) {
  const entry = entries.find((item) => item.id === entryId) ?? null;
  const [title, setTitle] = useState(entry?.title ?? "");
  const [body, setBody] = useState(entry?.body ?? "");
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [dispatchOpen, setDispatchOpen] = useState(false);
  const [dispatchTarget, setDispatchTarget] = useState<string>("");
  const [newDirection, setNewDirection] = useState("");

  /* An entry that changed under us (sync, another tab) resets the draft. */
  useEffect(() => {
    setTitle(entry?.title ?? "");
    setBody(entry?.body ?? "");
  }, [entry?.updated_at]); // eslint-disable-line react-hooks/exhaustive-deps

  const row = useMemo(() => rows.find((item) => item.project_id === entry?.project_id) ?? null, [entry, rows]);
  if (!entry) {
    return <div className="pt-10 text-center text-[12.5px] text-ink-muted">这条日程已不存在。</div>;
  }
  const today = todayKey();
  const urgency = todoUrgency(entry, today);
  const dirty = title.trim() !== entry.title || body !== entry.body;
  const save = (fields: Partial<EntryFields>) => void onSave(entry, fields);
  const lanes = row?.lanes ?? [];
  const laneTitle = (id: string | null) => lanes.find((lane) => lane.planspace_id === id)?.title ?? null;
  const canDispatch = entry.type === "todo" && !!entry.project_id && entry.todo_state === "open" && !!row?.bound_here;

  return (
    <div className="home-sidebar-swap">
      <div className="mb-4 flex flex-wrap items-center gap-1.5 text-[11.5px]">
        {(["note", "summary", "todo", "milestone"] as EntryType[]).map((type) => (
          <button
            key={type}
            type="button"
            disabled={busy || entry.dispatched_node_ids.length > 0 || type === entry.type}
            onClick={() => save(typeChange(entry, type, today))}
            className={
              "rounded-full border px-2.5 py-1 transition " +
              (type === entry.type
                ? "border-ink-strong bg-ink-strong text-surface"
                : "border-line text-ink-muted hover:border-line-strong hover:text-ink disabled:opacity-40")
            }
          >
            {ENTRY_LABEL[type]}
          </button>
        ))}
        {entry.drafted_by_assistant && <span className="text-ink-subtle">由助手起草</span>}
      </div>

      <Field label="标题">
        <input
          className={INPUT}
          value={title}
          maxLength={200}
          onChange={(event) => setTitle(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === "Enter" && dirty && title.trim()) save({ title: title.trim(), body });
          }}
        />
      </Field>
      <Field label="正文（Markdown）">
        <textarea
          className={INPUT + " h-28 resize-y py-2 leading-relaxed"}
          value={body}
          onChange={(event) => setBody(event.target.value)}
        />
      </Field>
      {dirty && (
        <div className="-mt-1.5 mb-4 flex gap-2">
          <button type="button" className={PRIMARY} disabled={busy || !title.trim()} onClick={() => save({ title: title.trim(), body })}>
            保存
          </button>
          <button type="button" className={BUTTON} onClick={() => { setTitle(entry.title); setBody(entry.body); }}>
            还原
          </button>
        </div>
      )}

      <div className="mb-3.5 grid grid-cols-2 gap-2">
        <Field label={entry.type === "summary" ? "开始" : entry.type === "todo" ? "截止日" : "日期"}>
          <input
            type="date"
            className={INPUT}
            value={entry.date ?? ""}
            disabled={busy}
            onChange={(event) => {
              const value = event.target.value || null;
              if (entry.type !== "todo" && !value) return;
              const fields: Partial<EntryFields> = { date: value };
              if (entry.type === "summary" && value && entry.date_end && entry.date_end < value) fields.date_end = value;
              save(fields);
            }}
          />
        </Field>
        {entry.type === "summary" && (
          <Field label="结束">
            <input
              type="date"
              className={INPUT}
              value={entry.date_end ?? ""}
              min={entry.date ?? undefined}
              disabled={busy}
              onChange={(event) => event.target.value && save({ date_end: event.target.value })}
            />
          </Field>
        )}
      </div>

      <Field label="归属">
        <div className="flex items-center gap-2 text-[12.5px] text-ink">
          {row ? <ProjectGlyph icon={row.icon} size={20} /> : null}
          <span className="truncate">{row?.name || (entry.project_id ? "未关注的项目" : "全局（不属于任何项目）")}</span>
        </div>
        {entry.project_id && lanes.length > 0 && (
          <select
            className={INPUT + " mt-2"}
            value={entry.planspace_id ?? ""}
            disabled={busy}
            onChange={(event) => save({ planspace_id: event.target.value || null })}
          >
            <option value="">整个项目</option>
            {lanes.map((lane) => (
              <option key={lane.planspace_id} value={lane.planspace_id}>方向：{lane.title}</option>
            ))}
          </select>
        )}
      </Field>

      {entry.type === "todo" && (
        <div className="mb-4 rounded-[10px] border border-line bg-surface p-3">
          <div className="mb-2 flex items-center justify-between text-[12px]">
            <span className="font-semibold text-ink-strong">状态</span>
            <span className={urgencyText(urgency)}>{todoStatusLine(entry, today)}</span>
          </div>
          <div className="flex flex-wrap gap-1.5">
            {entry.todo_state !== "done" ? (
              <button type="button" className={BUTTON} disabled={busy} onClick={() => save({ todo_state: "done" })}>
                <Check size={14} /> 完成
              </button>
            ) : (
              <button type="button" className={BUTTON} disabled={busy} onClick={() => save({ todo_state: "open" })}>
                重新打开
              </button>
            )}
            {entry.todo_state === "open" && (
              <>
                <button type="button" className={BUTTON} disabled={busy} onClick={() => save({ date: addDays(today, 1) })}>
                  <CalendarClock size={14} /> 明天
                </button>
                <button type="button" className={BUTTON} disabled={busy} onClick={() => save({ date: nextMonday(today) })}>
                  下周一
                </button>
                <button type="button" className={BUTTON} disabled={busy} onClick={() => save({ todo_state: "cancelled" })}>
                  放弃
                </button>
              </>
            )}
            {entry.todo_state === "cancelled" && (
              <span className="self-center text-[11.5px] text-ink-subtle">已取消，可重新打开</span>
            )}
          </div>

          {entry.dispatched_node_ids.length > 0 && (
            <div className="mt-3 border-t border-line pt-3">
              <div className="mb-1.5 text-[11.5px] font-semibold text-ink-strong">已下发的步骤</div>
              {entry.dispatched_node_ids.map((nodeId) => {
                const state = entry.dispatch_node_states?.[nodeId] ?? "missing";
                return (
                  <button
                    key={nodeId}
                    type="button"
                    disabled={!entry.project_id || state === "missing"}
                    onClick={() => entry.project_id && onOpenNode(entry.project_id, nodeId)}
                    className="flex w-full items-center justify-between gap-2 rounded-md px-1.5 py-1 text-left text-[12px] text-ink hover:bg-surface-sunken disabled:opacity-60"
                  >
                    <span className="flex min-w-0 items-center gap-1.5">
                      <Link2 size={12} className="flex-none text-ink-subtle" />
                      <span className="font-mono text-[11px]">{nodeId.slice(0, 6)}</span>
                    </span>
                    <span className="text-[11px] text-ink-muted">{nodeStateLabel(state)}</span>
                  </button>
                );
              })}
              <div className="mt-1.5 text-[11px] leading-relaxed text-ink-subtle">
                步骤草稿是下发时的副本；之后修改待办不会改动步骤。
              </div>
            </div>
          )}

          {canDispatch && !dispatchOpen && (
            <button
              type="button"
              className={PRIMARY + " mt-3 w-full"}
              disabled={busy}
              onClick={() => {
                setDispatchTarget(entry.planspace_id ?? lanes[0]?.planspace_id ?? "__new");
                setNewDirection(entry.title);
                setDispatchOpen(true);
              }}
            >
              <Send size={14} /> 下发到方向…
            </button>
          )}
          {entry.type === "todo" && entry.project_id && row && !row.bound_here && (
            <div className="mt-2 text-[11px] text-ink-subtle">此设备未绑定该项目，不能下发。</div>
          )}
          {dispatchOpen && (
            <div className="mt-3 border-t border-line pt-3">
              <select className={INPUT} value={dispatchTarget} onChange={(event) => setDispatchTarget(event.target.value)}>
                {lanes.map((lane) => (
                  <option key={lane.planspace_id} value={lane.planspace_id}>{lane.title}</option>
                ))}
                <option value="__new">+ 新方向</option>
              </select>
              {dispatchTarget === "__new" && (
                <input
                  className={INPUT + " mt-2"}
                  value={newDirection}
                  placeholder="新方向名称"
                  onChange={(event) => setNewDirection(event.target.value)}
                />
              )}
              <div className="mt-2 text-[11px] leading-relaxed text-ink-subtle">
                会在该方向里新建一个待执行步骤，是否运行仍由方向的手动或自动模式决定。
              </div>
              <div className="mt-2 flex gap-2">
                <button
                  type="button"
                  className={PRIMARY}
                  disabled={busy || (dispatchTarget === "__new" && !newDirection.trim())}
                  onClick={() => {
                    void onDispatch(
                      entry,
                      dispatchTarget === "__new"
                        ? { new_direction_title: newDirection.trim() }
                        : { planspace_id: dispatchTarget },
                    ).then(() => setDispatchOpen(false));
                  }}
                >
                  下发
                </button>
                <button type="button" className={BUTTON} onClick={() => setDispatchOpen(false)}>取消</button>
              </div>
            </div>
          )}
        </div>
      )}

      {entry.linked_node_ids.length > 0 && entry.project_id && (
        <Field label="关联步骤">
          {entry.linked_node_ids.map((nodeId) => (
            <button
              key={nodeId}
              type="button"
              onClick={() => onOpenNode(entry.project_id!, nodeId)}
              className="mr-1.5 inline-flex items-center gap-1 rounded-md border border-line px-1.5 py-0.5 font-mono text-[11px] text-ink-muted hover:text-ink"
            >
              {nodeId.slice(0, 6)} <ExternalLink size={11} />
            </button>
          ))}
        </Field>
      )}

      <div className="mt-6 border-t border-line pt-4">
        {confirmDelete ? (
          <div className="flex items-center gap-2">
            <button
              type="button"
              className={BUTTON + " border-state-error/40 text-state-error"}
              disabled={busy}
              onClick={() => void onDelete(entry)}
            >
              确认删除
            </button>
            <button type="button" className={BUTTON} onClick={() => setConfirmDelete(false)}>取消</button>
            {entry.dispatched_node_ids.length > 0 && (
              <span className="text-[11px] text-ink-subtle">已下发的步骤会保留</span>
            )}
          </div>
        ) : (
          <button type="button" className={BUTTON} onClick={() => setConfirmDelete(true)}>
            <Trash2 size={14} /> 删除{ENTRY_LABEL[entry.type]}
          </button>
        )}
        <div className="mt-3 text-[11px] text-ink-subtle">
          {laneTitle(entry.planspace_id) ? `方向：${laneTitle(entry.planspace_id)} · ` : ""}
          创建于 {new Date(entry.created_at * 1000).toLocaleString()}
        </div>
      </div>
    </div>
  );
}

function typeChange(entry: ScheduleEntry, type: EntryType, today: string): Partial<EntryFields> {
  const date = entry.date ?? today;
  if (type === "summary") return { type, date, date_end: entry.date_end ?? date, todo_state: null };
  if (type === "todo") return { type, date: entry.date, date_end: null, todo_state: "open" };
  return { type, date, date_end: null, todo_state: null };
}

function urgencyText(urgency: ReturnType<typeof todoUrgency>): string {
  if (urgency === "overdue") return "font-medium text-state-error";
  if (urgency === "soon") return "font-medium text-state-waiting";
  return "text-ink-muted";
}

export function todoStatusLine(entry: ScheduleEntry, today: string): string {
  if (entry.todo_state === "cancelled") return "已取消";
  if (isTodoDone(entry)) return "已完成";
  const parts: string[] = [];
  if (entry.dispatch_state) parts.push(DISPATCH_LABEL[entry.dispatch_state]);
  if (entry.date) {
    const urgency = todoUrgency(entry, today);
    const left = dayDiff(today, entry.date);
    if (urgency === "overdue") parts.push(`逾期 ${-left} 天`);
    else if (left === 0) parts.push("今天到期");
    else if (left === 1) parts.push("明天到期");
    else parts.push(`${formatDay(entry.date)} 到期`);
  } else {
    parts.push("未排期");
  }
  return parts.join(" · ");
}

const NODE_STATE_LABEL: Record<string, string> = {
  virtual: "待执行",
  queued: "排队中",
  running: "运行中",
  waiting: "等你处理",
  awaiting_human_input: "等你处理",
  done: "已完成",
  error: "出错",
  cancelled: "已取消",
  missing: "不在本机",
};

function nodeStateLabel(state: string): string {
  return NODE_STATE_LABEL[state] ?? state;
}

/* ---- one day of one row ---- */

function DayDetail({
  rows,
  entries,
  projectId,
  planspaceId,
  day,
  onOpenNode,
  onSelectEntry,
}: Props & { projectId: string; planspaceId: string | null; day: string }) {
  const row = rows.find((item) => item.project_id === projectId);
  if (!row) return null;
  const lane = planspaceId ? row.lanes.find((item) => item.planspace_id === planspaceId) : null;
  const cell: DayCell | undefined = (lane ?? row).days[day];
  const dayEntries = entries.filter(
    (entry) =>
      entry.project_id === projectId
      && (!planspaceId || entry.planspace_id === planspaceId)
      && (entry.date === day || (entry.type === "summary" && entry.date && entry.date_end && entry.date <= day && day <= entry.date_end)),
  );
  return (
    <div className="home-sidebar-swap">
      <div className="mb-4">
        <div className="flex items-center gap-2 text-[14px] font-semibold text-ink-strong">
          <ProjectGlyph icon={row.icon} size={20} />
          <span className="truncate">{row.name || "未命名"}</span>
        </div>
        <div className="mt-1 text-[12px] text-ink-muted">
          {formatDay(day, true)}{lane ? ` · 方向：${lane.title}` : ""}
        </div>
      </div>
      {cell ? (
        <div className="mb-4 grid grid-cols-3 gap-2 text-center">
          <Stat label="完成" value={cell.done} />
          <Stat label="出错" value={cell.errors} tone={cell.errors ? "error" : undefined} />
          <Stat label="产出" value={cell.artifacts} />
        </div>
      ) : (
        <div className="mb-4 text-[12.5px] text-ink-muted">这一天没有完成或出错的步骤。</div>
      )}
      {cell?.samples.map((sample) => (
        <button
          key={sample.node_id}
          type="button"
          onClick={() => onOpenNode(projectId, sample.node_id)}
          className="mb-2 block w-full rounded-[10px] border border-line bg-surface p-3 text-left transition hover:border-line-strong"
        >
          <div className="mb-1 flex items-center justify-between text-[11px]">
            <span className={sample.state === "error" ? "font-medium text-state-error" : "text-ink-muted"}>
              {nodeStateLabel(sample.state)}
            </span>
            <span className="inline-flex items-center gap-1 text-ink-subtle">在画布中打开 <ExternalLink size={11} /></span>
          </div>
          <div className="line-clamp-3 text-[12.5px] leading-snug text-ink-strong">{sample.label || "（无摘要）"}</div>
        </button>
      ))}
      {cell && cell.done + cell.errors > cell.samples.length && (
        <div className="mb-3 text-[11.5px] text-ink-subtle">另有 {cell.done + cell.errors - cell.samples.length} 步，进入画布查看。</div>
      )}
      {cell && cell.artifact_names.length > 0 && (
        <div className="mb-4">
          <div className="mb-1.5 text-[11.5px] font-semibold text-ink-strong">产出物</div>
          {cell.artifact_names.map((name) => (
            <div key={name} className="truncate text-[12px] text-ink-muted">◆ {name}</div>
          ))}
        </div>
      )}
      {dayEntries.length > 0 && (
        <div className="mt-4 border-t border-line pt-3">
          <div className="mb-1.5 text-[11.5px] font-semibold text-ink-strong">日程</div>
          {dayEntries.map((entry) => (
            <button
              key={entry.id}
              type="button"
              onClick={() => onSelectEntry(entry.id)}
              className="block w-full truncate rounded-md px-1.5 py-1 text-left text-[12.5px] text-ink hover:bg-surface-sunken"
            >
              <span className="mr-1.5 text-ink-subtle">{ENTRY_LABEL[entry.type]}</span>
              {entry.title}
            </button>
          ))}
        </div>
      )}
    </div>
  );
}

function Stat({ label, value, tone }: { label: string; value: number; tone?: "error" }) {
  return (
    <div className="rounded-[10px] border border-line bg-surface py-2">
      <div className={"text-[18px] font-semibold " + (tone === "error" ? "text-state-error" : "text-ink-strong")}>{value}</div>
      <div className="text-[11px] text-ink-muted">{label}</div>
    </div>
  );
}

/* ---- waiting for me ---- */

function WaitingDetail({ rows, projectId, onOpenNode }: Props & { projectId: string }) {
  const row = rows.find((item) => item.project_id === projectId);
  if (!row) return null;
  const laneTitle = (id: string | null) => row.lanes.find((lane) => lane.planspace_id === id)?.title;
  return (
    <div className="home-sidebar-swap">
      <div className="mb-4 flex items-center gap-2 text-[14px] font-semibold text-ink-strong">
        <ProjectGlyph icon={row.icon} size={20} />
        <span className="truncate">{row.name || "未命名"}</span>
      </div>
      {row.waiting.length === 0 && <div className="text-[12.5px] text-ink-muted">现在没有等你处理的步骤。</div>}
      {row.waiting.map((step: WaitingStep) => (
        <div key={step.node_id} className="mb-2 rounded-[10px] border border-state-waiting/40 bg-state-waiting-soft/40 p-3">
          <div className="mb-1 text-[11px] text-ink-muted">
            {laneTitle(step.planspace_id) ? `方向：${laneTitle(step.planspace_id)}` : "等你处理"}
          </div>
          <div className="mb-2 line-clamp-3 text-[12.5px] leading-snug text-ink-strong">{step.label || "（无摘要）"}</div>
          <button type="button" className={PRIMARY} onClick={() => onOpenNode(projectId, step.node_id)}>
            去处理
          </button>
        </div>
      ))}
    </div>
  );
}
