"use client";

/**
 * Inline SVG charts.
 *
 * Hand-rolled rather than pulled from a charting library: the whole dashboard
 * needs five chart forms, and a library would add ~150 kB to make them slightly
 * less code. It also lets every mark follow the same spec — 2px strokes, 4px
 * rounded data-ends anchored to the baseline, ≥8px hit targets, recessive
 * axes, and a 2px surface gap between adjacent fills so segments never bleed
 * into each other.
 *
 * The series palette lives in `globals.css` and is CVD-validated; colours are
 * referenced by slot, never invented here. Colour is never the only encoding —
 * every chart carries either a direct label or a legend.
 */

import { useCallback, useState, type ReactNode } from "react";

export const SERIES = [
  "var(--series-1)",
  "var(--series-2)",
  "var(--series-3)",
  "var(--series-4)",
  "var(--series-5)",
  "var(--series-6)",
] as const;

/** Slots 1-3 clear the stricter all-pairs gate — use these when every series
 *  is adjacent to every other (donut segments, scatter). */
export const SERIES_ALL_PAIRS = SERIES.slice(0, 3);

const AXIS = "var(--text-dim)";
const GRID = "rgba(255,255,255,0.05)";

function niceCeiling(value: number): number {
  if (value <= 0) return 1;
  const magnitude = 10 ** Math.floor(Math.log10(value));
  const scaled = value / magnitude;
  const step = scaled <= 1 ? 1 : scaled <= 2 ? 2 : scaled <= 5 ? 5 : 10;
  return step * magnitude;
}

/* ------------------------------------------------------------------ */
/*  Tooltip                                                            */
/* ------------------------------------------------------------------ */

function Tooltip({ left, top, children }: { left: number; top: number; children: ReactNode }) {
  return (
    <div
      className="pointer-events-none absolute z-20 -translate-x-1/2 rounded-lg border
                 bg-[var(--surface-3)] px-2.5 py-1.5 text-xs shadow-xl whitespace-nowrap"
      style={{ left, top }}
    >
      {children}
    </div>
  );
}

/* ------------------------------------------------------------------ */
/*  Line chart (change over time)                                      */
/* ------------------------------------------------------------------ */

export interface LineSeries {
  label: string;
  values: number[];
  /** Index into SERIES. Bound to the entity, so a filter never repaints it. */
  slot?: number;
}

/**
 * The width of an element, kept up to date. Charts are drawn at the size they
 * are shown: scaling a fixed drawing down makes its text unreadable on a phone.
 */
function useWidth(initial: number) {
  const [width, setWidth] = useState(initial);
  const ref = useCallback((element: HTMLDivElement) => {
    const observer = new ResizeObserver(([entry]) => {
      if (entry.contentRect.width > 0) setWidth(entry.contentRect.width);
    });
    observer.observe(element);
    return () => observer.disconnect();
  }, []);
  return [ref, width] as const;
}

/**
 * Evenly spaced ticks whose labels are exact. Quarters of a small maximum round
 * to the same label (0, 0, 1, 1, 1 calls) or to a wrong one.
 */
function niceTicks(max: number, format: (value: number) => string): number[] {
  const exact = (value: number) =>
    Math.abs(Number(format(value).replace(/[^\d.-]/g, "")) - value) < max / 1000;
  const parts = [4, 5, 2].find((n) => exact(max / n) && exact((max / n) * (n - 1))) ?? 1;
  return Array.from({ length: parts + 1 }, (_, i) => (i / parts) * max);
}

/** Room for one x label, and half the widest tooltip. */
const LABEL_W = 52;
const TOOLTIP_HALF = 80;

