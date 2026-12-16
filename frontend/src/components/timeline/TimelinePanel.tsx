import { useEffect, useMemo, useRef, useState } from "react";
import {
  ArrowLeft,
  CalendarClock,
  Check,
  ExternalLink,
  EyeOff,
  Link2,
  Plus,
  RotateCcw,
  Send,
  Trash2,
  X,
} from "lucide-react";

import { getNodeDetail } from "../../api";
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
import type { NodeDetail } from "../../types";
import { ProjectGlyph } from "../ProjectGlyph";

const INPUT =
  "h-9 w-full rounded-[9px] border border-line bg-surface-sunken px-[11px] text-[13px] text-ink-strong outline-none transition-colors duration-[140ms] focus:border-brand focus:bg-surface-raised disabled:opacity-55";
const BUTTON =
  "inline-flex h-[32px] items-center justify-center gap-1.5 rounded-[9px] border border-line bg-surface-raised px-3 text-[12.5px] font-medium text-ink transition-[border-color,color,background-color,transform] duration-[140ms] hover:border-line-strong hover:text-ink-strong active:scale-[.97] disabled:cursor-not-allowed disabled:opacity-45";
const PRIMARY =
  "inline-flex h-[32px] items-center justify-center gap-1.5 rounded-[9px] bg-brand px-3 text-[12.5px] font-medium text-white transition-[filter,transform] duration-[90ms] hover:brightness-95 active:scale-[.97] disabled:opacity-50";
/** The one control that leaves the timeline: deliberately icon-sized. */
const CANVAS_TRIGGER =
  "inline-grid h-6 w-6 flex-none place-items-center rounded-[7px] text-ink-subtle transition-colors duration-[120ms] hover:bg-surface-sunken hover:text-ink focus-visible:bg-surface-sunken focus-visible:text-ink focus-visible:outline-none";

/** Which layer of the panel the user is looking at. A node detail remembers
 * the day it was opened from, so 「返回」 lands back on that day. */
export type PanelSubject =
  | { kind: "entry"; entryId: string; from?: PanelSubject }
  | { kind: "day"; projectId: string | null; planspaceId: string | null; day: string }
  | { kind: "range"; projectId: string | null; planspaceId: string | null; from: string; to: string }
  | { kind: "node"; projectId: string; nodeId: string; from: PanelSubject }
  | { kind: "waiting"; projectId: string }
  | { kind: "lanes"; projectId: string }
  | null;

type Props = {
  subject: PanelSubject;
  rows: ProjectRow[];
  entries: ScheduleEntry[];
  busy: boolean;
  onClose: () => void;
  /** Return to the layer a detail was opened from. */
  onBack: () => void;
  onSave: (entry: ScheduleEntry, fields: Partial<EntryFields>) => Promise<void>;
  onDelete: (entry: ScheduleEntry) => Promise<void>;
  onDispatch: (
    entry: ScheduleEntry,
    target: { planspace_id: string } | { new_direction_title: string },
  ) => Promise<void>;
  onCreate: (fields: EntryFields) => Promise<ScheduleEntry | null>;
  onSelectEntry: (entryId: string, from?: PanelSubject) => void;
  onOpenNode: (projectId: string, nodeId: string, from: PanelSubject) => void;
  onOpenCanvas: (projectId: string, nodeId?: string | null) => void;
  onHideLane: (planspaceId: string) => void;
  onShowLane: (planspaceId: string) => void;
};

function Field({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <label className="mb-3.5 block">
      <span className="mb-1.5 block text-[11.5px] font-semibold text-ink-strong">{label}</span>
      {children}
    </label>
  );
}

const TITLES: Record<Exclude<PanelSubject, null>["kind"], string> = {
  entry: "日程条目",
  day: "这一天",
  range: "这段时间",
  node: "步骤",
  waiting: "等你处理",
  lanes: "方向",
};

