import { useEffect, useMemo, useRef, useState } from "react";
import {
  ArrowLeft,
  Check,
  ExternalLink,
  EyeOff,
  Trash2,
  X,
} from "lucide-react";

import { getNodeDetail } from "../../api";
import {
  CATEGORY_LABEL,
  NODE_KIND_LABEL,
  formatDay,
  isLiveState,
  isWaitingState,
  laneColorValue,
  nodeStateLabel,
  type LaneInfo,
  type PanelSubject,
  type Plan,
  type PlanFields,
  type ProjectRow,
  type TimelineNode,
  type TimelineSnapshot,
} from "../../timeline";
import { transitiveReduceNodeEdges } from "../../timelineLayout";
import type { NodeDetail } from "../../types";
import { ProjectGlyph } from "../ProjectGlyph";

const INPUT =
  "h-9 w-full rounded-[9px] border border-line bg-surface-sunken px-[11px] text-[13px] text-ink-strong outline-none transition-colors duration-[140ms] focus:border-brand focus:bg-surface-raised disabled:opacity-55";
const BUTTON =
  "inline-flex h-[32px] items-center justify-center gap-1.5 rounded-[9px] border border-line bg-surface-raised px-3 text-[12.5px] font-medium text-ink transition-[border-color,color,background-color,transform] duration-[140ms] hover:border-line-strong hover:text-ink-strong active:scale-[.97] disabled:cursor-not-allowed disabled:opacity-45";
const PRIMARY =
  "inline-flex h-[32px] items-center justify-center gap-1.5 rounded-[9px] bg-brand px-3 text-[12.5px] font-medium text-white transition-[filter,transform] duration-[90ms] hover:brightness-95 active:scale-[.97] disabled:opacity-50";
const CANVAS_TRIGGER =
  "inline-grid h-6 w-6 flex-none place-items-center rounded-[7px] text-ink-subtle transition-colors duration-[120ms] hover:bg-surface-sunken hover:text-ink focus-visible:bg-surface-sunken focus-visible:text-ink focus-visible:outline-none";

export type PanelCallbacks = {
  onClose: () => void;
  onBack: () => void;
  onUpdatePlan: (plan: Plan, fields: PlanFields) => Promise<Plan | null>;
  onDeletePlan: (plan: Plan) => Promise<void>;
  onBindNodes: (plan: Plan, nodeIds: string[]) => Promise<void>;
  onUnbindNodes: (plan: Plan, nodeIds: string[]) => Promise<void>;
  onSetUserPreview: (projectId: string, nodeId: string, text: string) => Promise<void>;
  onHideLane: (projectId: string, planspaceId: string) => void;
  onShowLane: (projectId: string, planspaceId: string) => void;
  onOpenCanvas: (projectId: string, nodeId?: string | null) => void;
  onExitHighlight: () => void;
  onOpenPlan: (planId: string, from?: PanelSubject) => void;
  onOpenNode: (projectId: string, nodeId: string, from?: PanelSubject) => void;
};

type Props = PanelCallbacks & {
  subject: PanelSubject;
  snapshot: TimelineSnapshot | null;
  busy: boolean;
};

const TITLES: Record<Exclude<PanelSubject, null>["kind"], string> = {
  project: "项目信息",
  plan: "计划",
  node: "节点",
};

function Field({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <label className="mb-3.5 block">
      <span className="mb-1.5 block text-[11.5px] font-semibold text-ink-strong">{label}</span>
      {children}
    </label>
  );
}

export function panelNodeOf(subject: PanelSubject): { projectId: string; nodeId: string } | null {
  return subject?.kind === "node" ? { projectId: subject.projectId, nodeId: subject.nodeId } : null;
}

