"use client";

/**
 * The VAD debugger.
 *
 * An engineering instrument, not an analytics dashboard. Everything here
 * exists to answer one question - *why did the detector decide that?* - and
 * the layout follows from it:
 *
 * * **One time axis, many panels.** Energy, the decision signal and the counters
 *   are separate charts because overlaying signals with different units hides
 *   the relationship between them. They share an x-scale and a crosshair, so
 *   reading across is free.
 * * **Thresholds are drawn, not implied.** Every chart that feeds a comparison
 *   shows the value it was compared against. A chart of SNR without
 *   start_ratio on it cannot answer whether the frame passed.
 * * **Zoom refetches.** Narrowing the window asks the server again, and past a
 *   certain width it stops bucketing and returns raw 20ms frames. Zooming in
 *   therefore gains real resolution rather than magnifying an average.
 * * **Clicking is the point.** The charts locate a moment; the inspector
 *   explains it, in the detector's own terms and against the configuration
 *   that was actually in force.
 */

import { useCallback, useMemo, useRef, useState } from "react";
import { AlertTriangle, Maximize2, ZoomOut } from "lucide-react";

import { Badge, Card, CardHeader, Spinner, cx } from "@/components/ui";
import { api } from "@/lib/api";
import { useAsync } from "@/lib/hooks";
import type {
  CallDetail,
  VadIssue,
  VadOverview,
  VadPoint,
  VadSeries,
} from "@/lib/types";

/* ------------------------------------------------------------------ */
/*  Geometry                                                           */
/* ------------------------------------------------------------------ */

/** viewBox width. Panels scale to their container; strokes do not (see
 *  `vector-effect`), so the same numbers work at any rendered size. */
const VW = 1000;
const GUTTER = 56;
const PAD_R = 10;
const PW = VW - GUTTER - PAD_R;

const COL = {
  energy: "var(--series-1)",
  floor: "var(--series-4)",
  snr: "var(--series-3)",
  agent: "var(--series-6)",
  speech: "var(--ok)",
  threshold: "var(--danger)",
  threshold2: "var(--warn)",
  grid: "rgba(255,255,255,0.055)",
  axis: "var(--text-dim)",
} as const;

const STATE_COL: Record<string, string> = {
  quiet: "rgba(255,255,255,0.07)",
  starting: "var(--warn)",
  speaking: "var(--ok)",
  stopping: "var(--info)",
};

const SEVERITY: Record<string, { tone: "info" | "warn" | "danger"; colour: string }> = {
  info: { tone: "info", colour: "var(--info)" },
  warn: { tone: "warn", colour: "var(--warn)" },
  danger: { tone: "danger", colour: "var(--danger)" },
};

type Viewport = { from: number; to: number };

const fmtTime = (ms: number) => {
  const s = ms / 1000;
  if (s < 60) return `${s.toFixed(s < 10 ? 2 : 1)}s`;
  return `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, "0")}`;
};

const fmtEnergy = (v: number) => v.toFixed(v < 0.01 ? 5 : 4);

/* ------------------------------------------------------------------ */
/*  Shared panel shell                                                 */
/* ------------------------------------------------------------------ */

interface PanelProps {
  title: string;
  hint?: string;
  height: number;
  vp: Viewport;
  cursor: number | null;
  onCursor: (t: number | null) => void;
  onZoom: (vp: Viewport) => void;
  onPick: (t: number) => void;
  legend?: Array<{ label: string; colour: string; dash?: boolean }>;
  children: (plot: { h: number }) => React.ReactNode;
}

/**
 * Every panel shares this shell, which owns the interaction.
 *
 * Mouse position maps to time through the element's own bounding box rather
 * than the viewBox, so the mapping stays exact however the SVG is scaled -
 * and a crosshair that is off by a few milliseconds is worse than none, since
 * the whole point is reading four charts at one instant.
 */
