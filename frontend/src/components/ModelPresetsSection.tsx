import { useEffect, useId, useMemo, useState, type ReactNode } from "react";
import {
  ChevronDown,
  Copy,
  GripVertical,
  Pencil,
  Plus,
  Search,
  Trash2,
  X,
} from "lucide-react";
import {
  batchModelPresets,
  createModelPreset,
  deleteModelPreset,
  duplicateModelPreset,
  getGlobalState,
  reorderModelPresets,
  replaceModelPreset,
} from "../api";
import type { GlobalState, ModelPreset } from "../types";
import { providerLabel } from "../modelPresets";
import { ModalShell } from "./ModalShell";
import { Collapse } from "./Collapse";

type Props = {
  state: GlobalState;
  onChanged: (state: GlobalState) => void;
};

type Feedback = {
  tone: "success" | "warning" | "error";
  lines: string[];
};

type DragTarget = {
  id: string;
  position: "before" | "after";
};

const PROVIDERS: { value: ModelPreset["provider"]; label: string }[] = [
  { value: "codex", label: "Codex" },
  { value: "claude", label: "Claude" },
  { value: "tclaude", label: "TClaude" },
  { value: "agy", label: "Antigravity" },
];

const EFFORT_SUGGESTIONS = ["low", "medium", "high", "xhigh", "ultra"];
const PRESET_ID_PATTERN = /^[a-z0-9][a-z0-9._-]*$/;

const labelClass = "text-[10px] font-medium uppercase tracking-[0.12em] text-ink-subtle";
const inputClass =
  "w-full rounded-md border border-line bg-surface-sunken px-3 py-2 text-xs text-ink-strong focus:border-brand focus:outline-none disabled:opacity-50";
const primaryButton =
  "inline-flex items-center gap-1.5 rounded-md bg-brand px-3 py-1.5 text-xs font-medium text-white shadow-card transition hover:brightness-95 disabled:opacity-40";
const secondaryButton =
  "rounded-md border border-line bg-surface px-2.5 py-1.5 text-[11px] text-ink-muted transition hover:text-ink disabled:opacity-40";
const dangerButton =
  "rounded-md bg-state-error px-3 py-1.5 text-xs font-medium text-white shadow-card transition hover:brightness-95 disabled:opacity-40";
const actionButton =
  "inline-flex items-center gap-1 rounded-md border border-line bg-surface px-2 py-1 text-[11px] font-medium text-ink transition hover:border-line-strong disabled:opacity-40";

function emptyPreset(): ModelPreset {
  return {
    id: "",
    label: "",
    provider: "codex",
    model: "",
    description: "",
    model_provider: null,
    service_tier: null,
    reasoning_effort: null,
    status: "active",
  };
}

function slugifyLabel(label: string): string {
  const slug = label
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9._-]+/g, "-")
    .replace(/^[-._]+/, "")
    .replace(/[-._]+$/, "")
    .replace(/-+/g, "-");
  if (!slug) return "preset";
  return /^[a-z0-9]/.test(slug) ? slug : `preset-${slug}`;
}

function uniquePresetId(base: string, taken: Set<string>): string {
  if (!taken.has(base)) return base;
  let suffix = 2;
  while (taken.has(`${base}-${suffix}`)) suffix += 1;
  return `${base}-${suffix}`;
}

/**
 * The model preset manager: a sortable, filterable list with per-row actions
 * and multi-select. Edits happen in a focused dialog instead of an inline
 * form, and every change is persisted immediately.
 */