export function TimelinePanel(props: Props) {
  const { subject, onClose, onBack } = props;
  const title = subject ? TITLES[subject.kind] : "";
  const canGoBack = (subject?.kind === "node" || subject?.kind === "plan") && !!subject.from;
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
            <button type="button" onClick={onBack} title="返回上一层" aria-label="返回上一层"
              className="inline-grid h-[30px] w-[30px] flex-none place-items-center rounded-[9px] text-ink-muted transition-colors duration-[140ms] hover:bg-surface-sunken hover:text-ink-strong">
              <ArrowLeft size={15} />
            </button>
          )}
          <span className="truncate text-[10.5px] font-semibold uppercase tracking-[0.14em] text-ink-subtle">{title}</span>
        </div>
        <button type="button" onClick={onClose} title="关闭（Esc）" aria-label="关闭"
          className="inline-grid h-[34px] w-[34px] flex-none place-items-center rounded-[9px] text-ink-muted transition-colors duration-[140ms] hover:bg-surface-sunken hover:text-ink-strong">
          <X size={16} />
        </button>
      </div>
      <div className="flex-1 overflow-y-auto p-5">
        {subject?.kind === "project" && <ProjectInfo key={subject.projectId} {...props} projectId={subject.projectId} />}
        {subject?.kind === "plan" && (
          <PlanEditor key={subject.planId} {...props} planId={subject.planId} rows={props.snapshot?.rows ?? []} />
        )}
        {subject?.kind === "node" && (
          <NodeDetailView key={`${subject.projectId}:${subject.nodeId}`} {...props} projectId={subject.projectId} nodeId={subject.nodeId} />
        )}
      </div>
    </aside>
  );
}

function rowOf(snapshot: TimelineSnapshot | null, projectId: string | null): ProjectRow | null {
  if (!snapshot || !projectId) return null;
  return snapshot.rows.find((row) => row.project_id === projectId) ?? null;
}

function nodeOf(row: ProjectRow | null, nodeId: string): TimelineNode | null {
  return row?.nodes.find((node) => node.id === nodeId) ?? null;
}

function laneOf(row: ProjectRow | null, node: TimelineNode | null): LaneInfo | null {
  if (!row || !node?.planspace_id) return null;
  return (
    row.lanes.find((lane) => lane.planspace_id === node.planspace_id)
    ?? row.hidden_lanes.find((lane) => lane.planspace_id === node.planspace_id)
    ?? null
  );
}

/* ---- Project Info ---- */