export function LineChart({
  labels,
  series,
  height = 200,
  format = (v) => String(Math.round(v)),
  yLabel,
}: {
  labels: string[];
  series: LineSeries[];
  height?: number;
  format?: (value: number) => string;
  yLabel?: string;
}) {
  const [hover, setHover] = useState<number | null>(null);

  const [ref, width] = useWidth(640);
  const pad = { top: 12, right: 14, bottom: 24, left: 44 };
  const plotW = width - pad.left - pad.right;
  const plotH = height - pad.top - pad.bottom;

  const max = niceCeiling(Math.max(1, ...series.flatMap((s) => s.values)));
  const count = Math.max(labels.length, 1);
  const x = (i: number) => pad.left + (count === 1 ? plotW / 2 : (i / (count - 1)) * plotW);
  const y = (v: number) => pad.top + plotH - (v / max) * plotH;

  const ticks = niceTicks(max, format);

  if (!labels.length) {
    return <div className="py-10 text-center text-xs text-[var(--text-dim)]">No data yet</div>;
  }

  const labelEvery = Math.ceil(count / Math.max(2, Math.min(8, Math.floor(plotW / LABEL_W))));
  const tooltipX = (i: number) =>
    Math.min(Math.max(x(i), TOOLTIP_HALF), Math.max(width - TOOLTIP_HALF, TOOLTIP_HALF));

  return (
    <div ref={ref} className="relative">
      {/* Legend: always present for 2+ series; a single series is named by the
          card title instead, so no legend box is needed. */}
      {series.length > 1 && (
        <div className="mb-2 flex flex-wrap gap-3">
          {series.map((s, i) => (
            <span key={s.label} className="flex items-center gap-1.5 text-xs text-[var(--text-muted)]">
              <span
                className="h-2 w-2 rounded-full"
                style={{ background: SERIES[(s.slot ?? i) % SERIES.length] }}
              />
              {s.label}
            </span>
          ))}
        </div>
      )}

      <svg
        viewBox={`0 0 ${width} ${height}`}
        className="w-full overflow-visible"
        style={{ height }}
        onMouseLeave={() => setHover(null)}
      >
        {ticks.map((t) => (
          <g key={t}>
            <line x1={pad.left} x2={width - pad.right} y1={y(t)} y2={y(t)} stroke={GRID} strokeWidth={1} />
            <text x={pad.left - 8} y={y(t) + 3.5} textAnchor="end" fontSize={11} fill={AXIS}>
              {format(t)}
            </text>
          </g>
        ))}

        {series.map((s, si) => {
          const colour = SERIES[(s.slot ?? si) % SERIES.length];
          const path = s.values.map((v, i) => `${i === 0 ? "M" : "L"} ${x(i)} ${y(v)}`).join(" ");
          const area = `${path} L ${x(s.values.length - 1)} ${pad.top + plotH} L ${x(0)} ${pad.top + plotH} Z`;

          return (
            <g key={s.label}>
              {series.length === 1 && <path d={area} fill={colour} opacity={0.09} />}
              <path
                d={path}
                fill="none"
                stroke={colour}
                strokeWidth={2}
                strokeLinecap="round"
                strokeLinejoin="round"
              />
              {hover !== null && s.values[hover] !== undefined && (
                <circle
                  cx={x(hover)}
                  cy={y(s.values[hover])}
                  r={4}
                  fill={colour}
                  stroke="var(--surface-1)"
                  strokeWidth={2}
                />
              )}
            </g>
          );
        })}

        {hover !== null && (
          <line
            x1={x(hover)}
            x2={x(hover)}
            y1={pad.top}
            y2={pad.top + plotH}
            stroke="var(--border-strong)"
            strokeWidth={1}
          />
        )}

        {/* Invisible hit bands, wider than the marks so hovering is easy. */}
        {labels.map((_, i) => (
          <rect
            key={i}
            x={x(i) - plotW / count / 2}
            y={pad.top}
            width={plotW / count}
            height={plotH}
            fill="transparent"
            onMouseEnter={() => setHover(i)}
          />
        ))}

        {labels.map((label, i) =>
          // Thin the x labels so they never collide.
          i % labelEvery === 0 ? (
            <text key={i} x={x(i)} y={height - 6} textAnchor="middle" fontSize={11} fill={AXIS}>
              {label}
            </text>
          ) : null,
        )}
      </svg>

      {hover !== null && (
        <Tooltip left={tooltipX(hover)} top={8}>
          <div className="mb-1 font-medium">{labels[hover]}</div>
          {series.map((s, i) => (
            <div key={s.label} className="flex items-center gap-2">
              <span
                className="h-1.5 w-1.5 rounded-full"
                style={{ background: SERIES[(s.slot ?? i) % SERIES.length] }}
              />
              <span className="text-[var(--text-muted)]">{s.label}</span>
              <span className="ml-auto font-mono tabular-nums">{format(s.values[hover] ?? 0)}</span>
            </div>
          ))}
        </Tooltip>
      )}
      {yLabel && <p className="mt-1 text-xs text-[var(--text-dim)]">{yLabel}</p>}
    </div>
  );
}