export function ModelPresetsSection({ state, onChanged }: Props) {
  const presets = state.model_presets;
  const [query, setQuery] = useState("");
  const [statusFilter, setStatusFilter] = useState<"all" | "active" | "compatibility">("all");
  const [selectedIds, setSelectedIds] = useState<Set<string>>(new Set());
  const [editor, setEditor] = useState<{ mode: "create" | "edit"; preset: ModelPreset } | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<ModelPreset | null>(null);
  const [batchDeleteOpen, setBatchDeleteOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [feedback, setFeedback] = useState<Feedback | null>(null);
  const [draggingId, setDraggingId] = useState<string | null>(null);
  const [dropTarget, setDropTarget] = useState<DragTarget | null>(null);

  useEffect(() => {
    setSelectedIds((prev) => {
      const valid = new Set(presets.map((preset) => preset.id));
      const next = new Set([...prev].filter((id) => valid.has(id)));
      return next.size === prev.size ? prev : next;
    });
  }, [presets]);

  const normalizedQuery = query.trim().toLowerCase();
  const isFiltered = normalizedQuery.length > 0 || statusFilter !== "all";
  const visible = presets.filter((preset) => {
    if (statusFilter !== "all" && preset.status !== statusFilter) return false;
    if (!normalizedQuery) return true;
    return [preset.label, preset.id, preset.model, preset.provider, preset.description ?? ""]
      .some((value) => value.toLowerCase().includes(normalizedQuery));
  });

  const labelFor = (id: string) => presets.find((preset) => preset.id === id)?.label ?? id;
  const allVisibleSelected = visible.length > 0 && visible.every((preset) => selectedIds.has(preset.id));

  const persistOrder = async (next: ModelPreset[]) => {
    const previous = presets;
    onChanged({ ...state, model_presets: next });
    setBusy(true);
    setFeedback(null);
    try {
      onChanged(await reorderModelPresets(next.map((preset) => preset.id)));
    } catch (err) {
      onChanged({ ...state, model_presets: previous });
      setFeedback({ tone: "error", lines: [String(err)] });
    } finally {
      setBusy(false);
    }
  };

  const movePreset = (draggedId: string, targetId: string, position: "before" | "after") => {
    if (draggedId === targetId) return;
    const dragged = presets.find((preset) => preset.id === draggedId);
    if (!dragged) return;
    const next = presets.filter((preset) => preset.id !== draggedId);
    const targetIndex = next.findIndex((preset) => preset.id === targetId);
    if (targetIndex < 0) return;
    next.splice(position === "after" ? targetIndex + 1 : targetIndex, 0, dragged);
    void persistOrder(next);
  };

  const moveBy = (presetId: string, delta: number) => {
    const index = presets.findIndex((preset) => preset.id === presetId);
    const swapIndex = index + delta;
    if (index < 0 || swapIndex < 0 || swapIndex >= presets.length) return;
    const next = [...presets];
    [next[index], next[swapIndex]] = [next[swapIndex], next[index]];
    void persistOrder(next);
  };

  const toggleSelected = (id: string) => {
    setSelectedIds((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };

  const toggleAllVisible = () => {
    setSelectedIds((prev) => {
      const next = new Set(prev);
      if (allVisibleSelected) visible.forEach((preset) => next.delete(preset.id));
      else visible.forEach((preset) => next.add(preset.id));
      return next;
    });
  };

  const handleDuplicate = async (preset: ModelPreset) => {
    setBusy(true);
    setFeedback(null);
    try {
      const result = await duplicateModelPreset(preset.id);
      onChanged(result.state);
      setEditor({ mode: "edit", preset: result.preset });
    } catch (err) {
      setFeedback({ tone: "error", lines: [String(err)] });
    } finally {
      setBusy(false);
    }
  };

  const runBatch = async (
    action: "delete" | "set_status" | "duplicate",
    extra?: { status?: "active" | "compatibility" },
  ) => {
    const ids = [...selectedIds];
    if (ids.length === 0) return;
    setBusy(true);
    setFeedback(null);
    try {
      const result = await batchModelPresets({ action, ids, ...extra });
      onChanged(result.state);
      const lines: string[] = [];
      if (action === "delete") {
        lines.push(`Deleted ${result.deleted.length} preset${result.deleted.length === 1 ? "" : "s"}.`);
      } else if (action === "set_status") {
        lines.push(`Updated ${result.updated.length} preset${result.updated.length === 1 ? "" : "s"} to ${extra?.status}.`);
      } else {
        lines.push(`Duplicated ${result.created.length} preset${result.created.length === 1 ? "" : "s"}.`);
      }
      for (const item of result.skipped) {
        lines.push(`Skipped “${labelFor(item.id)}”: ${item.reason}`);
      }
      setFeedback({ tone: result.skipped.length > 0 ? "warning" : "success", lines });
      setSelectedIds(new Set());
      setBatchDeleteOpen(false);
    } catch (err) {
      setFeedback({ tone: "error", lines: [String(err)] });
      setBatchDeleteOpen(false);
    } finally {
      setBusy(false);
    }
  };

  const feedbackToneClass: Record<Feedback["tone"], string> = {
    success: "border-state-done/30 bg-state-done-soft text-ink",
    warning: "border-state-waiting/40 bg-state-waiting-soft text-ink",
    error: "border-state-error/30 bg-state-error-soft text-state-error",
  };

  return (
    <section className="rounded-lg border border-line bg-surface-raised p-4 shadow-card">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <div className="font-display text-sm font-semibold text-ink-strong">Model presets</div>
          <div className="text-[11px] text-ink-muted">
            Drag to reorder — the order drives every model picker. Changes save immediately.
          </div>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <div className="relative">
            <Search
              size={13}
              className="pointer-events-none absolute left-2.5 top-1/2 -translate-y-1/2 text-ink-subtle"
            />
            <input
              value={query}
              onChange={(event) => setQuery(event.target.value)}
              placeholder="Search presets"
              aria-label="Search presets"
              className="w-44 rounded-md border border-line bg-surface-sunken py-1.5 pl-7 pr-2 text-xs text-ink-strong focus:border-brand focus:outline-none"
            />
          </div>
          <button
            type="button"
            disabled={busy}
            onClick={() => setEditor({ mode: "create", preset: emptyPreset() })}
            className={primaryButton}
          >
            <Plus size={13} /> New preset
          </button>
        </div>
      </div>

      <div className="mt-3 flex flex-wrap items-center gap-2">
        <div className="flex items-center gap-0.5 rounded-lg border border-line bg-surface-sunken p-0.5">
          {(["all", "active", "compatibility"] as const).map((value) => (
            <button
              key={value}
              type="button"
              onClick={() => setStatusFilter(value)}
              aria-pressed={statusFilter === value}
              className={`rounded-md px-2 py-1 text-[11px] font-medium capitalize transition ${
                statusFilter === value
                  ? "bg-surface-raised text-ink-strong shadow-card"
                  : "text-ink-muted hover:text-ink"
              }`}
            >
              {value}
            </button>
          ))}
        </div>
        <label className="ml-1 flex items-center gap-1.5 text-[11px] text-ink-muted">
          <input
            type="checkbox"
            checked={allVisibleSelected}
            onChange={toggleAllVisible}
            disabled={visible.length === 0}
            className="accent-brand"
          />
          Select all{visible.length > 0 ? ` (${visible.length})` : ""}
        </label>
        {isFiltered && (
          <span className="text-[10px] text-ink-subtle">Reordering is paused while a filter is active.</span>
        )}
      </div>

      {selectedIds.size > 0 && (
        <div className="mt-3 flex flex-wrap items-center gap-2 rounded-lg border border-brand/40 bg-brand-soft/50 px-3 py-2">
          <span className="text-xs font-medium text-ink-strong">{selectedIds.size} selected</span>
          <div className="ml-auto flex flex-wrap items-center gap-1.5">
            <button
              type="button"
              disabled={busy}
              onClick={() => void runBatch("duplicate")}
              className={actionButton}
            >
              <Copy size={12} /> Duplicate
            </button>
            <button
              type="button"
              disabled={busy}
              onClick={() => void runBatch("set_status", { status: "active" })}
              className={actionButton}
            >
              Set active
            </button>
            <button
              type="button"
              disabled={busy}
              onClick={() => void runBatch("set_status", { status: "compatibility" })}
              className={actionButton}
            >
              Set compatibility
            </button>
            <button
              type="button"
              disabled={busy}
              onClick={() => setBatchDeleteOpen(true)}
              className={`${actionButton} hover:border-state-error/40 hover:text-state-error`}
            >
              <Trash2 size={12} /> Delete
            </button>
            <button
              type="button"
              title="Clear selection"
              aria-label="Clear selection"
              onClick={() => setSelectedIds(new Set())}
              className="rounded-md p-1 text-ink-muted transition hover:bg-surface hover:text-ink"
            >
              <X size={13} />
            </button>
          </div>
        </div>
      )}

      {feedback && (
        <div
          role="status"
          className={`mt-3 flex items-start justify-between gap-3 rounded-md border px-3 py-2 text-[11px] leading-relaxed ${feedbackToneClass[feedback.tone]}`}
        >
          <div className="space-y-0.5">
            {feedback.lines.map((line, index) => (
              <div key={index}>{line}</div>
            ))}
          </div>
          <button
            type="button"
            aria-label="Dismiss message"
            onClick={() => setFeedback(null)}
            className="shrink-0 rounded p-0.5 opacity-70 transition hover:opacity-100"
          >
            <X size={12} />
          </button>
        </div>
      )}

      <div className="mt-3 space-y-1.5">
        {presets.length === 0 && (
          <div className="rounded-lg border border-dashed border-line px-4 py-6 text-center text-xs text-ink-muted">
            No presets configured yet. Create one to get started.
          </div>
        )}
        {presets.length > 0 && visible.length === 0 && (
          <div className="rounded-lg border border-dashed border-line px-4 py-6 text-center text-xs text-ink-muted">
            No presets match the current filter.
          </div>
        )}
        {visible.map((preset) => {
          const selected = selectedIds.has(preset.id);
          const dropHere = dropTarget?.id === preset.id;
          const canDrag = !isFiltered && !busy;
          return (
            <div
              key={preset.id}
              onDragOver={(event) => {
                if (!canDrag || !draggingId || draggingId === preset.id) return;
                event.preventDefault();
                const rect = event.currentTarget.getBoundingClientRect();
                const position = event.clientY < rect.top + rect.height / 2 ? "before" : "after";
                setDropTarget((prev) =>
                  prev && prev.id === preset.id && prev.position === position
                    ? prev
                    : { id: preset.id, position },
                );
              }}
              onDrop={(event) => {
                event.preventDefault();
                if (canDrag && draggingId && dropTarget) {
                  movePreset(draggingId, dropTarget.id, dropTarget.position);
                }
                setDraggingId(null);
                setDropTarget(null);
              }}
              className={`group relative flex items-center gap-1.5 rounded-lg border px-2 py-2 transition-colors ${
                selected
                  ? "border-brand/50 bg-brand-soft/40"
                  : "border-line bg-surface-sunken hover:border-line-strong"
              } ${draggingId === preset.id ? "opacity-50" : ""}`}
            >
              {dropHere && (
                <div
                  aria-hidden="true"
                  className={`pointer-events-none absolute inset-x-2 h-0.5 rounded-full bg-brand ${
                    dropTarget?.position === "before" ? "-top-px" : "-bottom-px"
                  }`}
                />
              )}
              <button
                type="button"
                draggable={canDrag}
                aria-label={`Reorder ${preset.label}`}
                title={isFiltered ? "Clear the filter to reorder" : "Drag to reorder · ↑/↓"}
                disabled={!canDrag}
                onDragStart={(event) => {
                  if (!canDrag) {
                    event.preventDefault();
                    return;
                  }
                  setDraggingId(preset.id);
                  event.dataTransfer.effectAllowed = "move";
                  event.dataTransfer.setData("text/plain", preset.id);
                }}
                onDragEnd={() => {
                  setDraggingId(null);
                  setDropTarget(null);
                }}
                onKeyDown={(event) => {
                  if (event.key === "ArrowUp") {
                    event.preventDefault();
                    moveBy(preset.id, -1);
                  } else if (event.key === "ArrowDown") {
                    event.preventDefault();
                    moveBy(preset.id, 1);
                  }
                }}
                className="cursor-grab rounded p-1 text-ink-subtle transition hover:bg-surface hover:text-ink active:cursor-grabbing disabled:cursor-not-allowed disabled:opacity-30"
              >
                <GripVertical size={14} />
              </button>
              <input
                type="checkbox"
                aria-label={`Select ${preset.label}`}
                checked={selected}
                onChange={() => toggleSelected(preset.id)}
                className="accent-brand"
              />
              <button
                type="button"
                onClick={() => setEditor({ mode: "edit", preset })}
                disabled={busy}
                className="min-w-0 flex-1 rounded-md px-1.5 py-0.5 text-left focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-brand"
              >
                <span className="flex flex-wrap items-center gap-1.5">
                  <span className="truncate text-xs font-semibold text-ink-strong">{preset.label}</span>
                  {preset.is_default && <Badge tone="brand">project default</Badge>}
                  {preset.id === state.code_review.model_preset_id && (
                    <Badge tone="done">review default</Badge>
                  )}
                  {preset.status === "compatibility" && (
                    <Badge tone="waiting">compatibility</Badge>
                  )}
                </span>
                <span className="mt-1 flex flex-wrap items-center gap-x-2 gap-y-0.5 font-mono text-[10px] text-ink-muted">
                  <span className="rounded border border-line bg-surface px-1 py-px text-[9px] uppercase tracking-wide">
                    {providerLabel(preset.provider)}
                  </span>
                  <span className="truncate">{preset.model}</span>
                  {preset.reasoning_effort && <span>effort {preset.reasoning_effort}</span>}
                  <span className="truncate opacity-70">{preset.id}</span>
                </span>
                {preset.description && (
                  <span className="mt-0.5 block truncate text-[11px] text-ink-muted">
                    {preset.description}
                  </span>
                )}
              </button>
              <div className="flex shrink-0 items-center gap-0.5 transition-opacity sm:opacity-0 sm:group-hover:opacity-100 sm:group-focus-within:opacity-100">
                <IconButton
                  title="Duplicate"
                  disabled={busy}
                  onClick={() => void handleDuplicate(preset)}
                >
                  <Copy size={13} />
                </IconButton>
                <IconButton
                  title="Edit"
                  disabled={busy}
                  onClick={() => setEditor({ mode: "edit", preset })}
                >
                  <Pencil size={13} />
                </IconButton>
                <IconButton
                  title="Delete"
                  danger
                  disabled={busy}
                  onClick={() => setDeleteTarget(preset)}
                >
                  <Trash2 size={13} />
                </IconButton>
              </div>
            </div>
          );
        })}
      </div>

      {editor && (
        <PresetEditorDialog
          mode={editor.mode}
          initial={editor.preset}
          presets={presets}
          onClose={() => setEditor(null)}
          onChanged={onChanged}
          onRequestDelete={
            editor.mode === "edit" ? (preset) => setDeleteTarget(preset) : undefined
          }
        />
      )}

      {batchDeleteOpen && (
        <ModalShell
          open
          onClose={() => {
            if (!busy) setBatchDeleteOpen(false);
          }}
          dismissible={!busy}
          closeOnScrim={!busy}
          zClassName="z-[70]"
          label="Delete model presets"
          panelClassName="w-[420px] max-w-[92vw] rounded-xl border border-line bg-surface-raised p-5 shadow-modal"
        >
          <div className="font-display text-sm font-semibold text-ink-strong">
            Delete {selectedIds.size} preset{selectedIds.size === 1 ? "" : "s"}?
          </div>
          <p className="mt-2 text-[11px] leading-relaxed text-ink-muted">
            Presets that are the default, the review default, or referenced by a project or
            template are skipped and listed afterwards. This cannot be undone.
          </p>
          <div className="mt-4 flex justify-end gap-2">
            <button
              type="button"
              disabled={busy}
              onClick={() => setBatchDeleteOpen(false)}
              className={secondaryButton}
            >
              Cancel
            </button>
            <button
              type="button"
              disabled={busy}
              onClick={() => void runBatch("delete")}
              className={dangerButton}
            >
              {busy ? "Deleting…" : "Delete selected"}
            </button>
          </div>
        </ModalShell>
      )}

      {deleteTarget && (
        <DeletePresetDialog
          preset={deleteTarget}
          onClose={() => setDeleteTarget(null)}
          onChanged={onChanged}
          onDeleted={() => {
            const deletedId = deleteTarget.id;
            setEditor((current) =>
              current && current.mode === "edit" && current.preset.id === deletedId
                ? null
                : current,
            );
            setDeleteTarget(null);
            setSelectedIds((prev) => {
              if (!prev.has(deletedId)) return prev;
              const next = new Set(prev);
              next.delete(deletedId);
              return next;
            });
            setFeedback({
              tone: "success",
              lines: [`Deleted “${deleteTarget.label}”.`],
            });
          }}
        />
      )}
    </section>
  );
}

function Badge({
  tone,
  children,
}: {
  tone: "brand" | "done" | "waiting";
  children: ReactNode;
}) {
  const tones: Record<typeof tone, string> = {
    brand: "bg-brand-soft text-brand-ink",
    done: "bg-state-done-soft text-state-done",
    waiting: "border border-state-waiting/40 bg-state-waiting-soft text-state-waiting",
  };
  return (
    <span className={`shrink-0 rounded px-1.5 py-0.5 text-[9px] font-medium ${tones[tone]}`}>
      {children}
    </span>
  );
}

function IconButton({
  title,
  danger = false,
  disabled,
  onClick,
  children,
}: {
  title: string;
  danger?: boolean;
  disabled?: boolean;
  onClick: () => void;
  children: ReactNode;
}) {
  return (
    <button
      type="button"
      title={title}
      aria-label={title}
      disabled={disabled}
      onClick={onClick}
      className={`rounded-md p-1.5 text-ink-muted transition hover:bg-surface hover:text-ink disabled:opacity-30 ${
        danger ? "hover:text-state-error" : ""
      }`}
    >
      {children}
    </button>
  );
}

function EditorField({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="flex flex-col gap-1">
      <span className={labelClass}>{label}</span>
      {children}
    </div>
  );
}

function PresetEditorDialog({
  mode,
  initial,
  presets,
  onClose,
  onChanged,
  onRequestDelete,
}: {
  mode: "create" | "edit";
  initial: ModelPreset;
  presets: ModelPreset[];
  onClose: () => void;
  onChanged: (state: GlobalState) => void;
  onRequestDelete?: (preset: ModelPreset) => void;
}) {
  const idPrefix = useId();
  const [draft, setDraft] = useState<ModelPreset>(() => ({ ...initial }));
  const [idTouched, setIdTouched] = useState(mode === "edit");
  const [showAdvanced, setShowAdvanced] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const takenIds = useMemo(
    () =>
      new Set(
        presets
          .filter((preset) => preset.id !== initial.id)
          .map((preset) => preset.id),
      ),
    [presets, initial.id],
  );

  const modelSuggestions = useMemo(() => {
    const seen = new Set<string>();
    const out: string[] = [];
    for (const preset of presets) {
      if (preset.provider !== draft.provider || !preset.model) continue;
      if (seen.has(preset.model)) continue;
      seen.add(preset.model);
      out.push(preset.model);
    }
    return out;
  }, [presets, draft.provider]);

  const trimmedId = draft.id.trim();
  const trimmedLabel = draft.label.trim();
  const trimmedModel = draft.model.trim();
  const idValid = PRESET_ID_PATTERN.test(trimmedId);
  const idTaken = takenIds.has(trimmedId);
  const canSave =
    trimmedLabel.length > 0 && trimmedModel.length > 0 && idValid && !idTaken && !saving;

  const updateLabel = (label: string) => {
    setDraft((prev) => ({
      ...prev,
      label,
      id:
        mode === "create" && !idTouched
          ? uniquePresetId(slugifyLabel(label), takenIds)
          : prev.id,
    }));
  };

  const save = async () => {
    if (!canSave) return;
    setSaving(true);
    setError(null);
    try {
      const payload: ModelPreset = {
        ...draft,
        id: trimmedId,
        label: trimmedLabel,
        model: trimmedModel,
        description: draft.description?.trim() ?? "",
        model_provider: draft.model_provider?.trim() || null,
        service_tier: draft.service_tier?.trim() || null,
        reasoning_effort: draft.reasoning_effort?.trim() || null,
        status: draft.status,
      };
      delete payload.is_default;
      const next =
        mode === "edit"
          ? await replaceModelPreset(payload)
          : await createModelPreset(payload);
      onChanged(next);
      onClose();
    } catch (err) {
      setError(String(err));
    } finally {
      setSaving(false);
    }
  };

  return (
    <ModalShell
      open
      onClose={() => {
        if (!saving) onClose();
      }}
      dismissible={!saving}
      closeOnScrim={!saving}
      zClassName="z-[60]"
      label={mode === "edit" ? "Edit model preset" : "New model preset"}
      panelClassName="w-[560px] max-w-[94vw] rounded-xl border border-line bg-surface-raised shadow-modal"
    >
      <div className="flex items-center justify-between border-b border-line px-5 py-3.5">
        <div className="font-display text-sm font-semibold text-ink-strong">
          {mode === "edit" ? "Edit preset" : "New preset"}
        </div>
        <button
          type="button"
          onClick={onClose}
          aria-label="Close"
          className="rounded p-1 text-ink-muted hover:bg-surface-sunken"
        >
          <X size={14} />
        </button>
      </div>
      <div className="max-h-[75vh] space-y-4 overflow-y-auto p-5">
        {error && (
          <div className="rounded-md border border-state-error/30 bg-state-error-soft px-3 py-2 text-[11px] text-state-error">
            {error}
          </div>
        )}
        <EditorField label="Name">
          <input
            autoFocus
            value={draft.label}
            onChange={(event) => updateLabel(event.target.value)}
            className={inputClass}
            placeholder="My model (High)"
          />
        </EditorField>
        <EditorField label="Provider">
          <div className="grid grid-cols-4 gap-1 rounded-lg border border-line bg-surface-sunken p-1">
            {PROVIDERS.map((provider) => {
              const active = draft.provider === provider.value;
              return (
                <button
                  key={provider.value}
                  type="button"
                  aria-pressed={active}
                  onClick={() => setDraft({ ...draft, provider: provider.value })}
                  className={`rounded-md px-2 py-1.5 text-xs font-medium transition ${
                    active
                      ? "bg-surface-raised text-ink-strong shadow-card"
                      : "text-ink-muted hover:text-ink"
                  }`}
                >
                  {provider.label}
                </button>
              );
            })}
          </div>
        </EditorField>
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <EditorField label="Model">
            <input
              list={`${idPrefix}-models`}
              value={draft.model}
              onChange={(event) => setDraft({ ...draft, model: event.target.value })}
              className={inputClass}
              placeholder="claude-opus-4-8[1m]"
            />
            <datalist id={`${idPrefix}-models`}>
              {modelSuggestions.map((model) => (
                <option key={model} value={model} />
              ))}
            </datalist>
          </EditorField>
          <EditorField label="Reasoning effort">
            <input
              list={`${idPrefix}-effort`}
              value={draft.reasoning_effort ?? ""}
              onChange={(event) =>
                setDraft({ ...draft, reasoning_effort: event.target.value || null })
              }
              className={inputClass}
              placeholder="default"
            />
            <datalist id={`${idPrefix}-effort`}>
              {EFFORT_SUGGESTIONS.map((effort) => (
                <option key={effort} value={effort} />
              ))}
            </datalist>
          </EditorField>
        </div>
        <EditorField label="Status">
          <div className="grid grid-cols-2 gap-1 rounded-lg border border-line bg-surface-sunken p-1">
            {(["active", "compatibility"] as const).map((status) => {
              const active = draft.status === status;
              return (
                <button
                  key={status}
                  type="button"
                  aria-pressed={active}
                  onClick={() => setDraft({ ...draft, status })}
                  className={`rounded-md px-2 py-1.5 text-xs font-medium capitalize transition ${
                    active
                      ? "bg-surface-raised text-ink-strong shadow-card"
                      : "text-ink-muted hover:text-ink"
                  }`}
                >
                  {status}
                </button>
              );
            })}
          </div>
          <span className="text-[10px] text-ink-subtle">
            Compatibility presets stay resolvable for old data but are hidden from pickers.
          </span>
        </EditorField>

        <div>
          <button
            type="button"
            onClick={() => setShowAdvanced((value) => !value)}
            aria-expanded={showAdvanced}
            className="flex items-center gap-1 text-[11px] font-medium text-ink-muted transition hover:text-ink"
          >
            <ChevronDown
              size={13}
              className={`transition-transform ${showAdvanced ? "rotate-180" : ""}`}
            />
            Advanced
          </button>
          <Collapse open={showAdvanced}>
            <div className="mt-2 grid grid-cols-1 gap-3 rounded-lg border border-line bg-surface-sunken/60 p-3 sm:grid-cols-2">
              <EditorField label="ID">
                <input
                  value={draft.id}
                  disabled={mode === "edit"}
                  onChange={(event) => {
                    setIdTouched(true);
                    setDraft({ ...draft, id: event.target.value });
                  }}
                  className={`${inputClass} font-mono`}
                  placeholder="my-model-high"
                />
                {idTaken && (
                  <span className="text-[10px] text-state-error">
                    This ID is already used by another preset.
                  </span>
                )}
                {!idTaken && !idValid && (
                  <span className="text-[10px] text-state-error">
                    Lowercase letters, digits, “.”, “_” or “-” — must start with a letter or digit.
                  </span>
                )}
                {mode === "edit" && (
                  <span className="text-[10px] text-ink-subtle">
                    The ID is the stable reference used by projects, nodes and templates.
                  </span>
                )}
                {mode === "create" && (
                  <span className="text-[10px] text-ink-subtle">
                    Derived from the name; edit to override.
                  </span>
                )}
              </EditorField>
              <EditorField label="Model provider">
                <input
                  value={draft.model_provider ?? ""}
                  onChange={(event) =>
                    setDraft({ ...draft, model_provider: event.target.value || null })
                  }
                  className={inputClass}
                  placeholder="default"
                />
              </EditorField>
              <EditorField label="Service tier">
                <input
                  value={draft.service_tier ?? ""}
                  onChange={(event) =>
                    setDraft({ ...draft, service_tier: event.target.value || null })
                  }
                  className={inputClass}
                  placeholder="default"
                />
              </EditorField>
              <div className="sm:col-span-2">
                <EditorField label="Description">
                  <textarea
                    value={draft.description ?? ""}
                    onChange={(event) =>
                      setDraft({ ...draft, description: event.target.value })
                    }
                    className={`${inputClass} min-h-16 resize-y`}
                    placeholder="What is this preset for?"
                  />
                </EditorField>
              </div>
            </div>
          </Collapse>
        </div>
      </div>
      <div className="flex items-center justify-between gap-2 border-t border-line px-5 py-3.5">
        <div>
          {mode === "edit" && onRequestDelete && (
            <button
              type="button"
              disabled={saving}
              onClick={() => onRequestDelete(initial)}
              className="rounded-md px-2 py-1.5 text-[11px] text-ink-muted transition hover:bg-state-error-soft hover:text-state-error disabled:opacity-40"
            >
              Delete preset
            </button>
          )}
        </div>
        <div className="flex items-center gap-2">
          <button
            type="button"
            disabled={saving}
            onClick={onClose}
            className={secondaryButton}
          >
            Cancel
          </button>
          <button
            type="button"
            disabled={!canSave}
            onClick={() => void save()}
            className={primaryButton}
          >
            {saving ? "Saving…" : mode === "edit" ? "Save changes" : "Create preset"}
          </button>
        </div>
      </div>
    </ModalShell>
  );
}

function DeletePresetDialog({
  preset,
  onClose,
  onChanged,
  onDeleted,
}: {
  preset: ModelPreset;
  onClose: () => void;
  onChanged: (state: GlobalState) => void;
  onDeleted: () => void;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const confirm = async () => {
    setBusy(true);
    setError(null);
    try {
      await deleteModelPreset(preset.id);
      onChanged(await getGlobalState());
      onDeleted();
    } catch (err) {
      setError(String(err));
      setBusy(false);
    }
  };

  return (
    <ModalShell
      open
      onClose={() => {
        if (!busy) onClose();
      }}
      dismissible={!busy}
      closeOnScrim={!busy}
      zClassName="z-[70]"
      label="Delete model preset"
      panelClassName="w-[420px] max-w-[92vw] rounded-xl border border-line bg-surface-raised p-5 shadow-modal"
    >
      <div className="font-display text-sm font-semibold text-ink-strong">
        Delete “{preset.label}”?
      </div>
      <p className="mt-2 text-[11px] leading-relaxed text-ink-muted">
        This cannot be undone. Presets that are the default, the review default, or referenced
        by a project or template cannot be deleted.
      </p>
      {error && (
        <div className="mt-3 rounded-md border border-state-error/30 bg-state-error-soft px-3 py-2 text-[11px] text-state-error">
          {error}
        </div>
      )}
      <div className="mt-4 flex justify-end gap-2">
        <button
          type="button"
          disabled={busy}
          onClick={onClose}
          className={secondaryButton}
        >
          Cancel
        </button>
        <button
          type="button"
          disabled={busy}
          onClick={() => void confirm()}
          className={dangerButton}
        >
          {busy ? "Deleting…" : "Delete"}
        </button>
      </div>
    </ModalShell>
  );
}