function ProjectInfo({ snapshot, projectId, onOpenCanvas, onExitHighlight, onHideLane, onShowLane, onOpenPlan }: Props & { projectId: string }) {
  const row = rowOf(snapshot, projectId);
  if (!row) return <div className="pt-10 text-center text-[12.5px] text-ink-muted">这个项目已不在时间线上。</div>;
  const waiting = row.nodes.filter((node) => isWaitingState(node.state)).length;
  const running = row.nodes.filter((node) => isLiveState(node.state) && !isWaitingState(node.state)).length;
  const plans = (snapshot?.plans ?? []).filter((plan) => plan.project_id === projectId);
  const bound = new Set(plans.flatMap((plan) => plan.node_ids));
  return (
    <div className="home-sidebar-swap">
      <div className="mb-4 flex items-center gap-2 text-[14px] font-semibold text-ink-strong">
        <ProjectGlyph icon={row.icon} size={28} />
        <span className="min-w-0 truncate">{row.name || "未命名"}</span>
      </div>

      <div className="mb-4 flex flex-wrap gap-1.5 text-[11.5px]">
        {running > 0 && (
          <span className="rounded-full border border-line px-2 py-0.5 text-ink-muted">运行中 {running}</span>
        )}
        {waiting > 0 && (
          <span className="rounded-full border border-line px-2 py-0.5 text-state-waiting">等你处理 {waiting}</span>
        )}
        <span className="rounded-full border border-line px-2 py-0.5 text-ink-muted">节点 {row.nodes.length}</span>
        <span className="rounded-full border border-line px-2 py-0.5 text-ink-muted">计划 {plans.length}</span>
        <span className="rounded-full border border-line px-2 py-0.5 text-ink-muted">已绑定 {bound.size}</span>
      </div>

      <div className="mb-1.5 text-[11.5px] font-semibold text-ink-strong">方向显隐</div>
      <div className="mb-4 text-[11px] leading-relaxed text-ink-subtle">
        取消勾选只会隐藏这个方向在时间线上的节点，绑定关系完好，随时可以勾回来。
      </div>
      <div className="mb-5 space-y-1">
        {row.lanes.map((lane) => (
          <label key={lane.planspace_id} className="flex cursor-pointer items-center gap-2 rounded-md px-1.5 py-1 hover:bg-surface-sunken">
            <input
              type="checkbox"
              checked
              onChange={() => onHideLane(projectId, lane.planspace_id)}
              className="accent-[rgb(var(--brand))]"
            />
            <span className="inline-block h-2.5 w-2.5 flex-none rounded-full" style={{ background: laneColorValue(lane.color, lane.planspace_id) }} />
            <span className="min-w-0 flex-1 truncate text-[12.5px] text-ink" title={lane.title}>{lane.title}</span>
          </label>
        ))}
        {row.hidden_lanes.map((lane) => (
          <label key={lane.planspace_id} className="flex cursor-pointer items-center gap-2 rounded-md px-1.5 py-1 text-ink-muted hover:bg-surface-sunken">
            <input
              type="checkbox"
              checked={false}
              onChange={() => onShowLane(projectId, lane.planspace_id)}
              className="accent-[rgb(var(--brand))]"
            />
            <span className="inline-block h-2.5 w-2.5 flex-none rounded-full opacity-50" style={{ background: laneColorValue(lane.color, lane.planspace_id) }} />
            <span className="min-w-0 flex-1 truncate text-[12.5px]" title={lane.title}>{lane.title}</span>
            <EyeOff size={12} className="flex-none text-ink-subtle" />
          </label>
        ))}
        {row.lanes.length === 0 && row.hidden_lanes.length === 0 && (
          <div className="text-[12px] text-ink-muted">这个项目还没有方向。</div>
        )}
      </div>

      {plans.length > 0 && (
        <>
          <div className="mb-1.5 text-[11.5px] font-semibold text-ink-strong">计划概览</div>
          <div className="mb-5 space-y-1">
            {plans.map((plan) => (
              <button
                key={plan.id}
                type="button"
                onClick={() => onOpenPlan(plan.id, { kind: "project", projectId })}
                className="flex w-full items-center gap-2 rounded-md px-1.5 py-1 text-left transition-colors hover:bg-surface-sunken"
              >
                <span className="min-w-0 flex-1 truncate text-[12.5px] text-ink">{plan.title}</span>
                <span className="flex-none text-[11px] tabular-nums text-ink-subtle">
                  {formatDay(plan.date_start)}–{formatDay(plan.date_end)} · {plan.node_ids.length} 个节点
                </span>
              </button>
            ))}
          </div>
        </>
      )}

      <button type="button" className={BUTTON + " w-full"} onClick={() => onOpenCanvas(projectId)}>
        <ExternalLink size={13} /> 在新标签页打开项目画布
      </button>
      <button type="button" className={BUTTON + " mt-2 w-full"} onClick={onExitHighlight}>
        退出聚焦（Esc）
      </button>
    </div>
  );
}

/* ---- Plan editor ---- */

function reaches(plans: Plan[], from: string, target: string): boolean {
  const byId = new Map(plans.map((plan) => [plan.id, plan]));
  const stack = [from];
  const seen = new Set<string>();
  while (stack.length > 0) {
    const current = stack.pop()!;
    if (current === target) return true;
    if (seen.has(current)) continue;
    seen.add(current);
    const plan = byId.get(current);
    if (!plan) continue;
    for (const dep of plan.depends_on) stack.push(dep);
  }
  return false;
}

