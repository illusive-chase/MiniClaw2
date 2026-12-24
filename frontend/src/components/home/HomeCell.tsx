import { useLayoutEffect, useRef, type KeyboardEvent, type MouseEvent, type PointerEvent } from "react";
import { Archive, CloudOff } from "lucide-react";

import type { HomeFolder, SessionInfo } from "../../types";
import { glyphDef, hueTextClass } from "../../projectIcons";
import { BLOCK_TILE } from "../../homeLayout";
import { prefersReducedMotion } from "../../motion";
import { ProjectGlyph } from "../ProjectGlyph";

export type CellCtx = "root" | "folder" | "archive" | "search";
/** `cancel` retracts a ring released early; `selected` is the sidebar subject. */
export type RingPhase = "idle" | "pressing" | "armed" | "cancel" | "selected";

export type TileFace =
  | { kind: "project"; session: SessionInfo }
  | { kind: "folder"; folder: HomeFolder; members: SessionInfo[] }
  | { kind: "archive"; count: number };

export type CornerMark =
  | { kind: "waiting"; count: number }
  | { kind: "error" }
  | { kind: "unbound" }
  /** Unpushed project work older than the host's threshold. */
  | { kind: "unsynced" }
  | null;

/* Tile geometry per face size. `block` is a folder's 2×2 slot: its tile spans
 * the four 64px tiles it replaces, gaps included (see `BLOCK_TILE`), and keeps
 * the single tile's corner radius so the two read as the same family. */
export type FaceSize = "tile" | "sidebar" | "block";
const TILE_DIMS: Record<FaceSize, { width: number; height: number; radius: number }> = {
  tile: { width: 64, height: 64, radius: 17 },
  sidebar: { width: 88, height: 88, radius: 23 },
  block: { width: BLOCK_TILE.width, height: BLOCK_TILE.height, radius: 17 },
};

const RING_OUT = 6;
const RING_STROKE = 2.5;

/* A rounded rectangle RING_OUT px outside the tile, stroked from 12 o'clock
 * clockwise. `pathLength=1` lets the dash math run on 0..1 progress. */
function ringPath(width: number, height: number, radius: number): string {
  const w = width + 2 * RING_OUT;
  const h = height + 2 * RING_OUT;
  const s = RING_STROKE / 2;
  const r = radius + RING_OUT - s;
  const arc = `A${r} ${r} 0 0 1`;
  return `M${w / 2} ${s}H${w - s - r}${arc} ${w - s} ${s + r}V${h - s - r}${arc} ${w - s - r} ${h - s}`
    + `H${s + r}${arc} ${s} ${h - s - r}V${s + r}${arc} ${s + r} ${s}Z`;
}

const EASE_IN = "cubic-bezier(0.4, 0, 1, 1)";
const EASE_OUT = "cubic-bezier(0.22, 1, 0.36, 1)";
const EASE_SPRING = "cubic-bezier(0.34, 1.36, 0.64, 1)";

/**
 * The long-press progress ring, which stays on as the selection ring.
 *
 * Progress is driven through the Web Animations API rather than a CSS class
 * so an early release can retract from wherever the fill had reached instead
 * of jumping to empty, and an armed ring can become the selection ring
 * without being redrawn.
 */