function Panel({
  title,
  hint,
  height,
  vp,
  cursor,
  onCursor,
  onZoom,
  onPick,
  legend,
  children,
}: PanelProps) {
  const ref = useRef<SVGSVGElement>(null);
  const [drag, setDrag] = useState<{ from: number; to: number } | null>(null);

  const timeAt = useCallback(
    (clientX: number): number => {
      const el = ref.current;
      if (!el) return vp.from;
      const box = el.getBoundingClientRect();
      const frac = (clientX - box.left) / box.width;
      const plotFrac = (frac * VW - GUTTER) / PW;
      return vp.from + Math.min(1, Math.max(0, plotFrac)) * (vp.to - vp.from);
    },
    [vp],
  );

  const x = (t: number) => GUTTER + ((t - vp.from) / (vp.to - vp.from)) * PW;

  return (
    <div className="select-none">
      <div className="mb-1 flex items-baseline justify-between gap-3">
        <div className="flex items-baseline gap-2">
          <span className="text-xs font-semibold">{title}</span>
          {hint && <span className="text-[11px] text-[var(--text-dim)]">{hint}</span>}
        </div>
        {legend && (
          <div className="flex flex-wrap items-center gap-3">
            {legend.map((l) => (
              <span key={l.label} className="flex items-center gap-1.5 text-[11px] text-[var(--text-muted)]">
                <svg width="14" height="8" aria-hidden>
                  <line
                    x1="0"
                    y1="4"
                    x2="14"
                    y2="4"
                    stroke={l.colour}
                    strokeWidth="2"
                    strokeDasharray={l.dash ? "3 2" : undefined}
                  />
                </svg>
                {l.label}
              </span>
            ))}
          </div>
        )}
      </div>

      <svg
        ref={ref}
        viewBox={`0 0 ${VW} ${height}`}
        className="w-full cursor-crosshair rounded-lg border bg-[var(--surface-1)]"
        style={{ height }}
        preserveAspectRatio="none"
        onMouseMove={(e) => {
          const t = timeAt(e.clientX);
          onCursor(t);
          if (drag) setDrag({ ...drag, to: t });
        }}
        onMouseLeave={() => {
          onCursor(null);
          setDrag(null);
        }}
        onMouseDown={(e) => {
          const t = timeAt(e.clientX);
          setDrag({ from: t, to: t });
        }}
        onMouseUp={(e) => {
          const t = timeAt(e.clientX);
          if (drag && Math.abs(t - drag.from) > (vp.to - vp.from) * 0.01) {
            onZoom({ from: Math.min(drag.from, t), to: Math.max(drag.from, t) });
          } else {
            // A click that did not drag is an inspect, not a zoom to nothing.
            onPick(t);
          }
          setDrag(null);
        }}
      >
        {children({ h: height })}

        {drag && Math.abs(drag.to - drag.from) > 1 && (
          <rect
            x={Math.min(x(drag.from), x(drag.to))}
            y={0}
            width={Math.abs(x(drag.to) - x(drag.from))}
            height={height}
            fill="var(--accent)"
            opacity={0.16}
          />
        )}

        {cursor !== null && cursor >= vp.from && cursor <= vp.to && (
          <line
            x1={x(cursor)}
            y1={0}
            x2={x(cursor)}
            y2={height}
            stroke="var(--text)"
            strokeWidth="1"
            strokeDasharray="2 2"
            opacity={0.55}
            vectorEffect="non-scaling-stroke"
            pointerEvents="none"
          />
        )}
      </svg>
    </div>
  );
}

/** Grid, y labels and the zero baseline, shared by the numeric panels. */
function YAxis({ h, max, format }: { h: number; max: number; format: (v: number) => string }) {
  const ticks = [0, 0.25, 0.5, 0.75, 1];
  return (
    <g pointerEvents="none">
      {ticks.map((f) => {
        const y = h - 12 - f * (h - 22);
        return (
          <g key={f}>
            <line
              x1={GUTTER}
              y1={y}
              x2={VW - PAD_R}
              y2={y}
              stroke={COL.grid}
              vectorEffect="non-scaling-stroke"
            />
            <text x={GUTTER - 6} y={y + 3} textAnchor="end" fontSize="9" fill={COL.axis}>
              {format(f * max)}
            </text>
          </g>
        );
      })}
    </g>
  );
}

/* ------------------------------------------------------------------ */
/*  The debugger                                                       */
/* ------------------------------------------------------------------ */