function PlanEditor({
  snapshot, planId, busy, rows, onUpdatePlan, onDeletePlan, onBindNodes, onUnbindNodes, onOpenPlan,
}: Props & { planId: string; rows: ProjectRow[] }) {
  const plans = snapshot?.plans ?? [];
  const plan = plans.find((item) => item.id === planId) ?? null;
  const [title, setTitle] = useState(plan?.title ?? "");
  const [body, setBody] = useState(plan?.body ?? "");
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const titleInputRef = useRef<HTMLInputElement | null>(null);

  useEffect(() => {
    setTitle(plan?.title ?? "");
    setBody(plan?.body ?? "");
  }, [plan?.updated_at]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    if (plan?.title === "新计划" && titleInputRef.current) {
      titleInputRef.current.focus({ preventScroll: true });
      titleInputRef.current.select();
    }
  }, [plan?.id]); // eslint-disable-line react-hooks/exhaustive-deps

  const row = rowOf(snapshot, plan?.project_id ?? null);
  const projectPlans = useMemo(
    () => plans.filter((item) => item.project_id === plan?.project_id && plan?.project_id !== null),
    [plans, plan?.project_id],
  );
  if (!plan) {
    return <div className="pt-10 text-center text-[12.5px] text-ink-muted">这个计划已不存在。</div>;
  }
  const dirty = title.trim() !== plan.title || body !== plan.body;
  const save = (fields: PlanFields) => void onUpdatePlan(plan, fields);
  const boundNodes = plan.node_ids
    .map((id) => nodeOf(row, id))
    .filter((node): node is TimelineNode => node !== null);
  const boundIds = new Set(projectPlans.flatMap((item) => item.node_ids));
  const candidates = (row?.nodes ?? []).filter(
    (node) =>
      node.day >= plan.date_start
      && node.day <= plan.date_end
      && !boundIds.has(node.id),
  );
  const downstream = plans.filter((item) => item.depends_on.includes(plan.id));
  const addable = plans.filter(
    (item) =>
      item.id !== plan.id
      && !plan.depends_on.includes(item.id)
      && !reaches(plans, item.id, plan.id),
  );

  return (
    <div className="home-sidebar-swap">
      <Field label="标题">
        <input
          ref={titleInputRef}
          className={INPUT}
          value={title}
          maxLength={200}
          onChange={(event) => setTitle(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === "Enter" && dirty && title.trim()) save({ title: title.trim(), body });
          }}
        />
      </Field>
      <Field label="备注（Markdown）">
        <textarea
          className={INPUT + " h-24 resize-y py-2 leading-relaxed"}
          value={body}
          onChange={(event) => setBody(event.target.value)}
        />
      </Field>
      {dirty && (
        <div className="-mt-1.5 mb-4 flex gap-2">
          <button type="button" className={PRIMARY} disabled={busy || !title.trim()} onClick={() => save({ title: title.trim(), body })}>
            保存
          </button>
          <button type="button" className={BUTTON} onClick={() => { setTitle(plan.title); setBody(plan.body); }}>
            还原
          </button>
        </div>
      )}

      <div className="mb-3.5 grid grid-cols-2 gap-2">
        <Field label="开始">
          <input
            type="date"
            className={INPUT}
            value={plan.date_start}
            disabled={busy}
            onChange={(event) => {
              const value = event.target.value;
              if (!value) return;
              const nextEnd = value > plan.date_end ? value : plan.date_end;
              const kept = plan.node_ids.filter((id) => {
                const n = nodeOf(row, id);
                return !n || (n.day >= value && n.day <= nextEnd);
              });
              save({ date_start: value, date_end: nextEnd, node_ids: kept });
            }}
          />
        </Field>
        <Field label="结束">
          <input
            type="date"
            className={INPUT}
            value={plan.date_end}
            min={plan.date_start}
            disabled={busy}
            onChange={(event) => {
              const value = event.target.value;
              if (!value) return;
              const nextEnd = value < plan.date_start ? plan.date_start : value;
              const kept = plan.node_ids.filter((id) => {
                const n = nodeOf(row, id);
                return !n || (n.day >= plan.date_start && n.day <= nextEnd);
              });
              save({ date_end: nextEnd, node_ids: kept });
            }}
          />
        </Field>
      </div>

      <Field label="归属项目">
        <select
          className={INPUT}
          value={plan.project_id ?? ""}
          disabled={busy}
          onChange={(event) => save({ project_id: event.target.value || null })}
        >
          <option value="">未归属项目（虚拟项目行）</option>
          {rows.map((item) => (
            <option key={item.project_id} value={item.project_id}>{item.name || "未命名"}</option>
          ))}
        </select>
      </Field>

      <div className="mb-3.5">
        <div className="mb-1.5 text-[11.5px] font-semibold text-ink-strong">依赖的上游计划</div>
        {plan.depends_on.length === 0 && <div className="mb-1.5 text-[12px] text-ink-muted">没有上游计划。</div>}
        <div className="mb-1.5 flex flex-wrap gap-1.5">
          {plan.depends_on.map((id) => {
            const other = plans.find((item) => item.id === id);
            return (
              <span key={id} className="inline-flex items-center overflow-hidden rounded-md border border-line text-[11.5px]">
                <button type="button" className="max-w-[160px] truncate px-1.5 py-0.5 text-ink hover:bg-surface-sunken" onClick={() => onOpenPlan(id)}>
                  {other?.title ?? id}
                </button>
                <button type="button" title="移除依赖" aria-label="移除依赖" disabled={busy}
                  onClick={() => save({ depends_on: plan.depends_on.filter((dep) => dep !== id) })}
                  className="grid h-6 w-5 place-items-center border-l border-line text-ink-subtle hover:bg-surface-sunken hover:text-state-error">
                  <X size={11} />
                </button>
              </span>
            );
          })}
        </div>
        {addable.length > 0 && (
          <select
            className={INPUT}
            value=""
            disabled={busy}
            onChange={(event) => event.target.value && save({ depends_on: [...plan.depends_on, event.target.value] })}
          >
            <option value="">+ 添加上游计划…</option>
            {addable.map((item) => (
              <option key={item.id} value={item.id}>{item.title}{item.project_id ? "" : "（未归属）"}</option>
            ))}
          </select>
        )}
      </div>

      <div className="mb-3.5">
        <div className="mb-1.5 text-[11.5px] font-semibold text-ink-strong">依赖它的下游计划</div>
        {downstream.length === 0 && <div className="text-[12px] text-ink-muted">没有下游计划。</div>}
        <div className="flex flex-wrap gap-1.5">
          {downstream.map((item) => (
            <span key={item.id} className="inline-flex items-center overflow-hidden rounded-md border border-line text-[11.5px]">
              <button type="button" className="max-w-[160px] truncate px-1.5 py-0.5 text-ink hover:bg-surface-sunken" onClick={() => onOpenPlan(item.id)}>
                {item.title}
              </button>
              <button type="button" title="断开依赖" aria-label="断开依赖" disabled={busy}
                onClick={() => void onUpdatePlan(item, { depends_on: item.depends_on.filter((dep) => dep !== plan.id) })}
                className="grid h-6 w-5 place-items-center border-l border-line text-ink-subtle hover:bg-surface-sunken hover:text-state-error">
                <X size={11} />
              </button>
            </span>
          ))}
        </div>
      </div>

      <div className="mb-4 border-t border-line pt-3">
        <div className="mb-1.5 text-[11.5px] font-semibold text-ink-strong">已绑定节点（{plan.node_ids.length}）</div>
        {boundNodes.length === 0 && <div className="mb-2 text-[12px] text-ink-muted">还没有绑定节点。可以拖入节点，或在下面勾选时段内未绑定的节点。</div>}
        <div className="mb-2 space-y-1">
          {boundNodes.map((node) => {
            const outside = node.day < plan.date_start || node.day > plan.date_end;
            return (
              <div key={node.id} className="flex items-center gap-1.5 rounded-md border border-line bg-surface px-2 py-1">
                <span className="inline-block h-2 w-2 flex-none rounded-full" style={{ background: laneColorValue(node.lane_color, node.planspace_id) }} />
                <span className="flex-none text-[11px] tabular-nums text-ink-subtle">{formatDay(node.day)}</span>
                <span className={"min-w-0 flex-1 truncate text-[12px] " + (outside ? "text-state-error" : "text-ink-strong")} title={node.preview}>
                  {node.preview || "（无摘要）"}
                </span>
                <button type="button" title="解绑" aria-label="解绑" disabled={busy}
                  onClick={() => void onUnbindNodes(plan, [node.id])}
                  className={CANVAS_TRIGGER}>
                  <X size={12} />
                </button>
              </div>
            );
          })}
        </div>

        {plan.project_id && candidates.length > 0 && (
          <>
            <div className="mb-1.5 text-[11.5px] text-ink-muted">时段内未绑定节点</div>
            <div className="mb-2 max-h-48 space-y-1 overflow-y-auto rounded-[9px] border border-line bg-surface p-1.5">
              {candidates.map((node) => {
                const checked = selected.has(node.id);
                return (
                  <label key={node.id} className="flex cursor-pointer items-center gap-1.5 rounded-md px-1.5 py-1 hover:bg-surface-sunken">
                    <input
                      type="checkbox"
                      checked={checked}
                      onChange={() => setSelected((current) => {
                        const next = new Set(current);
                        if (next.has(node.id)) next.delete(node.id);
                        else next.add(node.id);
                        return next;
                      })}
                      className="accent-[rgb(var(--brand))]"
                    />
                    <span className="inline-block h-2 w-2 flex-none rounded-full" style={{ background: laneColorValue(node.lane_color, node.planspace_id) }} />
                    <span className="flex-none text-[11px] tabular-nums text-ink-subtle">{formatDay(node.day)}</span>
                    <span className="min-w-0 flex-1 truncate text-[12px] text-ink" title={node.preview}>{node.preview || "（无摘要）"}</span>
                  </label>
                );
              })}
            </div>
            <button
              type="button"
              className={PRIMARY + " w-full"}
              disabled={busy || selected.size === 0}
              onClick={() => {
                const ids = [...selected].filter((id) => candidates.some((node) => node.id === id));
                setSelected(new Set());
                void onBindNodes(plan, ids);
              }}
            >
              <Check size={14} /> 绑定所选（{selected.size}）
            </button>
          </>
        )}
        {!plan.project_id && (
          <div className="text-[11px] leading-relaxed text-ink-subtle">未归属项目的计划不能绑定节点；把计划归属到某个项目后即可绑定。</div>
        )}
      </div>

      <div className="mt-6 border-t border-line pt-4">
        {confirmDelete ? (
          <div className="flex items-center gap-2">
            <button type="button" className={BUTTON + " border-state-error/40 text-state-error"} disabled={busy}
              onClick={() => void onDeletePlan(plan)}>
              确认删除
            </button>
            <button type="button" className={BUTTON} onClick={() => setConfirmDelete(false)}>取消</button>
            <span className="text-[11px] text-ink-subtle">只解绑节点，不删节点</span>
          </div>
        ) : (
          <button type="button" className={BUTTON} onClick={() => setConfirmDelete(true)}>
            <Trash2 size={14} /> 删除计划
          </button>
        )}
        <div className="mt-3 text-[11px] text-ink-subtle">
          创建于 {new Date(plan.created_at * 1000).toLocaleString()}
        </div>
      </div>
    </div>
  );
}