/* ------------------------------------------------------------------ */
/*  Horizontal bars (magnitude across categories)                      */
/* ------------------------------------------------------------------ */

export function BarList({
  items,
  format = (v) => String(v),
  slot = 0,
  showBarLabels = true,
}: {
  items: Array<{ label: string; value: number; tone?: string; sub?: string }>;
  format?: (value: number) => string;
  slot?: number;
  showBarLabels?: boolean;
}) {
  if (!items.length) {
    return <div className="py-8 text-center text-xs text-[var(--text-dim)]">No data yet</div>;
  }

  const max = Math.max(...items.map((i) => i.value), 1);

  return (
    <div className="space-y-2.5">
      {items.map((item) => (
        <div key={item.label} className="group">
          <div className="mb-1 flex items-baseline justify-between gap-3 text-xs">
            <span className="truncate text-[var(--text-muted)]">{item.label}</span>
            <span className="shrink-0 font-mono tabular-nums text-[var(--text)]">
              {format(item.value)}
              {item.sub && <span className="ml-1.5 text-[var(--text-dim)]">{item.sub}</span>}
            </span>
          </div>
          {showBarLabels && (
            <div className="h-1.5 w-full overflow-hidden rounded-full bg-[var(--surface-3)]">
              <div
                className="h-full rounded-full transition-all duration-500"
                style={{
                  width: `${Math.max(2, (item.value / max) * 100)}%`,
                  background: item.tone ?? SERIES[slot % SERIES.length],
                }}
              />
            </div>
          )}
        </div>
      ))}
    </div>
  );
}

/* ------------------------------------------------------------------ */
/*  Stacked proportion bar (parts of one whole)                        */
/* ------------------------------------------------------------------ */

export function StackedBar({
  segments,
  height = 10,
}: {
  segments: Array<{ label: string; value: number; colour: string }>;
  height?: number;
}) {
  const total = segments.reduce((sum, s) => sum + s.value, 0);
  if (!total) {
    return <div className="py-6 text-center text-xs text-[var(--text-dim)]">No data yet</div>;
  }

  return (
    <div className="space-y-3">
      {/* gap-0.5 gives the 2px surface separator between adjacent fills. */}
      <div className="flex gap-0.5 overflow-hidden rounded-full" style={{ height }}>
        {segments
          .filter((s) => s.value > 0)
          .map((s) => (
            <div
              key={s.label}
              title={`${s.label}: ${s.value}`}
              style={{ width: `${(s.value / total) * 100}%`, background: s.colour }}
              className="first:rounded-l-full last:rounded-r-full transition-all"
            />
          ))}
      </div>
      <div className="flex flex-wrap gap-x-4 gap-y-1.5">
        {segments.map((s) => (
          <span key={s.label} className="flex items-center gap-1.5 text-xs">
            <span className="h-2 w-2 rounded-full" style={{ background: s.colour }} />
            <span className="text-[var(--text-muted)]">{s.label}</span>
            <span className="font-mono tabular-nums text-[var(--text-dim)]">
              {Math.round((s.value / total) * 100)}%
            </span>
          </span>
        ))}
      </div>
    </div>
  );
}

/* ------------------------------------------------------------------ */
/*  Sparkline (trend shape only, no axes)                              */
/* ------------------------------------------------------------------ */

export function Sparkline({
  values,
  colour = "var(--series-1)",
  height = 32,
}: {
  values: number[];
  colour?: string;
  height?: number;
}) {
  if (values.length < 2) return <div style={{ height }} />;

  const width = 120;
  const max = Math.max(...values, 1);
  const min = Math.min(...values, 0);
  const range = max - min || 1;

  const point = (v: number, i: number) => [
    (i / (values.length - 1)) * width,
    height - ((v - min) / range) * (height - 4) - 2,
  ];

  const path = values.map((v, i) => `${i === 0 ? "M" : "L"} ${point(v, i).join(" ")}`).join(" ");
  const [lastX, lastY] = point(values[values.length - 1], values.length - 1);

  return (
    <svg viewBox={`0 0 ${width} ${height}`} className="w-full" style={{ height }} preserveAspectRatio="none">
      <path d={`${path} L ${width} ${height} L 0 ${height} Z`} fill={colour} opacity={0.1} />
      <path d={path} fill="none" stroke={colour} strokeWidth={2} strokeLinecap="round" vectorEffect="non-scaling-stroke" />
      <circle cx={lastX} cy={lastY} r={2.5} fill={colour} />
    </svg>
  );
}

