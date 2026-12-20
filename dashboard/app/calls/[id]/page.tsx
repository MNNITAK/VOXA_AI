"use client";

import { Activity, ArrowLeft, RotateCcw } from "lucide-react";
import { useParams } from "next/navigation";

import { BarList, LatencyStages } from "@/components/charts";
import { Transcript } from "@/components/calls/Transcript";
import { WhyBox } from "@/components/calls/Limits";
import { PageHeader } from "@/components/layout/Shell";
import {
  Badge,
  Button,
  ButtonLink,
  Card,
  CardHeader,
  ErrorState,
  SectionTitle,
  Skeleton,
  useToast,
} from "@/components/ui";
import { api } from "@/lib/api";
import {
  clockTime,
  dateTime,
  duration,
  latency,
  latencyTone,
  money,
  outcomeTone,
  sentimentTone,
  statusTone,
  titleCase,
} from "@/lib/format";
import { useAsync } from "@/lib/hooks";

/** Event types worth surfacing in the timeline; the rest are noise here. */
const TIMELINE_EVENTS = new Set([
  "session.started",
  "user.transcript_final",
  "agent.speech_started",
  "user.interrupted",
  "tool.started",
  "tool.completed",
  "tool.failed",
  "provider.failover",
  "provider.error",
  "language.detected",
  "call.silence_timeout",
  "call.transferred",
  "session.ended",
]);

