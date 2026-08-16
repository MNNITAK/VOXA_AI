"use client";

/**
 * Call → VAD analysis.
 *
 * Its own route rather than a tab on the call detail page: this pulls a
 * different, much larger dataset, and someone reading a transcript should not
 * pay for a trace they did not ask for.
 */

import Link from "next/link";
import { useParams } from "next/navigation";
import { ArrowLeft, Activity } from "lucide-react";

import { PageHeader } from "@/components/layout/Shell";
import { VadTimeline } from "@/components/vad/VadTimeline";
import { Badge, Card, EmptyState, Skeleton } from "@/components/ui";
import { api } from "@/lib/api";
import { useAsync } from "@/lib/hooks";

const fmtMs = (ms: number | undefined) =>
  ms === undefined ? "—" : ms >= 1000 ? `${(ms / 1000).toFixed(1)}s` : `${Math.round(ms)}ms`;

export default function VadAnalysisPage() {
  const id = String(useParams().id);

  const { data: overview, loading } = useAsync(() => api.vad.overview(id), [id]);
  // The call is only needed for the transcript overlay, so a failure here
  // degrades the correlation lane rather than the whole page.
  const { data: call } = useAsync(() => api.calls.get(id).catch(() => null), [id]);

  if (loading) return <Skeleton className="h-96" />;

  const summary = overview?.summary ?? {};

  return (
    <>
      <PageHeader
        title="VAD analysis"
        description="Every decision the voice detector made on this call, and the values it made them from."
        actions={
          <Link
            href={`/calls/${id}`}
            className="inline-flex items-center gap-1.5 rounded-lg border px-3 py-2 text-sm hover:bg-[var(--surface-2)]"
          >
            <ArrowLeft className="h-3.5 w-3.5" /> Back to call
          </Link>
        }
      />

      {!overview?.available ? (
        <Card>
          <EmptyState
            icon={<Activity className="h-6 w-6" />}
            title="No VAD trace for this call"
            description={
              "Traces are recorded from the moment caller audio arrives. A call that never " +
              "received audio — or one placed before VAD instrumentation was deployed — has " +
              "nothing to show here."
            }
          />
        </Card>
      ) : (
        <div className="space-y-4">
          {/* -- rollup -------------------------------------------------- */}
          <div className="grid gap-3 sm:grid-cols-3 lg:grid-cols-6">
            <Stat label="Duration" value={fmtMs(summary.duration_ms)} />
            <Stat
              label="Speech"
              value={fmtMs(summary.speech_ms)}
              sub={`${((summary.speech_ratio ?? 0) * 100).toFixed(0)}% of call`}
            />
            <Stat label="Segments" value={String(summary.segments ?? 0)} sub={`avg ${fmtMs(summary.avg_segment_ms)}`} />
            <Stat
              label="Noise floor"
              value={(summary.noise_floor_mean ?? 0).toFixed(4)}
              sub={`${(summary.noise_floor_min ?? 0).toFixed(4)} – ${(summary.noise_floor_max ?? 0).toFixed(4)}`}
            />
            <Stat
              label="Loud, low SNR"
              value={String(summary.energy_pass_only_frames ?? 0)}
              sub="frames past energy, under SNR"
            />
            <Stat
              label="Speech over agent"
              value={fmtMs(summary.speech_during_agent_ms)}
              sub={`of ${fmtMs(summary.agent_audible_ms)} playback`}
            />
          </div>

          <div className="flex flex-wrap items-center gap-2 text-xs text-[var(--text-dim)]">
            <Badge>{overview.frame_count?.toLocaleString()} frames</Badge>
            <Badge>{overview.frame_ms} ms each</Badge>
            <Badge tone={overview.issues?.length ? "warn" : "ok"}>
              {overview.issues?.length ?? 0} investigation candidate
              {overview.issues?.length === 1 ? "" : "s"}
            </Badge>
            <span>
              Near threshold for {fmtMs(summary.near_threshold_ms)} — energy within ±25% of the
              minimum, where small changes flip the decision.
            </span>
          </div>

          <VadTimeline callId={id} overview={overview} call={call ?? null} />
        </div>
      )}
    </>
  );
}

function Stat({ label, value, sub }: { label: string; value: string; sub?: string }) {
  return (
    <div className="rounded-lg border bg-[var(--surface-1)] px-3 py-2.5">
      <p className="text-[11px] uppercase tracking-wide text-[var(--text-dim)]">{label}</p>
      <p className="mt-0.5 text-lg font-semibold tabular-nums">{value}</p>
      {sub && <p className="text-[11px] text-[var(--text-dim)]">{sub}</p>}
    </div>
  );
}
