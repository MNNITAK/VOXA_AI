"use client";

/** The last week of calling, on the home page once there are calls. */

import {
  Activity,
  ArrowRight,
  Clock,
  DollarSign,
  Gauge,
  PhoneCall,
  Radio,
  TrendingUp,
  Users,
} from "lucide-react";
import Link from "next/link";
import { useTranslations } from "next-intl";
import { useMemo } from "react";

import { BarList, LineChart, StatTile } from "@/components/charts";
import { Badge, ButtonLink, Card, CardHeader, Dot, EmptyState, ErrorState, Skeleton } from "@/components/ui";
import { api } from "@/lib/api";
import {
  compact,
  duration,
  latency,
  latencyTone,
  money,
  percent,
  relativeTime,
  statusTone,
  titleCase,
} from "@/lib/format";
import { useAsync } from "@/lib/hooks";

export function Overview() {
  const t = useTranslations("home");
  const overview = useAsync(() => api.analytics.overview(7), [], { pollMs: 20_000 });
  const series = useAsync(() => api.analytics.timeseries(14), []);
  const recent = useAsync(() => api.calls.list({ limit: 8 }), [], { pollMs: 20_000 });
  const live = useAsync(() => api.monitor.active(), [], { pollMs: 5_000 });
  const breakdown = useAsync(() => api.analytics.breakdown(30), []);

  const data = overview.data;
  const points = useMemo(() => series.data ?? [], [series.data]);

  const spark = (key: "calls" | "cost" | "avg_latency_ms") => points.map((p) => p[key]);

  return (
    <section>
      <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
        <h2 className="text-base font-semibold tracking-tight">{t("overviewTitle")}</h2>
        <div className="flex flex-wrap gap-2">
          <ButtonLink href="/calls?launch=1" size="sm">
            <PhoneCall className="h-3.5 w-3.5" /> Launch a call
          </ButtonLink>
          <ButtonLink href="/agents" size="sm">
            Manage agents
          </ButtonLink>
        </div>
      </div>

      {/* Live calls take the top slot: on a demo this is the thing being
          watched, and it must be impossible to miss. */}
      {live.data && live.data.count > 0 && (
        <Card className="mb-5 border-[rgba(52,211,153,0.28)] bg-[var(--ok-soft)]">
          <div className="flex flex-wrap items-center justify-between gap-4">
            <div className="flex items-center gap-3">
              <Dot tone="ok" pulse />
              <div>
                <p className="text-sm font-medium">
                  {live.data.count} call{live.data.count === 1 ? "" : "s"} in progress
                </p>
                <p className="text-xs text-[var(--text-muted)]">
                  {live.data.calls
                    .slice(0, 3)
                    .map((c) => c.snapshot.agent ?? c.call_id.slice(0, 8))
                    .join(", ")}
                  {live.data.count > 3 && ` +${live.data.count - 3} more`}
                </p>
              </div>
            </div>
            <ButtonLink href="/monitor" variant="success" size="sm">
              <Radio className="h-3.5 w-3.5" /> Open live monitor
            </ButtonLink>
          </div>
        </Card>
      )}

      <div className="mb-5 grid grid-cols-2 gap-3 lg:grid-cols-4">
        {overview.loading && !data ? (
          Array.from({ length: 4 }).map((_, i) => <Skeleton key={i} className="h-28" />)
        ) : !data ? (
          <Card className="col-span-full">
            <ErrorState message={overview.error ?? ""} onRetry={overview.reload} />
          </Card>
        ) : (
          <>
            <StatTile
              label="Calls today"
              value={compact(data?.calls_today ?? 0)}
              sub={`${compact(data?.calls_total ?? 0)} in the last 7 days`}
              icon={<PhoneCall className="h-4 w-4" />}
              spark={spark("calls")}
            />
            <StatTile
              label="Success rate"
              value={percent(data?.success_rate ?? 0, 1)}
              sub={`${percent(data?.connect_rate ?? 0)} of dials connected`}
              icon={<TrendingUp className="h-4 w-4" />}
              tone={(data?.success_rate ?? 0) >= 0.4 ? "var(--ok)" : "var(--warn)"}
            />
            <StatTile
              label="Avg response latency"
              value={latency(data?.avg_latency_ms ?? 0)}
              sub="Caller stops speaking → first audio"
              icon={<Gauge className="h-4 w-4" />}
              tone={
                latencyTone(data?.avg_latency_ms ?? 0) === "ok"
                  ? "var(--ok)"
                  : latencyTone(data?.avg_latency_ms ?? 0) === "warn"
                    ? "var(--warn)"
                    : "var(--danger)"
              }
            />
            <StatTile
              label="Spend (7d)"
              value={money(data?.total_cost ?? 0)}
              sub={`${money(data?.cost_per_call ?? 0, 3)} per call · ${compact(data?.total_minutes ?? 0)} min`}
              icon={<DollarSign className="h-4 w-4" />}
              spark={spark("cost")}
            />
          </>
        )}
      </div>

      <div className="grid gap-4 lg:grid-cols-3">
        <Card className="lg:col-span-2">
          <CardHeader
            title="Call volume"
            subtitle="Daily dials and how many connected, over the last 14 days"
            icon={<Activity className="h-4 w-4" />}
          />
          {series.loading ? (
            <Skeleton className="h-52" />
          ) : (
            <LineChart
              labels={points.map((p) => p.date.slice(5))}
              series={[
                { label: "Dialed", values: points.map((p) => p.calls), slot: 0 },
                { label: "Connected", values: points.map((p) => p.connected), slot: 2 },
              ]}
              height={220}
            />
          )}
        </Card>

        <Card>
          <CardHeader
            title="Response latency"
            subtitle="Daily average, in milliseconds"
            icon={<Gauge className="h-4 w-4" />}
          />
          {series.loading ? (
            <Skeleton className="h-52" />
          ) : (
            <LineChart
              labels={points.map((p) => p.date.slice(5))}
              series={[{ label: "Avg latency", values: points.map((p) => p.avg_latency_ms), slot: 3 }]}
              height={220}
              format={(v) => `${Math.round(v)}`}
              yLabel="Under 800 ms feels conversational; past 1.5 s callers start repeating themselves."
            />
          )}
        </Card>
      </div>

      <div className="mt-4 grid gap-4 lg:grid-cols-3">
        <Card className="lg:col-span-2">
          <CardHeader
            title="Recent calls"
            action={
              <ButtonLink href="/calls" size="sm" variant="ghost">
                View all <ArrowRight className="h-3 w-3" />
              </ButtonLink>
            }
          />
          {recent.loading ? (
            <div className="space-y-2">
              {Array.from({ length: 5 }).map((_, i) => (
                <Skeleton key={i} className="h-11" />
              ))}
            </div>
          ) : !recent.data?.items.length ? (
            <EmptyState
              icon={<PhoneCall className="h-7 w-7" />}
              title="No calls yet"
              description="Talk to an agent in your browser and the call appears here."
            />
          ) : (
            <div className="-mx-2 divide-y">
              {recent.data.items.map((call) => (
                <Link
                  key={call.id}
                  href={`/calls/${call.id}`}
                  className="flex items-center gap-3 rounded-lg px-2 py-2.5 transition-colors hover:bg-[var(--surface-2)]"
                >
                  <Badge tone={statusTone(call.status)}>{titleCase(call.status)}</Badge>
                  <span className="font-mono text-xs text-[var(--text-muted)]">
                    {call.phone_number ?? "Browser call"}
                  </span>
                  <span className="ml-auto flex items-center gap-3 text-xs text-[var(--text-dim)]">
                    <span className="hidden sm:inline">{titleCase(call.outcome)}</span>
                    <span className="tabular-nums">{duration(call.duration_s)}</span>
                    <span className="hidden tabular-nums md:inline">{money(call.cost_total, 3)}</span>
                    <span className="w-16 text-right">{relativeTime(call.created_at)}</span>
                  </span>
                </Link>
              ))}
            </div>
          )}
        </Card>

        <div className="space-y-4">
          <Card>
            <CardHeader title="Outcomes" subtitle="Last 30 days" />
            <BarList
              items={(breakdown.data?.outcomes ?? []).slice(0, 6).map((o) => ({
                label: titleCase(o.outcome),
                value: o.count,
              }))}
            />
          </Card>

          <Card>
            <CardHeader title="Languages" subtitle="Calls by output language" />
            <BarList
              slot={2}
              items={(breakdown.data?.languages ?? []).slice(0, 6).map((l) => ({
                label: l.language,
                value: l.count,
                sub: duration(l.avg_duration_s),
              }))}
            />
          </Card>

          <Card>
            <CardHeader title="Activity" icon={<Users className="h-4 w-4" />} />
            <dl className="space-y-2 text-sm">
              <div className="flex justify-between">
                <dt className="text-[var(--text-muted)]">Active agents</dt>
                <dd className="tabular-nums">{data?.active_agents ?? 0}</dd>
              </div>
              <div className="flex justify-between">
                <dt className="text-[var(--text-muted)]">Conversation turns</dt>
                <dd className="tabular-nums">{compact(data?.total_turns ?? 0)}</dd>
              </div>
              <div className="flex justify-between">
                <dt className="text-[var(--text-muted)]">Barge-ins handled</dt>
                <dd className="tabular-nums">{compact(data?.interruptions ?? 0)}</dd>
              </div>
              <div className="flex justify-between">
                <dt className="flex items-center gap-1.5 text-[var(--text-muted)]">
                  <Clock className="h-3 w-3" /> Avg duration
                </dt>
                <dd className="tabular-nums">{duration(data?.avg_duration_s ?? 0)}</dd>
              </div>
            </dl>
          </Card>
        </div>
      </div>
    </section>
  );
}