export function TimelinePanel(props: Props) {
  const { subject, onClose, onBack } = props;
  const title = subject ? TITLES[subject.kind] : "";
  const canGoBack = subject?.kind === "node" || (subject?.kind === "entry" && !!subject.from);
  return (
    <aside
      className="home-sidebar absolute bottom-0 right-0 top-0 z-40 flex w-full flex-col border-l border-line bg-surface-raised shadow-[-12px_0_32px_rgb(var(--shadow)/0.08)] min-[720px]:w-[360px]"
      data-open={subject ? "true" : "false"}
      aria-label={title || "详情"}
      aria-hidden={!subject}
    >
      <div className="flex h-[52px] flex-none items-center justify-between border-b border-line pl-3 pr-3">
        <div className="flex min-w-0 items-center gap-1.5">
          {canGoBack && (
            <button
              type="button"
              onClick={onBack}
              title="返回上一层"
              aria-label="返回上一层"
              className="inline-grid h-[30px] w-[30px] flex-none place-items-center rounded-[9px] text-ink-muted transition-colors duration-[140ms] hover:bg-surface-sunken hover:text-ink-strong"
            >
              <ArrowLeft size={15} />
            </button>
          )}
          <span className="truncate text-[10.5px] font-semibold uppercase tracking-[0.14em] text-ink-subtle">
            {title}
          </span>
        </div>
        <button
          type="button"
          onClick={onClose}
          title="关闭（Esc）"
          aria-label="关闭"
          className="inline-grid h-[34px] w-[34px] flex-none place-items-center rounded-[9px] text-ink-muted transition-colors duration-[140ms] hover:bg-surface-sunken hover:text-ink-strong"
        >
          <X size={16} />
        </button>
      </div>
      <div className="flex-1 overflow-y-auto p-5">
        {subject?.kind === "entry" && <EntryDetail key={subject.entryId} {...props} entryId={subject.entryId} />}
        {subject?.kind === "day" && (
          <DayDetail
            key={`${subject.projectId}:${subject.planspaceId}:${subject.day}`}
            {...props}
            projectId={subject.projectId}
            planspaceId={subject.planspaceId}
            day={subject.day}
          />
        )}
        {subject?.kind === "range" && (
          <RangeDetail
            key={`${subject.projectId}:${subject.planspaceId}:${subject.from}:${subject.to}`}
            {...props}
            projectId={subject.projectId}
            planspaceId={subject.planspaceId}
            from={subject.from}
            to={subject.to}
          />
        )}
        {subject?.kind === "node" && (
          <NodeDetailView
            key={`${subject.projectId}:${subject.nodeId}`}
            {...props}
            projectId={subject.projectId}
            nodeId={subject.nodeId}
          />
        )}
        {subject?.kind === "waiting" && <WaitingDetail {...props} projectId={subject.projectId} />}
        {subject?.kind === "lanes" && <LanesDetail {...props} projectId={subject.projectId} />}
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
  onOpenCanvas,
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
                  <div key={nodeId} className="flex items-center gap-1.5 rounded-md pl-1.5 pr-1 hover:bg-surface-sunken">
                    <button
                      type="button"
                      disabled={!entry.project_id || state === "missing"}
                      onClick={() =>
                        entry.project_id
                        && onOpenNode(entry.project_id, nodeId, { kind: "entry", entryId: entry.id })
                      }
                      className="flex min-w-0 flex-1 items-center justify-between gap-2 py-1 text-left text-[12px] text-ink disabled:opacity-60"
                    >
                      <span className="flex min-w-0 items-center gap-1.5">
                        <Link2 size={12} className="flex-none text-ink-subtle" />
                        <span className="font-mono text-[11px]">{nodeId.slice(0, 6)}</span>
                      </span>
                      <span className="text-[11px] text-ink-muted">{nodeStateLabel(state)}</span>
                    </button>
                    {entry.project_id && (
                      <button
                        type="button"
                        title="在新标签页的画布中打开"
                        aria-label="在新标签页的画布中打开"
                        className={CANVAS_TRIGGER}
                        onClick={() => onOpenCanvas(entry.project_id!, nodeId)}
                      >
                        <ExternalLink size={12} />
                      </button>
                    )}
                  </div>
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
            <span key={nodeId} className="mr-1.5 inline-flex items-center overflow-hidden rounded-md border border-line">
              <button
                type="button"
                onClick={() => onOpenNode(entry.project_id!, nodeId, { kind: "entry", entryId: entry.id })}
                className="px-1.5 py-0.5 font-mono text-[11px] text-ink-muted hover:text-ink"
              >
                {nodeId.slice(0, 6)}
              </button>
              <button
                type="button"
                title="在新标签页的画布中打开"
                aria-label="在新标签页的画布中打开"
                className="grid h-5 w-5 place-items-center border-l border-line text-ink-subtle hover:bg-surface-sunken hover:text-ink"
                onClick={() => onOpenCanvas(entry.project_id!, nodeId)}
              >
                <ExternalLink size={10} />
              </button>
            </span>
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

/* ---- composer: the sidebar's "new schedule" form ---- */

function Composer({
  day,
  to,
  projectId,
  planspaceId,
  rows,
  busy,
  onCreate,
}: {
  day: string;
  to?: string;
  projectId: string | null;
  planspaceId: string | null;
  rows: ProjectRow[];
  busy: boolean;
  onCreate: (fields: EntryFields) => Promise<ScheduleEntry | null>;
}) {
  const today = todayKey();
  const spans = !!to && to !== day;
  const [type, setType] = useState<EntryType>(spans ? "summary" : day < today ? "note" : "todo");
  const [title, setTitle] = useState("");
  const [body, setBody] = useState("");
  const [start, setStart] = useState(day);
  const [end, setEnd] = useState(to ?? day);
  const [owner, setOwner] = useState(projectId ?? "");
  const titleRef = useRef<HTMLInputElement | null>(null);

  /* Focus the title without letting the browser scroll the still-offscreen
   * sidebar (or its clipping ancestors) into view: a plain `autoFocus` makes
   * the whole timeline jump sideways and back while the panel slides in. */
  useEffect(() => {
    titleRef.current?.focus({ preventScroll: true });
  }, []);

  const submit = () => {
    const trimmed = title.trim();
    if (!trimmed) return;
    const fields: EntryFields = {
      type,
      title: trimmed,
      body,
      project_id: owner || null,
      planspace_id: owner && owner === projectId ? planspaceId : null,
    };
    if (type === "todo") {
      fields.date = start || null;
      fields.todo_state = "open";
    } else if (type === "summary") {
      fields.date = start;
      fields.date_end = end < start ? start : end;
    } else {
      fields.date = start;
    }
    void onCreate(fields).then((created) => {
      if (created) {
        setTitle("");
        setBody("");
      }
    });
  };

  return (
    <div className="rounded-[12px] border border-brand/40 bg-surface p-3">
      <div className="mb-2 flex flex-wrap gap-1">
        {(["todo", "note", "milestone", "summary"] as EntryType[]).map((value) => (
          <button
            key={value}
            type="button"
            onClick={() => setType(value)}
            className={
              "rounded-full border px-2 py-0.5 text-[11.5px] transition "
              + (value === type
                ? "border-ink-strong bg-ink-strong text-surface"
                : "border-line text-ink-muted hover:border-line-strong hover:text-ink")
            }
          >
            {ENTRY_LABEL[value]}
          </button>
        ))}
      </div>
      <div className="mb-2 grid grid-cols-2 gap-2">
        <input
          type="date"
          className={INPUT}
          value={start}
          aria-label="日期"
          onChange={(event) => {
            setStart(event.target.value);
            if (event.target.value > end) setEnd(event.target.value);
          }}
        />
        {type === "summary" && (
          <input
            type="date"
            className={INPUT}
            value={end}
            min={start}
            aria-label="结束"
            onChange={(event) => setEnd(event.target.value)}
          />
        )}
      </div>
      {rows.length > 0 && (
        <select className={INPUT + " mb-2"} value={owner} onChange={(event) => setOwner(event.target.value)}>
          {rows.map((row) => (
            <option key={row.project_id} value={row.project_id}>{row.name || "未命名"}</option>
          ))}
          <option value="">全局（不属于任何项目）</option>
        </select>
      )}
      <input
        ref={titleRef}
        className={INPUT + " mb-2"}
        value={title}
        maxLength={200}
        placeholder={type === "todo" ? "要做什么？" : "标题"}
        onChange={(event) => setTitle(event.target.value)}
        onKeyDown={(event) => {
          if (event.key === "Enter" && title.trim() && !busy) submit();
        }}
      />
      <textarea
        className={INPUT + " mb-2 h-16 resize-y py-2 leading-relaxed"}
        value={body}
        placeholder="正文（可选，Markdown）"
        onChange={(event) => setBody(event.target.value)}
      />
      <button type="button" className={PRIMARY + " w-full"} disabled={busy || !title.trim()} onClick={submit}>
        <Plus size={14} /> 保存日程
      </button>
    </div>
  );
}

/* ---- one day of one row ---- */

function DayDetail({
  rows,
  entries,
  projectId,
  planspaceId,
  day,
  busy,
  onCreate,
  onSelectEntry,
  onOpenNode,
  onOpenCanvas,
}: Props & { projectId: string | null; planspaceId: string | null; day: string }) {
  const row = projectId ? rows.find((item) => item.project_id === projectId) : undefined;
  const lane = row && planspaceId ? row.lanes.find((item) => item.planspace_id === planspaceId) : null;
  const cell: DayCell | undefined = row ? (lane ?? row).days[day] : undefined;
  const dayEntries = entries.filter(
    (entry) =>
      entry.project_id === (projectId ?? null)
      && (!planspaceId || entry.planspace_id === planspaceId)
      && (entry.date === day
        || (entry.type === "summary" && entry.date && entry.date_end && entry.date <= day && day <= entry.date_end)),
  );
  return (
    <div className="home-sidebar-swap">
      <div className="mb-4">
        <div className="flex items-center gap-2 text-[14px] font-semibold text-ink-strong">
          {row && <ProjectGlyph icon={row.icon} size={20} />}
          <span className="truncate">{row ? row.name || "未命名" : "全局"}</span>
        </div>
        <div className="mt-1 text-[12px] text-ink-muted">
          {formatDay(day, true)}{lane ? ` · 方向：${lane.title}` : ""}
        </div>
      </div>

      {cell && cell.samples.length > 0 ? (
        <div className="mb-4">
          <div className="mb-1.5 text-[11.5px] font-semibold text-ink-strong">
            完成 {cell.done} 步
          </div>
          <div className="space-y-1.5">
            {cell.samples.map((sample) => (
              <div
                key={sample.node_id}
                className="group/node flex items-center gap-1 rounded-[9px] border border-line bg-surface pl-2.5 pr-1 transition-colors duration-[120ms] hover:border-line-strong"
              >
                {/* Most of the row opens the detail in place; the icon beside
                    it is the only way out to the canvas. */}
                <button
                  type="button"
                  onClick={() => projectId && onOpenNode(projectId, sample.node_id, {
                    kind: "day", projectId, planspaceId, day,
                  })}
                  className="min-w-0 flex-1 py-2 text-left"
                >
                  <span className="line-clamp-2 text-[12.5px] leading-snug text-ink-strong">
                    {sample.label || "（无摘要）"}
                  </span>
                </button>
                {projectId && (
                  <button
                    type="button"
                    title="在新标签页的画布中打开"
                    aria-label="在新标签页的画布中打开"
                    className={CANVAS_TRIGGER}
                    onClick={() => onOpenCanvas(projectId, sample.node_id)}
                  >
                    <ExternalLink size={12} />
                  </button>
                )}
              </div>
            ))}
          </div>
        </div>
      ) : (
        <div className="mb-4 text-[12.5px] text-ink-muted">这一天没有完成的步骤。</div>
      )}

      {dayEntries.length > 0 && (
        <div className="mb-4 border-t border-line pt-3">
          <div className="mb-1.5 text-[11.5px] font-semibold text-ink-strong">日程</div>
          {dayEntries.map((entry) => (
            <button
              key={entry.id}
              type="button"
              onClick={() => onSelectEntry(entry.id, { kind: "day", projectId, planspaceId, day })}
              className="block w-full truncate rounded-md px-1.5 py-1 text-left text-[12.5px] text-ink hover:bg-surface-sunken"
            >
              <span className="mr-1.5 text-ink-subtle">{ENTRY_LABEL[entry.type]}</span>
              {entry.title}
            </button>
          ))}
        </div>
      )}

      <div className="border-t border-line pt-3">
        <div className="mb-2 text-[11.5px] font-semibold text-ink-strong">在这一天新建</div>
        <Composer
          day={day}
          projectId={projectId}
          planspaceId={planspaceId}
          rows={rows}
          busy={busy}
          onCreate={onCreate}
        />
      </div>
    </div>
  );
}

/* ---- a dragged span of days ---- */

function RangeDetail({
  rows,
  entries,
  projectId,
  planspaceId,
  from,
  to,
  busy,
  onCreate,
  onSelectEntry,
  onOpenCanvas,
}: Props & {
  projectId: string | null;
  planspaceId: string | null;
  from: string;
  to: string;
}) {
  const row = projectId ? rows.find((item) => item.project_id === projectId) : undefined;
  const lane = row && planspaceId ? row.lanes.find((item) => item.planspace_id === planspaceId) : null;
  const inRange = entries.filter(
    (entry) =>
      entry.project_id === (projectId ?? null)
      && (!planspaceId || entry.planspace_id === planspaceId)
      && entry.date
      && entry.date <= to
      && (entry.date_end ?? entry.date) >= from,
  );
  return (
    <div className="home-sidebar-swap">
      <div className="mb-4">
        <div className="flex items-center gap-2 text-[14px] font-semibold text-ink-strong">
          {row && <ProjectGlyph icon={row.icon} size={20} />}
          <span className="truncate">{row ? row.name || "未命名" : "全局"}</span>
        </div>
        <div className="mt-1 text-[12px] text-ink-muted">
          {formatDay(from)} – {formatDay(to)} · {dayDiff(from, to) + 1} 天
          {lane ? ` · 方向：${lane.title}` : ""}
        </div>
      </div>

      {inRange.length > 0 && (
        <div className="mb-4">
          <div className="mb-1.5 text-[11.5px] font-semibold text-ink-strong">已有日程</div>
          {inRange.map((entry) => (
            <button
              key={entry.id}
              type="button"
              onClick={() => onSelectEntry(entry.id, { kind: "range", projectId, planspaceId, from, to })}
              className="block w-full truncate rounded-md px-1.5 py-1 text-left text-[12.5px] text-ink hover:bg-surface-sunken"
            >
              <span className="mr-1.5 text-ink-subtle">{ENTRY_LABEL[entry.type]}</span>
              {entry.title}
            </button>
          ))}
        </div>
      )}

      <div className="border-t border-line pt-3">
        <div className="mb-2 text-[11.5px] font-semibold text-ink-strong">为这段时间新建</div>
        <Composer
          day={from}
          to={to}
          projectId={projectId}
          planspaceId={planspaceId}
          rows={rows}
          busy={busy}
          onCreate={onCreate}
        />
      </div>

      {row && (
        <button
          type="button"
          className={BUTTON + " mt-2 w-full"}
          onClick={() => onOpenCanvas(row.project_id)}
        >
          <ExternalLink size={13} /> 在新标签页打开项目画布
        </button>
      )}
    </div>
  );
}

/* ---- one node, loaded in the timeline itself ---- */

const NODE_KIND_LABEL: Record<string, string> = {
  agent: "执行步骤",
  op: "Git 操作",
  verifier: "校验步骤",
};

const CATEGORY_LABEL: Record<string, string> = {
  planning: "规划",
  regular: "常规",
  review: "评审",
};

function stamp(value: number | null | undefined): string {
  if (!value) return "—";
  return new Date(value * 1000).toLocaleString();
}

function NodeDetailView({
  projectId,
  nodeId,
  onOpenCanvas,
}: Props & { projectId: string; nodeId: string }) {
  const [detail, setDetail] = useState<NodeDetail | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let live = true;
    setDetail(null);
    setError(null);
    getNodeDetail(projectId, nodeId)
      .then((value) => {
        if (live) setDetail(value);
      })
      .catch((err: unknown) => {
        if (live) setError(err instanceof Error ? err.message : String(err));
      });
    return () => {
      live = false;
    };
  }, [projectId, nodeId]);

  if (error) {
    return (
      <div className="home-sidebar-swap">
        <div className="mb-3 text-[12.5px] text-state-error">这一步读不出来：{error}</div>
        <button type="button" className={BUTTON} onClick={() => onOpenCanvas(projectId, nodeId)}>
          <ExternalLink size={13} /> 在新标签页的画布中打开
        </button>
      </div>
    );
  }
  if (!detail) {
    return <div className="home-sidebar-swap pt-10 text-center text-[12.5px] text-ink-muted">读取中…</div>;
  }
  const duration =
    detail.started_at && detail.finished_at ? Math.max(0, detail.finished_at - detail.started_at) : null;
  return (
    <div className="home-sidebar-swap">
      <div className="mb-3 flex items-start justify-between gap-2">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-1.5 text-[11px]">
            <span className="rounded-full border border-line px-2 py-0.5 text-ink-muted">
              {NODE_KIND_LABEL[detail.kind] ?? detail.kind}
            </span>
            <span className="rounded-full border border-line px-2 py-0.5 text-ink-muted">
              {nodeStateLabel(detail.state)}
            </span>
            {detail.category && (
              <span className="rounded-full border border-line px-2 py-0.5 text-ink-muted">
                {CATEGORY_LABEL[detail.category] ?? detail.category}
              </span>
            )}
          </div>
          <div className="mt-2 font-mono text-[11.5px] text-ink-subtle">{detail.id}</div>
        </div>
        <button
          type="button"
          title="在新标签页的画布中打开"
          aria-label="在新标签页的画布中打开"
          className={CANVAS_TRIGGER}
          onClick={() => onOpenCanvas(projectId, nodeId)}
        >
          <ExternalLink size={13} />
        </button>
      </div>

      {detail.summary && (
        <div className="mb-3 rounded-[10px] border border-line bg-surface p-3 text-[12.5px] leading-relaxed text-ink-strong">
          {detail.summary}
        </div>
      )}
      {detail.error && (
        <div className="mb-3 rounded-[10px] border border-state-error/35 bg-state-error-soft p-3 text-[12px] leading-relaxed text-state-error">
          {detail.error}
        </div>
      )}

      <div className="mb-3 grid grid-cols-2 gap-x-3 gap-y-1.5 text-[11.5px]">
        <span className="text-ink-subtle">开始</span>
        <span className="text-ink">{stamp(detail.started_at)}</span>
        <span className="text-ink-subtle">结束</span>
        <span className="text-ink">{stamp(detail.finished_at)}</span>
        {duration !== null && (
          <>
            <span className="text-ink-subtle">用时</span>
            <span className="text-ink">{formatDuration(duration)}</span>
          </>
        )}
        <span className="text-ink-subtle">方向</span>
        <span className="truncate text-ink" title={detail.planspace_id ?? undefined}>
          {detail.planspace_id ? detail.planspace_id.split(".").pop() : "项目层"}
        </span>
      </div>

      {detail.prompt && (
        <div className="mb-3">
          <div className="mb-1 text-[11.5px] font-semibold text-ink-strong">提示词</div>
          <div className="max-h-64 overflow-y-auto whitespace-pre-wrap rounded-[10px] border border-line bg-surface p-2.5 text-[12px] leading-relaxed text-ink">
            {detail.prompt}
          </div>
        </div>
      )}
    </div>
  );
}