export function PressRing({
  phase,
  holdMs,
  size = "tile",
}: {
  phase: RingPhase;
  holdMs: number;
  size?: FaceSize;
}) {
  const svgRef = useRef<SVGSVGElement | null>(null);
  const pathRef = useRef<SVGPathElement | null>(null);
  const fill = useRef<Animation | null>(null);
  const previous = useRef<RingPhase>("idle");

  useLayoutEffect(() => {
    const path = pathRef.current;
    const svg = svgRef.current;
    const from = previous.current;
    previous.current = phase;
    if (!path || !svg) return;
    const reduced = prefersReducedMotion();
    const progress = () => {
      const value = parseFloat(getComputedStyle(path).strokeDashoffset);
      return Number.isFinite(value) ? value : 1;
    };
    if (phase === "pressing") {
      fill.current?.cancel();
      fill.current = path.animate(
        [{ strokeDashoffset: 1 }, { strokeDashoffset: 0 }],
        { duration: holdMs, easing: "linear", fill: "forwards" },
      );
    } else if (phase === "armed") {
      fill.current?.cancel();
      fill.current = path.animate([{ strokeDashoffset: 0 }], { duration: 1, fill: "forwards" });
      if (!reduced) {
        svg.animate(
          [{ transform: "scale(1)" }, { transform: "scale(1.07)", offset: 0.4 }, { transform: "scale(1)" }],
          { duration: 320, easing: EASE_SPRING },
        );
      }
    } else if (phase === "cancel") {
      const reached = progress();
      fill.current?.cancel();
      fill.current = path.animate(
        [
          { strokeDashoffset: reached, opacity: 1 },
          { strokeDashoffset: Math.min(1, reached + 0.2), opacity: 0 },
        ],
        { duration: 140, easing: EASE_IN, fill: "forwards" },
      );
    } else if (phase === "selected") {
      const keep = from === "armed" || from === "selected";
      fill.current?.cancel();
      fill.current = path.animate(
        keep
          ? [{ strokeDashoffset: 0, opacity: 1 }]
          : [{ strokeDashoffset: 0, opacity: 0 }, { strokeDashoffset: 0, opacity: 1 }],
        { duration: keep ? 1 : 140, easing: EASE_OUT, fill: "forwards" },
      );
    }
  }, [phase, holdMs]);

  if (phase === "idle") return null;
  const dims = TILE_DIMS[size];
  const width = dims.width + 2 * RING_OUT;
  const height = dims.height + 2 * RING_OUT;
  return (
    <svg
      ref={svgRef}
      className="home-ring"
      viewBox={`0 0 ${width} ${height}`}
      style={{ width, height }}
      aria-hidden="true"
    >
      <path
        ref={pathRef}
        d={ringPath(dims.width, dims.height, dims.radius)}
        pathLength={1}
        strokeDasharray="1"
        strokeDashoffset="1"
      />
    </svg>
  );
}

/* The 3×3 member preview at each face size. `block` is the 64px tile's grid
 * scaled up to the 2×2 slot's 186px square; `sidebar` is
 * the sidebar header's 88px face. Members fill from the top-left either way. */
const FOLDER_GRID: Record<Exclude<FaceSize, "tile">, { mini: number; gap: number; radius: number; glyph: number; stroke: number }> = {
  sidebar: { mini: 19, gap: 6, radius: 5, glyph: 13, stroke: 2.6 },
  block: { mini: 40, gap: 12, radius: 10, glyph: 26, stroke: 2 },
};

function FolderFace({ members, size }: { members: SessionInfo[]; size: FaceSize }) {
  const dims = TILE_DIMS[size];
  const grid = size === "tile" ? null : FOLDER_GRID[size];
  return (
    <span
      aria-hidden="true"
      className="home-tile home-folder-tile flex-none"
      style={{
        width: dims.width,
        height: dims.height,
        borderRadius: dims.radius,
        ...(grid && {
          gridTemplateColumns: `repeat(3, ${grid.mini}px)`,
          gridTemplateRows: `repeat(3, ${grid.mini}px)`,
          gridAutoRows: grid.mini,
          gap: grid.gap,
          padding: 0,
          alignContent: "center",
        }),
      }}
    >
      {members.slice(0, 9).map((session) => {
        const Glyph = glyphDef(session.icon.glyph).icon;
        return (
          <span
            key={session.id}
            className="home-mini"
            style={grid ? { width: grid.mini, height: grid.mini, borderRadius: grid.radius } : undefined}
          >
            <Glyph
              size={grid ? grid.glyph : 10}
              strokeWidth={grid ? grid.stroke : 2.6}
              className={hueTextClass(session.icon.hue)}
            />
          </span>
        );
      })}
    </span>
  );
}

export function TileFaceView({ face, size = "tile" }: { face: TileFace; size?: FaceSize }) {
  if (face.kind === "project") return <ProjectGlyph icon={face.session.icon} size={size === "sidebar" ? 88 : 64} />;
  if (face.kind === "folder") return <FolderFace members={face.members} size={size} />;
  return (
    <span aria-hidden="true" className="home-tile home-system-tile h-16 w-16 flex-none rounded-[17px]">
      <Archive size={26} strokeWidth={1.7} />
    </span>
  );
}