export function VadTimeline({
  callId,
  overview,
  call,
}: {
  callId: string;
  overview: VadOverview;
  call: CallDetail | null;
}) {
  const config = overview.config!;
  const total = (overview.frame_count ?? 0) * (overview.frame_ms ?? 20);

  const [vp, setVp] = useState<Viewport>({ from: 0, to: Math.max(total, 1000) });
  const [cursor, setCursor] = useState<number | null>(null);
  const [picked, setPicked] = useState<VadPoint | null>(null);
  const [picking, setPicking] = useState(false);

  // Refetching on every viewport change is the mechanism, not a side effect:
  // the server picks the resolution, so narrowing the window is what turns
  // buckets back into real 20ms frames.
  const { data: series, loading } = useAsync<VadSeries>(
    () =>
      api.vad.series(callId, {
        from_ms: Math.floor(vp.from),
        to_ms: Math.ceil(vp.to),
        max_points: 1200,
      }),
    [callId, vp.from, vp.to],
  );

  // Memoised because several y-domains derive from it; a fresh array each
  // render would recompute all of them on every mouse move.
  const points = useMemo(() => series?.points ?? [], [series]);
  const x = useCallback((t: number) => GUTTER + ((t - vp.from) / (vp.to - vp.from)) * PW, [vp]);

  /* -- y domains ------------------------------------------------------ */

  const energyMax = useMemo(() => {
    const peak = Math.max(
      config.min_energy * 1.6,
      ...points.map((p) => p.e_max ?? p.e),
      ...points.map((p) => p.nf),
      1e-4,
    );
    return peak * 1.08;
  }, [points, config.min_energy]);

  // Two detectors write this trace, and the `snr` column means something
  // different in each. The energy VAD puts a ratio there - energy over an
  // adaptive floor, unbounded. Silero puts a speech probability, 0..1, and has
  // no noise floor at all. Labelling both "SNR ×" would put a number on screen
  // that does not mean what it says, which is the one thing a debugger may
  // never do. `algorithm` is recorded on every trace precisely so this is
  // answerable.
  const neural = config.algorithm === "silero-onnx";
  const signalLabel = neural ? "Speech probability" : "SNR";
  const fmtSignal = (v: number) => (neural ? v.toFixed(2) : `${v.toFixed(1)}×`);

  // SNR spikes toward the ceiling whenever the floor collapses on a silent
  // line. Clipping at a multiple of the start ratio keeps the thresholds -
  // the only part anyone reads - from being squashed into the bottom pixel.
  // A probability needs none of that: it is already bounded at 1.
  const snrMax = useMemo(() => {
    if (neural) return 1;
    const observed = Math.max(...points.map((p) => p.snr_max ?? p.snr), config.start_ratio);
    return Math.min(observed * 1.1, config.start_ratio * 5);
  }, [points, config.start_ratio, neural]);

  const runMax = Math.max(config.onset_frames, config.hangover_frames) * 1.25;

  /* -- cursor readout -------------------------------------------------- */

  const at = useMemo(() => {
    if (cursor === null || !points.length) return null;
    let best = points[0];
    let bestD = Infinity;
    for (const p of points) {
      const d = Math.abs(p.t - cursor);
      if (d < bestD) {
        bestD = d;
        best = p;
      }
    }
    return best;
  }, [cursor, points]);

  /* -- interactions ---------------------------------------------------- */

  const pick = useCallback(
    (t: number) => {
      setPicking(true);
      // Always full resolution, whatever the chart is showing - the inspector
      // must explain a real frame, never a bucket average.
      api.vad
        .frames(callId, Math.max(0, t - 120), t + 120)
        .then(({ frames }) => {
          if (!frames.length) return;
          let best = frames[0];
          for (const f of frames) {
            if (Math.abs(f.t - t) < Math.abs(best.t - t)) best = f;
          }
          setPicked(best);
        })
        .catch(() => {})
        .finally(() => setPicking(false));
    },
    [callId],
  );

  const zoomOut = () => {
    const span = (vp.to - vp.from) * 1.6;
    const mid = (vp.from + vp.to) / 2;
    setVp({ from: Math.max(0, mid - span / 2), to: Math.min(total, mid + span / 2) });
  };
  const reset = () => setVp({ from: 0, to: Math.max(total, 1000) });

  const jumpTo = (issue: VadIssue) => {
    const pad = Math.max(400, (issue.end_ms - issue.start_ms) * 0.6);
    setVp({ from: Math.max(0, issue.start_ms - pad), to: Math.min(total, issue.end_ms + pad) });
  };

  /* -- correlation lanes ------------------------------------------------ */

  // Exact, not approximate: the trace records the wall clock of frame 0, and
  // transcript lines carry epoch timestamps, so the two share an origin.
  const transcript = useMemo(() => {
    const anchor = overview.started_epoch ?? 0;
    if (!anchor || !call?.transcript) return [];
    return call.transcript
      .map((entry) => ({ ...entry, t: (entry.timestamp - anchor) * 1000 }))
      .filter((entry) => entry.t >= -2000 && entry.t <= total + 2000);
  }, [call, overview.started_epoch, total]);

  const shared = {
    vp,
    cursor,
    onCursor: setCursor,
    onZoom: (next: Viewport) => setVp(next),
    onPick: pick,
  };

  const bandFor = (predicate: (p: VadPoint) => boolean) => {
    const spans: Array<[number, number]> = [];
    let open: number | null = null;
    for (const p of points) {
      if (predicate(p) && open === null) open = p.t;
      else if (!predicate(p) && open !== null) {
        spans.push([open, p.t]);
        open = null;
      }
    }
    if (open !== null) spans.push([open, vp.to]);
    return spans;
  };

  return (
    <div className="space-y-4">
      {/* -- toolbar ---------------------------------------------------- */}
      <div className="flex flex-wrap items-center justify-between gap-3 rounded-lg border bg-[var(--surface-1)] px-3 py-2">
        <div className="flex flex-wrap items-center gap-2 text-xs">
          <button
            onClick={reset}
            className="inline-flex items-center gap-1.5 rounded-md border px-2 py-1 hover:bg-[var(--surface-2)]"
          >
            <Maximize2 className="h-3 w-3" /> Whole call
          </button>
          <button
            onClick={zoomOut}
            className="inline-flex items-center gap-1.5 rounded-md border px-2 py-1 hover:bg-[var(--surface-2)]"
          >
            <ZoomOut className="h-3 w-3" /> Zoom out
          </button>
          <span className="text-[var(--text-dim)]">
            {fmtTime(vp.from)} – {fmtTime(vp.to)}
          </span>
          <Badge tone={series?.bucketed ? "neutral" : "ok"}>
            {series
              ? series.bucketed
                ? `${series.resolution_ms} ms buckets`
                : "20 ms raw"
              : "…"}
          </Badge>
          {loading && <Spinner />}
        </div>
        <span className="text-[11px] text-[var(--text-dim)]">
          Drag to zoom · click to inspect a frame
        </span>
      </div>

      {overview.dropped_chunks ? (
        <div className="flex items-start gap-2 rounded-lg border border-[var(--warn)]/40 bg-[var(--warn-soft)] px-3 py-2 text-xs">
          <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-[var(--warn)]" />
          <span>
            {overview.dropped_chunks} trace chunk{overview.dropped_chunks === 1 ? "" : "s"} were
            dropped under back-pressure. This timeline has gaps — the lines are drawn across
            them, so treat continuity here as unproven.
          </span>
        </div>
      ) : null}

      <div className="grid gap-4 xl:grid-cols-[minmax(0,1fr)_300px]">
        <div className="min-w-0 space-y-3.5">
          {/* -- lane: who was audible -------------------------------- */}
          <Panel
            title="Speech & playback"
            hint="who was audible"
            height={72}
            legend={[
              { label: "VAD speech", colour: COL.speech },
              { label: "Agent audible", colour: COL.agent },
            ]}
            {...shared}
          >
            {({ h }) => (
              <g>
                <text x={GUTTER - 6} y={22} textAnchor="end" fontSize="9" fill={COL.axis}>
                  user
                </text>
                <text x={GUTTER - 6} y={46} textAnchor="end" fontSize="9" fill={COL.axis}>
                  agent
                </text>
                {bandFor((p) => p.sa).map(([a, b], i) => (
                  <rect key={`s${i}`} x={x(a)} y={12} width={Math.max(1, x(b) - x(a))} height={14} fill={COL.speech} opacity={0.75} rx={2} />
                ))}
                {bandFor((p) => p.ag).map(([a, b], i) => (
                  <rect key={`a${i}`} x={x(a)} y={36} width={Math.max(1, x(b) - x(a))} height={14} fill={COL.agent} opacity={0.75} rx={2} />
                ))}
                {/* Onsets and endings, marked rather than inferred. */}
                {points.filter((p) => p.s1).map((p) => (
                  <line key={`t1${p.t}`} x1={x(p.t)} y1={6} x2={x(p.t)} y2={h - 18} stroke={COL.speech} strokeWidth="1.5" vectorEffect="non-scaling-stroke" />
                ))}
                {points.filter((p) => p.s0).map((p) => (
                  <line key={`t0${p.t}`} x1={x(p.t)} y1={6} x2={x(p.t)} y2={h - 18} stroke={COL.threshold} strokeWidth="1.5" strokeDasharray="3 2" vectorEffect="non-scaling-stroke" />
                ))}
                {transcript.map((entry, i) => (
                  <g key={`tr${i}`}>
                    <circle
                      cx={x(entry.t)}
                      cy={h - 8}
                      r={3}
                      fill={entry.speaker === "user" ? COL.energy : COL.agent}
                    />
                  </g>
                ))}
                <text x={GUTTER - 6} y={h - 5} textAnchor="end" fontSize="9" fill={COL.axis}>
                  stt
                </text>
              </g>
            )}
          </Panel>

          {/* -- energy ------------------------------------------------ */}
          <Panel
            title="Audio energy"
            hint="was the audio loud enough at all?"
            height={130}
            legend={[
              { label: "energy", colour: COL.energy },
              { label: `min_energy ${config.min_energy}`, colour: COL.threshold, dash: true },
            ]}
            {...shared}
          >
            {({ h }) => {
              const y = (v: number) => h - 12 - (Math.min(v, energyMax) / energyMax) * (h - 22);
              return (
                <g>
                  <YAxis h={h} max={energyMax} format={fmtEnergy} />
                  {/* min/max envelope, so a two-frame spike survives bucketing */}
                  {series?.bucketed && (
                    <path
                      d={
                        points.map((p) => `${p === points[0] ? "M" : "L"}${x(p.t)},${y(p.e_max ?? p.e)}`).join("") +
                        points.slice().reverse().map((p) => `L${x(p.t)},${y(p.e_min ?? p.e)}`).join("") +
                        "Z"
                      }
                      fill={COL.energy}
                      opacity={0.18}
                    />
                  )}
                  <path
                    d={points.map((p, i) => `${i ? "L" : "M"}${x(p.t)},${y(p.e)}`).join("")}
                    fill="none"
                    stroke={COL.energy}
                    strokeWidth="1.5"
                    vectorEffect="non-scaling-stroke"
                  />
                  <line
                    x1={GUTTER}
                    y1={y(config.min_energy)}
                    x2={VW - PAD_R}
                    y2={y(config.min_energy)}
                    stroke={COL.threshold}
                    strokeWidth="1.5"
                    strokeDasharray="4 3"
                    vectorEffect="non-scaling-stroke"
                  />
                </g>
              );
            }}
          </Panel>

          {/* -- noise floor ------------------------------------------- */}
          {/* Silero has no ambient-level estimate, so this panel would plot a
              flat zero and invite someone to read meaning into it. */}
          {!neural && (
          <Panel
            title="Noise floor"
            hint="how the adaptive baseline moved"
            height={130}
            legend={[
              { label: "energy", colour: COL.energy },
              { label: "noise floor", colour: COL.floor },
            ]}
            {...shared}
          >
            {({ h }) => {
              const y = (v: number) => h - 12 - (Math.min(v, energyMax) / energyMax) * (h - 22);
              return (
                <g>
                  <YAxis h={h} max={energyMax} format={fmtEnergy} />
                  <path
                    d={points.map((p, i) => `${i ? "L" : "M"}${x(p.t)},${y(p.e)}`).join("")}
                    fill="none"
                    stroke={COL.energy}
                    strokeWidth="1"
                    opacity={0.35}
                    vectorEffect="non-scaling-stroke"
                  />
                  <path
                    d={points.map((p, i) => `${i ? "L" : "M"}${x(p.t)},${y(p.nf)}`).join("")}
                    fill="none"
                    stroke={COL.floor}
                    strokeWidth="2"
                    vectorEffect="non-scaling-stroke"
                  />
                </g>
              );
            }}
          </Panel>
          )}

          {/* -- decision signal ---------------------------------------- */}
          <Panel
            title={`${signalLabel} against the thresholds`}
            hint={
              neural
                ? "what the model thinks — the test that actually decides"
                : "energy ÷ noise floor — the test that actually decides"
            }
            height={140}
            legend={[
              { label: signalLabel, colour: COL.snr },
              { label: `start ${config.start_ratio}`, colour: COL.threshold, dash: true },
              { label: `continue ${config.continue_ratio}`, colour: COL.threshold2, dash: true },
            ]}
            {...shared}
          >
            {({ h }) => {
              const y = (v: number) => h - 12 - (Math.min(v, snrMax) / snrMax) * (h - 22);
              return (
                <g>
                  <YAxis h={h} max={snrMax} format={fmtSignal} />
                  <path
                    d={points.map((p, i) => `${i ? "L" : "M"}${x(p.t)},${y(p.snr)}`).join("")}
                    fill="none"
                    stroke={COL.snr}
                    strokeWidth="1.5"
                    vectorEffect="non-scaling-stroke"
                  />
                  <line x1={GUTTER} y1={y(config.start_ratio)} x2={VW - PAD_R} y2={y(config.start_ratio)} stroke={COL.threshold} strokeWidth="1.5" strokeDasharray="4 3" vectorEffect="non-scaling-stroke" />
                  <line x1={GUTTER} y1={y(config.continue_ratio)} x2={VW - PAD_R} y2={y(config.continue_ratio)} stroke={COL.threshold2} strokeWidth="1.5" strokeDasharray="4 3" vectorEffect="non-scaling-stroke" />
                </g>
              );
            }}
          </Panel>

          {/* -- state -------------------------------------------------- */}
          <Panel
            title="Detector state"
            hint="quiet → starting → speaking → stopping"
            height={54}
            legend={Object.entries(STATE_COL).map(([k, v]) => ({ label: k, colour: v }))}
            {...shared}
          >
            {() => (
              <g>
                {points.map((p, i) => {
                  const next = points[i + 1];
                  const w = Math.max(1, (next ? x(next.t) : VW - PAD_R) - x(p.t));
                  return (
                    <rect
                      key={p.t}
                      x={x(p.t)}
                      y={14}
                      width={w}
                      height={26}
                      fill={STATE_COL[p.st] ?? STATE_COL.quiet}
                      opacity={p.st === "quiet" ? 1 : 0.85}
                    />
                  );
                })}
              </g>
            )}
          </Panel>

          {/* -- onset / hangover -------------------------------------- */}
          <Panel
            title="Onset & hangover progress"
            hint="why speech did or did not start, and why it did or did not end"
            height={120}
            legend={[
              { label: "speech run", colour: COL.speech },
              { label: "silence run", colour: COL.snr },
              { label: `onset ${config.onset_frames}`, colour: COL.threshold, dash: true },
              { label: `hangover ${config.hangover_frames}`, colour: COL.threshold2, dash: true },
            ]}
            {...shared}
          >
            {({ h }) => {
              const y = (v: number) => h - 12 - (Math.min(v, runMax) / runMax) * (h - 22);
              return (
                <g>
                  <YAxis h={h} max={runMax} format={(v) => v.toFixed(0)} />
                  <path d={points.map((p, i) => `${i ? "L" : "M"}${x(p.t)},${y(p.cs)}`).join("")} fill="none" stroke={COL.speech} strokeWidth="1.5" vectorEffect="non-scaling-stroke" />
                  <path d={points.map((p, i) => `${i ? "L" : "M"}${x(p.t)},${y(p.cq)}`).join("")} fill="none" stroke={COL.snr} strokeWidth="1.5" vectorEffect="non-scaling-stroke" />
                  <line x1={GUTTER} y1={y(config.onset_frames)} x2={VW - PAD_R} y2={y(config.onset_frames)} stroke={COL.threshold} strokeWidth="1.5" strokeDasharray="4 3" vectorEffect="non-scaling-stroke" />
                  <line x1={GUTTER} y1={y(config.hangover_frames)} x2={VW - PAD_R} y2={y(config.hangover_frames)} stroke={COL.threshold2} strokeWidth="1.5" strokeDasharray="4 3" vectorEffect="non-scaling-stroke" />
                </g>
              );
            }}
          </Panel>

          {/* -- transcript at the cursor ------------------------------ */}
          {transcript.length > 0 && (
            <Card>
              <CardHeader
                title="Transcript, on the same axis"
                subtitle="Anchored to the trace's own clock, not estimated"
              />
              <div className="max-h-40 space-y-1 overflow-y-auto text-xs">
                {transcript
                  .filter((e) => e.t >= vp.from - 500 && e.t <= vp.to + 500)
                  .map((e, i) => (
                    <div
                      key={i}
                      className={cx(
                        "flex gap-2 rounded px-1.5 py-1",
                        cursor !== null && Math.abs(e.t - cursor) < 400 && "bg-[var(--surface-3)]",
                      )}
                    >
                      <span className="w-14 shrink-0 tabular-nums text-[var(--text-dim)]">
                        {fmtTime(e.t)}
                      </span>
                      <span
                        className={cx(
                          "w-10 shrink-0 font-medium",
                          e.speaker === "user" ? "text-[var(--series-1)]" : "text-[var(--series-6)]",
                        )}
                      >
                        {e.speaker}
                      </span>
                      <span className="min-w-0 text-[var(--text-muted)]">{e.text}</span>
                    </div>
                  ))}
                {transcript.filter((e) => e.t >= vp.from - 500 && e.t <= vp.to + 500).length === 0 && (
                  <p className="px-1.5 py-2 text-[var(--text-dim)]">
                    Nothing was transcribed in this window. If VAD shows speech here, that gap is
                    itself the finding.
                  </p>
                )}
              </div>
            </Card>
          )}
        </div>

        {/* -- right rail ------------------------------------------------ */}
        <div className="space-y-3">
          {/* crosshair readout */}
          <Card>
            <CardHeader
              title={
                at ? `At ${fmtTime(at.t)}` : "Crosshair"
              }
              subtitle={at ? undefined : "Hover any chart"}
            />
            {at ? (
              <dl className="space-y-1 text-xs">
                <Readout label="Energy" value={fmtEnergy(at.e)} colour={COL.energy} />
                <Readout label="Noise floor" value={fmtEnergy(at.nf)} colour={COL.floor} />
                <Readout label={signalLabel} value={fmtSignal(at.snr)} colour={COL.snr} />
                <Readout label="Threshold" value={`${at.r.toFixed(2)}×`} />
                <Readout label="State" value={at.st} />
                <Readout label="Speech run" value={`${at.cs} / ${config.onset_frames}`} />
                <Readout label="Silence run" value={`${at.cq} / ${config.hangover_frames}`} />
                <Readout label="Speech active" value={at.sa ? "yes" : "no"} />
                <Readout label="Agent audible" value={at.ag ? "yes" : "no"} />
                {at.ep_fail !== undefined && (
                  <Readout label="Energy fails" value={`${at.ep_fail}/${at.n}`} />
                )}
                {at.sp_fail !== undefined && (
                  <Readout label={`${signalLabel} fails`} value={`${at.sp_fail}/${at.n}`} />
                )}
              </dl>
            ) : (
              <p className="text-xs text-[var(--text-dim)]">
                Move the pointer over any panel to read every signal at that instant.
              </p>
            )}
          </Card>

          {/* inspector */}
          <Card>
            <CardHeader
              title="Why"
              subtitle={picked ? `Frame at ${fmtTime(picked.t)}` : "Click a chart"}
            />
            {picking ? (
              <Spinner />
            ) : picked ? (
              <Why point={picked} config={config} />
            ) : (
              <p className="text-xs text-[var(--text-dim)]">
                Clicking fetches the raw 20 ms frame at that moment — never a bucket average —
                and shows each test against the value it was compared with.
              </p>
            )}
          </Card>

          {/* issues */}
          <Card>
            <CardHeader
              title={`Investigation candidates · ${overview.issues?.length ?? 0}`}
              subtitle="Patterns worth a look — not proven defects"
            />
            <div className="max-h-72 space-y-1.5 overflow-y-auto">
              {(overview.issues ?? []).map((issue, i) => (
                <button
                  key={i}
                  onClick={() => jumpTo(issue)}
                  className="w-full rounded-md border px-2 py-1.5 text-left text-xs hover:bg-[var(--surface-2)]"
                >
                  <div className="flex items-center gap-1.5">
                    <span
                      className="h-1.5 w-1.5 shrink-0 rounded-full"
                      style={{ background: SEVERITY[issue.severity]?.colour }}
                    />
                    <span className="font-medium">{issue.title}</span>
                    <span className="ml-auto shrink-0 tabular-nums text-[var(--text-dim)]">
                      {fmtTime(issue.start_ms)}
                    </span>
                  </div>
                  <p className="mt-1 leading-relaxed text-[var(--text-muted)]">{issue.detail}</p>
                </button>
              ))}
              {!(overview.issues ?? []).length && (
                <p className="text-xs text-[var(--text-dim)]">
                  Nothing flagged. That is not proof the detector behaved — only that none of the
                  known patterns matched.
                </p>
              )}
            </div>
          </Card>

          {/* config */}
          <Card>
            <CardHeader
              title="Configuration in force"
              subtitle={`${overview.algorithm} · v${overview.config_version}`}
            />
            <dl className="space-y-1 text-xs">
              <Readout label="Sensitivity" value={config.sensitivity.toFixed(2)} />
              <Readout label="Start ratio" value={`${config.start_ratio}×`} />
              <Readout label="Continue ratio" value={`${config.continue_ratio}×`} />
              <Readout label="Min energy" value={String(config.min_energy)} />
              <Readout label="Onset frames" value={String(config.onset_frames)} />
              <Readout label="Hangover" value={`${config.hangover_ms} ms`} />
              <Readout label="Frame" value={`${config.frame_ms} ms`} />
              <Readout label="Noise window" value={`${config.noise_window_frames} frames`} />
              <Readout label="Noise percentile" value={String(config.noise_percentile)} />
            </dl>
            <p className="mt-2 text-[11px] leading-relaxed text-[var(--text-dim)]">
              Recorded off the live detector at call time. Retuning the sensitivity mapping later
              will not rewrite what this call ran with.
            </p>
          </Card>
        </div>
      </div>
    </div>
  );
}