function formatDuration(seconds: number): string {
  if (seconds < 60) return `${Math.round(seconds)} 秒`;
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes} 分 ${Math.round(seconds % 60)} 秒`;
  return `${Math.floor(minutes / 60)} 小时 ${minutes % 60} 分`;
}

/* ---- waiting for me ---- */

function WaitingDetail({ rows, projectId, onOpenNode, onOpenCanvas }: Props & { projectId: string }) {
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
          <div className="flex items-center gap-2">
            <button
              type="button"
              className={PRIMARY}
              onClick={() => onOpenNode(projectId, step.node_id, { kind: "waiting", projectId })}
            >
              查看详情
            </button>
            <button type="button" className={BUTTON} onClick={() => onOpenCanvas(projectId, step.node_id)}>
              <ExternalLink size={13} /> 画布
            </button>
          </div>
        </div>
      ))}
    </div>
  );
}

/* ---- directions: hide and restore ---- */

function LanesDetail({ rows, projectId, onHideLane, onShowLane, onOpenCanvas }: Props & { projectId: string }) {
  const row = rows.find((item) => item.project_id === projectId);
  if (!row) return null;
  return (
    <div className="home-sidebar-swap">
      <div className="mb-4 flex items-center gap-2 text-[14px] font-semibold text-ink-strong">
        <ProjectGlyph icon={row.icon} size={20} />
        <span className="truncate">{row.name || "未命名"}</span>
      </div>
      <div className="mb-4 text-[11.5px] leading-relaxed text-ink-subtle">
        隐藏只是不再画在时间线上，方向的步骤和日程都还在；随时可以恢复。
      </div>

      <div className="mb-1.5 text-[11.5px] font-semibold text-ink-strong">显示中</div>
      {row.lanes.length === 0 && <div className="text-[12px] text-ink-muted">这个项目还没有方向。</div>}
      <div className="mb-5 space-y-1">
        {row.lanes.map((lane) => (
          <div key={lane.planspace_id} className="flex items-center gap-1 rounded-md pl-1.5 pr-1 hover:bg-surface-sunken">
            <span className="min-w-0 flex-1 truncate py-1 text-[12.5px] text-ink" title={lane.title}>
              {lane.title}
            </span>
            <button
              type="button"
              title="从时间线移除这个方向"
              aria-label="从时间线移除这个方向"
              className={CANVAS_TRIGGER}
              onClick={() => onHideLane(lane.planspace_id)}
            >
              <EyeOff size={12} />
            </button>
          </div>
        ))}
      </div>

      {row.hidden_lanes.length > 0 && (
        <>
          <div className="mb-1.5 text-[11.5px] font-semibold text-ink-strong">已移除</div>
          <div className="space-y-1">
            {row.hidden_lanes.map((lane) => (
              <div key={lane.planspace_id} className="flex items-center gap-1 rounded-md pl-1.5 pr-1 hover:bg-surface-sunken">
                <span className="min-w-0 flex-1 truncate py-1 text-[12.5px] text-ink-muted" title={lane.title}>
                  {lane.title}
                </span>
                <button
                  type="button"
                  title="重新加到时间线"
                  aria-label="重新加到时间线"
                  className="inline-flex h-6 items-center gap-1 rounded-[7px] px-1.5 text-[11px] text-ink-muted transition hover:bg-surface hover:text-ink"
                  onClick={() => onShowLane(lane.planspace_id)}
                >
                  <RotateCcw size={11} /> 恢复
                </button>
              </div>
            ))}
          </div>
        </>
      )}

      <button
        type="button"
        className={BUTTON + " mt-5 w-full"}
        onClick={() => onOpenCanvas(row.project_id)}
      >
        <ExternalLink size={13} /> 在新标签页打开项目画布
      </button>
    </div>
  );
}