export default function CallDetailPage() {
  const params = useParams<{ id: string }>();
  const toast = useToast();
  const { data: call, loading, error, reload } = useAsync(() => api.calls.get(params.id), [params.id]);

  const retry = async () => {
    try {
      await api.calls.retry(params.id);
      toast("Retry dispatched.", "ok");
      reload();
    } catch (err) {
      toast(err instanceof Error ? err.message : "Retry failed", "danger");
    }
  };

  if (loading && !call) {
    return (
      <div className="space-y-4">
        <Skeleton className="h-16" />
        <div className="grid gap-4 lg:grid-cols-3">
          <Skeleton className="h-96 lg:col-span-2" />
          <Skeleton className="h-96" />
        </div>
      </div>
    );
  }

  if (error || !call) {
    return (
      <Card>
        <ErrorState message={error ?? "Call not found."} onRetry={reload} />
      </Card>
    );
  }

  const metrics = call.metrics ?? {};
  const stages = metrics.turn_detail ?? [];

  // Recompute per-stage averages from the raw turns so the detail view does not
  // depend on the aggregate endpoint.
  const stageAvg = (key: string) => {
    const values = stages
      .map((t) => Number(t[key] ?? 0))
      .filter((v) => v > 0)
      .sort((a, b) => a - b);
    if (!values.length) return { avg: 0, p50: 0, p95: 0 };
    return {
      avg: values.reduce((a, b) => a + b, 0) / values.length,
      p50: values[Math.floor(values.length * 0.5)],
      p95: values[Math.min(values.length - 1, Math.floor(values.length * 0.95))],
    };
  };

  const costs = call.cost_breakdown ?? {};

  return (
    <>
      <PageHeader
        title={call.phone_number ?? "Browser call"}
        description={call.summary ?? "No summary was generated for this call."}
        actions={
          <>
            <Badge tone={statusTone(call.status)}>{titleCase(call.status)}</Badge>
            {["failed", "no_answer", "busy"].includes(call.status) && (
              <Button onClick={retry}>
                <RotateCcw className="h-3.5 w-3.5" /> Retry
              </Button>
            )}
            <ButtonLink href={`/calls/${params.id}/vad`}>
              <Activity className="h-3.5 w-3.5" /> VAD analysis
            </ButtonLink>
            <ButtonLink href="/calls" variant="ghost">
              <ArrowLeft className="h-3.5 w-3.5" /> Back
            </ButtonLink>
          </>
        }
      />

      {call.why && <WhyBox why={call.why} className="mb-4" />}

      {call.error && !call.why && (
        <Card className="mb-4 border-[rgba(248,113,113,0.3)] bg-[var(--danger-soft)]">
          <p className="text-sm text-[var(--danger)]">{call.error}</p>
        </Card>
      )}

      <div className="grid gap-4 lg:grid-cols-3">
        <div className="min-w-0 space-y-4 lg:col-span-2">
          <Card>
            <CardHeader
              title="Transcript"
              subtitle={`${call.transcript?.length ?? 0} turns · ${duration(call.duration_s)}`}
            />
            <Transcript entries={call.transcript ?? []} />
          </Card>

          {stages.length > 0 && (
            <Card>
              <CardHeader
                title="Latency breakdown"
                subtitle="Where the time went between the caller finishing and the agent replying"
              />
              <LatencyStages
                stages={[
                  { label: "Endpoint detection", ...stageAvg("endpoint_ms"), hint: "Deciding the caller had finished" },
                  { label: "LLM first token", ...stageAvg("llm_ttft_ms"), hint: "Model thinking time" },
                  { label: "TTS first byte", ...stageAvg("tts_ttfb_ms"), hint: "Voice synthesis start" },
                  { label: "Total response", ...stageAvg("response_ms"), hint: "What the caller actually experienced" },
                ]}
              />
            </Card>
          )}

          <Card>
            <CardHeader title="Event timeline" subtitle="What the engine did, in order" />
            {!call.events?.length ? (
              <p className="py-6 text-center text-xs text-[var(--text-dim)]">
                No events recorded.
              </p>
            ) : (
              <div className="max-h-96 space-y-1 overflow-y-auto font-mono text-xs">
                {call.events
                  .filter((e) => TIMELINE_EVENTS.has(e.type))
                  .map((event, i) => (
                    <div key={i} className="flex gap-3 py-0.5">
                      <span className="shrink-0 text-[var(--text-dim)]">
                        {clockTime(event.timestamp)}
                      </span>
                      <span
                        className={
                          event.type.startsWith("provider.")
                            ? "shrink-0 text-[var(--warn)]"
                            : event.type === "user.interrupted"
                              ? "shrink-0 text-[var(--info)]"
                              : "shrink-0 text-[var(--text-muted)]"
                        }
                      >
                        {event.type}
                      </span>
                      <span className="truncate text-[var(--text-dim)]">
                        {summariseEvent(event.data)}
                      </span>
                    </div>
                  ))}
              </div>
            )}
          </Card>
        </div>

        <div className="space-y-4">
          <Card>
            <CardHeader title="Summary" />
            <dl className="space-y-2.5 text-sm">
              <Row label="Outcome">
                <Badge tone={outcomeTone(call.outcome)}>{titleCase(call.outcome)}</Badge>
              </Row>
              <Row label="Sentiment">
                <Badge tone={sentimentTone(call.sentiment)}>{titleCase(call.sentiment)}</Badge>
              </Row>
              <Row label="Duration">{duration(call.duration_s)}</Row>
              <Row label="Turns">{call.turns}</Row>
              <Row label="Interruptions">{call.interruptions}</Row>
              <Row label="Language">{call.language ?? "—"}</Row>
              <Row label="Attempt">{call.attempt}</Row>
              <Row label="Started">{dateTime(call.started_at)}</Row>
              <Row label="Ended">{dateTime(call.ended_at)}</Row>
            </dl>
          </Card>

          <Card>
            <CardHeader title="Latency" />
            <dl className="space-y-2.5 text-sm">
              <Row label="Average response">
                <span
                  style={{
                    color:
                      latencyTone(call.avg_latency_ms) === "ok"
                        ? "var(--ok)"
                        : latencyTone(call.avg_latency_ms) === "warn"
                          ? "var(--warn)"
                          : "var(--danger)",
                  }}
                >
                  {latency(call.avg_latency_ms)}
                </span>
              </Row>
              <Row label="p95 response">{latency(metrics.latency?.p95_response_ms ?? 0)}</Row>
              <Row label="LLM first token">{latency(metrics.latency?.avg_llm_ttft_ms ?? 0)}</Row>
              <Row label="TTS first byte">{latency(metrics.latency?.avg_tts_ttfb_ms ?? 0)}</Row>
            </dl>
          </Card>

          <Card>
            <CardHeader title="Cost" subtitle={money(call.cost_total, 4)} />
            <BarList
              format={(v) => money(v, 4)}
              items={Object.entries(costs)
                .filter(([key]) => key !== "total")
                .map(([key, value]) => ({ label: titleCase(key), value: Number(value) }))}
            />
          </Card>

          <Card>
            <CardHeader title="Providers used" />
            <dl className="space-y-2.5 text-sm">
              {Object.entries(call.providers_used ?? {}).map(([modality, provider]) => (
                <Row key={modality} label={modality.toUpperCase()}>
                  {provider || "—"}
                </Row>
              ))}
              {metrics.failovers && Object.keys(metrics.failovers).length > 0 && (
                <div className="border-t pt-2.5">
                  <SectionTitle>Failovers</SectionTitle>
                  {Object.entries(metrics.failovers).map(([modality, count]) => (
                    <Row key={modality} label={modality.toUpperCase()}>
                      <Badge tone="warn">{count} switch{count === 1 ? "" : "es"}</Badge>
                    </Row>
                  ))}
                </div>
              )}
            </dl>
          </Card>

          {Object.keys(call.extracted ?? {}).length > 0 && (
            <Card>
              <CardHeader title="Extracted information" subtitle="Pulled from the conversation" />
              <dl className="space-y-2 text-sm">
                {Object.entries(call.extracted).map(([key, value]) => (
                  <Row key={key} label={titleCase(key)}>
                    <span className="text-right">{String(value)}</span>
                  </Row>
                ))}
              </dl>
            </Card>
          )}

          {Object.keys(call.variables ?? {}).length > 0 && (
            <Card>
              <CardHeader title="Call variables" />
              <dl className="space-y-2 text-sm">
                {Object.entries(call.variables).map(([key, value]) => (
                  <Row key={key} label={key}>
                    {String(value)}
                  </Row>
                ))}
              </dl>
            </Card>
          )}
        </div>
      </div>
    </>
  );
}

function Row({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="flex items-center justify-between gap-3">
      <dt className="text-xs text-[var(--text-muted)]">{label}</dt>
      <dd className="text-right text-sm tabular-nums">{children}</dd>
    </div>
  );
}

function summariseEvent(data: Record<string, unknown>): string {
  if (!data || typeof data !== "object") return "";
  const parts: string[] = [];
  for (const [key, value] of Object.entries(data)) {
    if (value == null || value === "" || typeof value === "object") continue;
    parts.push(`${key}=${String(value).slice(0, 60)}`);
    if (parts.length >= 3) break;
  }
  return parts.join(" ");
}