function Readout({ label, value, colour }: { label: string; value: string; colour?: string }) {
  return (
    <div className="flex items-baseline justify-between gap-3">
      <dt className="flex items-center gap-1.5 text-[var(--text-muted)]">
        {colour && <span className="h-1.5 w-1.5 rounded-full" style={{ background: colour }} />}
        {label}
      </dt>
      <dd className="tabular-nums font-medium">{value}</dd>
    </div>
  );
}

/**
 * The decision, spelled out.
 *
 * Each row states the comparison the detector actually made, with both sides
 * of it. "SNR 3.62 >= 3.40 PASS" is the sentence an engineer needs; "speech:
 * true" is the one they already had.
 */
function Why({ point, config }: { point: VadPoint; config: import("@/lib/types").VadConfig }) {
  const energyPass = point.ep ?? point.e >= config.min_energy;
  const snrPass = point.sp ?? point.snr >= point.r;
  const onsetPass = point.cs >= config.onset_frames;

  const verdict = point.s1
    ? "SPEECH STARTED"
    : point.s0
      ? "SPEECH ENDED"
      : point.sa
        ? "SPEECH CONTINUING"
        : "NO SPEECH";

  return (
    <div className="space-y-2.5 text-xs">
      <div className="rounded-md bg-[var(--surface-2)] px-2 py-1.5">
        <span className="font-semibold">{verdict}</span>
        <span className="ml-2 text-[var(--text-dim)]">state {point.st}</span>
      </div>

      <Test
        label="Energy"
        lhs={fmtEnergy(point.e)}
        op="≥"
        rhs={String(config.min_energy)}
        pass={energyPass}
      />
      <Test
        label="SNR"
        lhs={`${point.snr.toFixed(2)}×`}
        op="≥"
        rhs={`${point.r.toFixed(2)}×`}
        pass={snrPass}
        note={point.r === config.continue_ratio ? "continue (already in speech)" : "start"}
      />
      <Test
        label="Speech run"
        lhs={String(point.cs)}
        op="≥"
        rhs={String(config.onset_frames)}
        pass={onsetPass}
      />
      <Test
        label="Silence run"
        lhs={String(point.cq)}
        op="≥"
        rhs={String(config.hangover_frames)}
        pass={point.cq >= config.hangover_frames}
        note="closes the turn when met"
      />

      {energyPass && !snrPass && (
        <p className="rounded-md bg-[var(--warn-soft)] px-2 py-1.5 leading-relaxed text-[var(--warn)]">
          Loud enough, but not above the floor. The noise floor had risen to{" "}
          {fmtEnergy(point.nf)} — background noise, not a quiet caller.
        </p>
      )}
      {point.ag && point.sa && (
        <p className="rounded-md bg-[var(--danger-soft)] px-2 py-1.5 leading-relaxed text-[var(--danger)]">
          The agent was audible on this frame. Check the transcript above: speech here with no
          caller words is a candidate for playback leaking into the microphone.
        </p>
      )}
    </div>
  );
}

function Test({
  label,
  lhs,
  op,
  rhs,
  pass,
  note,
}: {
  label: string;
  lhs: string;
  op: string;
  rhs: string;
  pass: boolean;
  note?: string;
}) {
  return (
    <div className="flex items-baseline justify-between gap-2">
      <div className="min-w-0">
        <span className="text-[var(--text-muted)]">{label}</span>
        <div className="tabular-nums">
          {lhs} <span className="text-[var(--text-dim)]">{op}</span> {rhs}
        </div>
        {note && <div className="text-[10px] text-[var(--text-dim)]">{note}</div>}
      </div>
      <span
        className={cx(
          "shrink-0 rounded px-1.5 py-0.5 text-[10px] font-bold",
          pass
            ? "bg-[var(--ok-soft)] text-[var(--ok)]"
            : "bg-[var(--danger-soft)] text-[var(--danger)]",
        )}
      >
        {pass ? "PASS" : "FAIL"}
      </span>
    </div>
  );
}