/* ------------------------------------------------------------------ */
/*  Stat tile (a single headline number is not a chart)                */
/* ------------------------------------------------------------------ */

export function StatTile({
  label,
  value,
  sub,
  trend,
  spark,
  icon,
  tone,
}: {
  label: string;
  value: string;
  sub?: string;
  trend?: { value: number; label?: string };
  spark?: number[];
  icon?: ReactNode;
  tone?: string;
}) {
  return (
    <div className="rounded-xl border bg-[var(--surface-1)] p-4">
      <div className="flex items-start justify-between gap-2">
        <span className="text-xs font-medium text-[var(--text-muted)]">{label}</span>
        {icon && <span className="text-[var(--text-dim)]">{icon}</span>}
      </div>

      <div className="mt-2 flex items-baseline gap-2">
        <span
          className="text-2xl font-semibold tracking-tight tabular-nums"
          style={tone ? { color: tone } : undefined}
        >
          {value}
        </span>
        {trend !== undefined && (
          <span
            className="text-xs font-medium tabular-nums"
            style={{ color: trend.value >= 0 ? "var(--ok)" : "var(--danger)" }}
          >
            {trend.value >= 0 ? "▲" : "▼"} {Math.abs(trend.value).toFixed(1)}%
          </span>
        )}
      </div>

      {sub && <p className="mt-1 text-xs text-[var(--text-dim)]">{sub}</p>}
      {spark && spark.length > 1 && (
        <div className="mt-2">
          <Sparkline values={spark} colour={tone ?? "var(--series-1)"} height={26} />
        </div>
      )}
    </div>
  );
}

/* ------------------------------------------------------------------ */
/*  Latency stage bars (p50 vs p95 on one scale)                       */
/* ------------------------------------------------------------------ */

export function LatencyStages({
  stages,
}: {
  stages: Array<{ label: string; avg: number; p50: number; p95: number; hint?: string }>;
}) {
  const max = Math.max(...stages.map((s) => s.p95), 1);

  return (
    <div className="space-y-4">
      <div className="flex gap-4 text-xs text-[var(--text-muted)]">
        <span className="flex items-center gap-1.5">
          <span className="h-2 w-2 rounded-full" style={{ background: SERIES[0] }} />
          p50 (typical)
        </span>
        <span className="flex items-center gap-1.5">
          <span className="h-2 w-2 rounded-full" style={{ background: SERIES[1] }} />
          p95 (worst case)
        </span>
      </div>

      {stages.map((stage) => (
        <div key={stage.label}>
          <div className="mb-1.5 flex items-baseline justify-between gap-3">
            <span className="text-xs text-[var(--text-muted)]">{stage.label}</span>
            <span className="font-mono text-xs tabular-nums">
              {Math.round(stage.p50)}
              <span className="text-[var(--text-dim)]"> / {Math.round(stage.p95)} ms</span>
            </span>
          </div>
          {/* Two thin bars on one shared scale, not a dual axis. */}
          <div className="space-y-1">
            <div className="h-1.5 w-full overflow-hidden rounded-full bg-[var(--surface-3)]">
              <div
                className="h-full rounded-full"
                style={{ width: `${Math.max(1, (stage.p50 / max) * 100)}%`, background: SERIES[0] }}
              />
            </div>
            <div className="h-1.5 w-full overflow-hidden rounded-full bg-[var(--surface-3)]">
              <div
                className="h-full rounded-full"
                style={{ width: `${Math.max(1, (stage.p95 / max) * 100)}%`, background: SERIES[1] }}
              />
            </div>
          </div>
          {stage.hint && <p className="mt-1 text-xs text-[var(--text-dim)]">{stage.hint}</p>}
        </div>
      ))}
    </div>
  );
}