/* ---- Node detail ---- */

function durationText(seconds: number): string {
  if (seconds < 60) return `${Math.round(seconds)} 秒`;
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes} 分 ${Math.round(seconds % 60)} 秒`;
  return `${Math.floor(minutes / 60)} 小时 ${minutes % 60} 分`;
}

function stampText(value: number | null | undefined): string {
  if (!value) return "—";
  return new Date(value * 1000).toLocaleString();
}

function NodeDetailView({
  snapshot, projectId, nodeId, subject, busy, onSetUserPreview, onBindNodes, onUnbindNodes, onOpenNode, onOpenCanvas,
}: Props & { projectId: string; nodeId: string }) {
  const row = rowOf(snapshot, projectId);
  const node = nodeOf(row, nodeId);
  const plans = (snapshot?.plans ?? []).filter((plan) => plan.project_id === projectId);
  const currentPlan = plans.find((plan) => plan.node_ids.includes(nodeId)) ?? null;
  const [draft, setDraft] = useState(node?.user_preview ?? "");
  const [detail, setDetail] = useState<NodeDetail | null>(null);

  useEffect(() => {
    setDraft(node?.user_preview ?? "");
  }, [node?.user_preview]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    let live = true;
    setDetail(null);
    getNodeDetail(projectId, nodeId)
      .then((value) => {
        if (live) setDetail(value);
      })
      .catch(() => undefined);
    return () => {
      live = false;
    };
  }, [projectId, nodeId]);

  const reducedEdges = useMemo(
    () => (row ? transitiveReduceNodeEdges(row.nodes) : []),
    [row],
  );
  if (!node || !row) {
    return <div className="pt-10 text-center text-[12.5px] text-ink-muted">这个节点已不在时间线上。</div>;
  }
  const lane = laneOf(row, node);
  const color = laneColorValue(node.lane_color, node.planspace_id);
  const dirty = draft !== node.user_preview;
  const upstream = reducedEdges.filter((edge) => edge.to === nodeId).map((edge) => edge.from);
  const downstream = reducedEdges
    .filter((edge) => edge.from === nodeId)
    .map((edge) => nodeOf(row, edge.to))
    .filter((other): other is TimelineNode => other !== null);
  const eligiblePlans = plans.filter(
    (plan) => plan.id === currentPlan?.id || (plan.date_start <= node.day && node.day <= plan.date_end),
  );
  const started = node.started_at ?? detail?.started_at ?? null;
  const finished = node.finished_at ?? detail?.finished_at ?? null;
  const duration = started && finished ? Math.max(0, finished - started) : null;
  const prompt = detail?.prompt ?? "";

  const switchPlan = (targetId: string) => {
    if (targetId === (currentPlan?.id ?? "")) return;
    if (!targetId) {
      if (currentPlan) void onUnbindNodes(currentPlan, [nodeId]);
      return;
    }
    const target = plans.find((plan) => plan.id === targetId);
    if (target) void onBindNodes(target, [nodeId]);
  };

  return (
    <div className="home-sidebar-swap">
      <div className="mb-3 flex items-start justify-between gap-2">
        <div className="flex min-w-0 flex-wrap items-center gap-1.5 text-[11px]">
          <span className="inline-block h-2.5 w-2.5 rounded-full" style={{ background: color }} />
          <span className="rounded-full border border-line px-2 py-0.5 text-ink-muted">{NODE_KIND_LABEL[node.kind] ?? node.kind}</span>
          <span className="rounded-full border border-line px-2 py-0.5 text-ink-muted">{nodeStateLabel(node.state)}</span>
          {node.category && (
            <span className="rounded-full border border-line px-2 py-0.5 text-ink-muted">{CATEGORY_LABEL[node.category] ?? node.category}</span>
          )}
        </div>
        <button type="button" title="在新标签页的画布中打开" aria-label="在新标签页的画布中打开" className={CANVAS_TRIGGER}
          onClick={() => onOpenCanvas(projectId, nodeId)}>
          <ExternalLink size={13} />
        </button>
      </div>
      <div className="mb-3 font-mono text-[11px] text-ink-subtle">{nodeId} · {lane?.title ?? "项目层"} · {formatDay(node.day, true)}</div>

      <div className="mb-4 rounded-[10px] border border-line bg-surface p-3">
        <div className="mb-1.5 text-[11.5px] font-semibold text-ink-strong">时间线预览（User Preview）</div>
        <textarea
          className={INPUT + " h-20 resize-y py-2 leading-relaxed"}
          value={draft}
          placeholder={node.default_preview || "（留空使用默认预览）"}
          onChange={(event) => setDraft(event.target.value)}
        />
        <div className="mt-2 flex items-center gap-2">
          <button type="button" className={PRIMARY} disabled={busy || !dirty}
            onClick={() => void onSetUserPreview(projectId, nodeId, draft)}>
            保存
          </button>
          <button type="button" className={BUTTON} disabled={busy || !node.user_preview}
            onClick={() => { setDraft(""); void onSetUserPreview(projectId, nodeId, ""); }}>
            恢复默认
          </button>
        </div>
        <div className="mt-2 text-[11px] leading-relaxed text-ink-subtle">只影响时间线上的展示文字，不会改动节点本身。</div>
      </div>

      <Field label="所属计划">
        <select className={INPUT} value={currentPlan?.id ?? ""} disabled={busy} onChange={(event) => switchPlan(event.target.value)}>
          <option value="">未绑定</option>
          {eligiblePlans.map((plan) => (
            <option key={plan.id} value={plan.id}>{plan.title}</option>
          ))}
        </select>
      </Field>

      {node.motivation && (
        <div className="mb-3">
          <div className="mb-1 text-[11.5px] font-semibold text-ink-strong">动机（motivation）</div>
          <div className="whitespace-pre-wrap rounded-[10px] border border-line bg-surface p-2.5 text-[12px] leading-relaxed text-ink">{node.motivation}</div>
        </div>
      )}
      {node.summary && (
        <div className="mb-3">
          <div className="mb-1 text-[11.5px] font-semibold text-ink-strong">摘要（summary）</div>
          <div className="whitespace-pre-wrap rounded-[10px] border border-line bg-surface p-2.5 text-[12px] leading-relaxed text-ink">{node.summary}</div>
        </div>
      )}
      {node.next_implications && (
        <div className="mb-3">
          <div className="mb-1 text-[11.5px] font-semibold text-ink-strong">后续（next implications）</div>
          <div className="whitespace-pre-wrap rounded-[10px] border border-line bg-surface p-2.5 text-[12px] leading-relaxed text-ink">{node.next_implications}</div>
        </div>
      )}

      {(upstream.length > 0 || downstream.length > 0) && (
        <div className="mb-3">
          <div className="mb-1 text-[11.5px] font-semibold text-ink-strong">上下游节点</div>
          {upstream.length > 0 && (
            <div className="mb-1.5">
              <span className="mr-1.5 text-[11px] text-ink-subtle">上游</span>
              {upstream.map((id) => (
                <button key={id} type="button" onClick={() => onOpenNode(projectId, id, subject)}
                  className="mb-1 mr-1.5 inline-block max-w-[180px] truncate rounded-md border border-line px-1.5 py-0.5 text-[11.5px] text-ink hover:border-line-strong">
                  {nodeOf(row, id)?.preview || id.slice(0, 8)}
                </button>
              ))}
            </div>
          )}
          {downstream.length > 0 && (
            <div>
              <span className="mr-1.5 text-[11px] text-ink-subtle">下游</span>
              {downstream.map((other) => (
                <button key={other.id} type="button" onClick={() => onOpenNode(projectId, other.id, subject)}
                  className="mb-1 mr-1.5 inline-block max-w-[180px] truncate rounded-md border border-line px-1.5 py-0.5 text-[11.5px] text-ink hover:border-line-strong">
                  {other.preview || other.id.slice(0, 8)}
                </button>
              ))}
            </div>
          )}
        </div>
      )}

      <div className="mb-3 grid grid-cols-2 gap-x-3 gap-y-1.5 text-[11.5px]">
        <span className="text-ink-subtle">开始</span>
        <span className="text-ink">{stampText(started)}</span>
        <span className="text-ink-subtle">结束</span>
        <span className="text-ink">{stampText(finished)}</span>
        {duration !== null && (
          <>
            <span className="text-ink-subtle">耗时</span>
            <span className="text-ink">{durationText(duration)}</span>
          </>
        )}
      </div>

      {prompt && (
        <div className="mb-3">
          <div className="mb-1 text-[11.5px] font-semibold text-ink-strong">原始 Prompt</div>
          <div className="max-h-64 overflow-y-auto whitespace-pre-wrap rounded-[10px] border border-line bg-surface p-2.5 text-[12px] leading-relaxed text-ink">{prompt}</div>
        </div>
      )}

      <button type="button" className={BUTTON + " w-full"} onClick={() => onOpenCanvas(projectId, nodeId)}>
        <ExternalLink size={13} /> 在新标签页画布中打开
      </button>
    </div>
  );
}