export function CornerBadge({ mark }: { mark: CornerMark }) {
  if (!mark) return null;
  if (mark.kind === "unsynced") {
    return <span className="home-badge home-badge-dot bg-state-error" aria-hidden="true" />;
  }
  if (mark.kind === "unbound") {
    return (
      <span className="home-badge" data-kind="unbound" aria-hidden="true">
        <CloudOff size={12} strokeWidth={2.2} />
      </span>
    );
  }
  return (
    <span
      key={mark.kind === "waiting" ? `w${mark.count}` : "e"}
      className={"home-badge " + (mark.kind === "waiting" ? "bg-state-waiting" : "bg-state-error")}
      aria-hidden="true"
    >
      {mark.kind === "waiting" ? mark.count : "!"}
    </span>
  );
}

export type HomeCellProps = {
  slot: string;
  ctx: CellCtx;
  face: TileFace;
  label: string;
  title: string;
  ariaLabel: string;
  mark: CornerMark;
  running: boolean;
  dimmed: boolean;
  draggable: boolean;
  ring: RingPhase;
  holdMs: number;
  placeholder: boolean;
  mergeTarget: boolean;
  jiggleDelayMs: number;
  /** 2 for a folder on the root grid: a 2×2 block instead of one cell. */
  span?: 1 | 2;
  onPointerDown: (event: PointerEvent<HTMLDivElement>) => void;
  onContextMenu: (event: MouseEvent<HTMLDivElement>) => void;
  onKeyDown: (event: KeyboardEvent<HTMLDivElement>) => void;
};

/**
 * One home-screen slot. Three nested layers, each owning one kind of motion so
 * they never fight over `transform`: the cell glides (FLIP), `.home-pop`
 * plays the arrival, `.home-wobble` jiggles in edit mode and dips under a
 * press.
 */
export function HomeCell({
  slot,
  ctx,
  face,
  label,
  title,
  ariaLabel,
  mark,
  running,
  dimmed,
  draggable,
  ring,
  holdMs,
  placeholder,
  mergeTarget,
  jiggleDelayMs,
  span = 1,
  onPointerDown,
  onContextMenu,
  onKeyDown,
}: HomeCellProps) {
  const press = ring === "pressing" || ring === "armed" ? ring : undefined;
  const size: FaceSize = span === 2 ? "block" : "tile";
  return (
    <div
      data-slot={slot}
      data-ctx={ctx}
      data-draggable={draggable ? "true" : undefined}
      data-unbound={dimmed ? "true" : undefined}
      data-placeholder={placeholder ? "true" : undefined}
      data-merge={mergeTarget ? "true" : undefined}
      data-press={press}
      data-span={span === 2 ? "2" : undefined}
      role="button"
      tabIndex={0}
      aria-label={ariaLabel}
      title={title}
      onPointerDown={onPointerDown}
      onContextMenu={onContextMenu}
      onKeyDown={onKeyDown}
      className={
        "home-cell relative select-none rounded-[14px] outline-none focus-visible:shadow-[0_0_0_2px_rgb(var(--brand)/0.55)] "
        + (span === 2 ? "col-span-2 row-span-2 h-[226px] w-[218px]" : "h-[104px] w-24")
      }
      style={{ ["--jiggle-delay" as string]: `${jiggleDelayMs}ms`, ["--home-hold-ms" as string]: `${holdMs}ms` }}
    >
      <div className="home-pop flex flex-col items-center gap-2 pt-1">
        <div className="home-wobble">
          <PressRing phase={ring} holdMs={holdMs} size={size} />
          <TileFaceView face={face} size={size} />
          <CornerBadge mark={mark} />
        </div>
        <div className={(span === 2 ? "max-w-[194px]" : "max-w-[94px]") + " flex items-center justify-center gap-[5px] text-[12px] leading-4"}>
          {running && (
            <i className="home-run-dot inline-block h-1.5 w-1.5 flex-none rounded-full bg-state-running" aria-hidden="true" />
          )}
          <span
            className={
              "truncate "
              + (dimmed || face.kind === "archive" ? "text-ink-muted" : "text-ink-strong")
            }
          >
            {label}
          </span>
        </div>
      </div>
    </div>
  );
}
