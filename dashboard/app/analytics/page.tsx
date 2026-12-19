"use client";

import { BarChart3, DollarSign, Gauge, PhoneCall, TrendingUp } from "lucide-react";
import { useTranslations } from "next-intl";
import { useState } from "react";

import { BarList, LatencyStages, LineChart, SERIES, StackedBar, StatTile } from "@/components/charts";
import { PageHeader } from "@/components/layout/Shell";
import { Card, CardHeader, ErrorState, Select, Skeleton } from "@/components/ui";
import { api } from "@/lib/api";
import { compact, duration, latency, money, percent, titleCase } from "@/lib/format";
import { useAsync } from "@/lib/hooks";

const SENTIMENT_COLOUR: Record<string, string> = {
  positive: "var(--ok)",
  neutral: "var(--text-dim)",
  negative: "var(--danger)",
  mixed: "var(--warn)",
};

export default function AnalyticsPage() {
  const t = useTranslations("pages.analytics");
  const [days, setDays] = useState(30);

  const overview = useAsync(() => api.analytics.overview(days), [days]);
  const series = useAsync(() => api.analytics.timeseries(days), [days]);
  const breakdown = useAsync(() => api.analytics.breakdown(days), [days]);
  const latencyData = useAsync(() => api.analytics.latency(Math.min(days, 30)), [days]);

  // Zeros drawn over a failed request would read as "no calls".
  const sources = [overview, series, breakdown, latencyData];
  const failed = sources.find((source) => source.error && !source.data);
  const retry = () => sources.forEach((source) => source.reload());

  const points = series.data ?? [];
  const data = overview.data;

  return (
    <>
      <PageHeader
        title={t("title")}
        description={t("description")}
        actions={
          <div className="w-40">
            <Select
              label="Period"
              value={String(days)}
              onChange={(v) => setDays(Number(v))}
              options={[
                { value: "7", label: "Last 7 days" },
                { value: "14", label: "Last 14 days" },
                { value: "30", label: "Last 30 days" },
                { value: "90", label: "Last 90 days" },
              ]}
            />
          </div>
        }
      />

      {failed ? (
        <Card>
          <ErrorState message={failed.error ?? ""} onRetry={retry} />
        </Card>
      ) : (
        <>
          <div className="mb-5 grid grid-cols-2 gap-3 lg:grid-cols-4">
            {overview.loading && !data ? (
              Array.from({ length: 4 }).map((_, i) => <Skeleton key={i} className="h-28" />)
            ) : (
              <>
                <StatTile
                  label="Total calls"
                  value={compact(data?.calls_total ?? 0)}
                  sub={`${percent(data?.connect_rate ?? 0)} connected`}
                  icon={<PhoneCall className="h-4 w-4" />}
                  spark={points.map((p) => p.calls)}
                />
                <StatTile
                  label="Success rate"
                  value={percent(data?.success_rate ?? 0, 1)}
                  sub="Goal achieved or transferred"
                  icon={<TrendingUp className="h-4 w-4" />}
                  tone={(data?.success_rate ?? 0) >= 0.4 ? "var(--ok)" : "var(--warn)"}
                />
                <StatTile
                  label="Talk time"
                  value={`${compact(data?.total_minutes ?? 0)} min`}
                  sub={`${duration(data?.avg_duration_s ?? 0)} average`}
                  icon={<Gauge className="h-4 w-4" />}
                />
                <StatTile
                  label="Total spend"
                  value={money(data?.total_cost ?? 0)}
                  sub={`${money(data?.cost_per_call ?? 0, 4)}/call · ${money(data?.cost_per_minute ?? 0, 4)}/min`}
                  icon={<DollarSign className="h-4 w-4" />}
                  spark={points.map((p) => p.cost)}
                />
              </>
            )}
          </div>

          <div className="grid gap-4 lg:grid-cols-2">
            <Card>
              <CardHeader
                title="Volume"
                subtitle="Calls dialed versus calls that connected"
                icon={<BarChart3 className="h-4 w-4" />}
              />
              {series.loading ? (
                <Skeleton className="h-56" />
              ) : (
                <LineChart
                  labels={points.map((p) => p.date.slice(5))}
                  series={[
                    { label: "Dialed", values: points.map((p) => p.calls), slot: 0 },
                    { label: "Connected", values: points.map((p) => p.connected), slot: 2 },
                  ]}
                  height={230}
                />
              )}
            </Card>

            <Card>
              <CardHeader title="Daily spend" subtitle="Total provider and telephony cost, in USD" />
              {series.loading ? (
                <Skeleton className="h-56" />
              ) : (
                <LineChart
                  labels={points.map((p) => p.date.slice(5))}
                  series={[{ label: "Cost", values: points.map((p) => p.cost), slot: 3 }]}
                  height={230}
                  format={(v) => `$${v.toFixed(2)}`}
                />
              )}
            </Card>

            <Card>
              <CardHeader
                title="Response latency"
                subtitle="Daily average — the gap between the caller finishing and the agent starting"
              />
              {series.loading ? (
                <Skeleton className="h-56" />
              ) : (
                <LineChart
                  labels={points.map((p) => p.date.slice(5))}
                  series={[{ label: "Avg latency (ms)", values: points.map((p) => p.avg_latency_ms), slot: 1 }]}
                  height={230}
                  format={(v) => `${Math.round(v)}`}
                  yLabel="Under 800 ms reads as conversational. Past 1.5 s, callers start repeating themselves."
                />
              )}
            </Card>

            <Card>
              <CardHeader
                title="Latency by stage"
                subtitle={`Across ${latencyData.data?.samples ?? 0} recorded turns`}
              />
              {latencyData.loading ? (
                <Skeleton className="h-56" />
              ) : (
                <LatencyStages
                  stages={[
                    {
                      label: "Endpoint detection",
                      ...(latencyData.data?.stages.endpoint_ms ?? { avg: 0, p50: 0, p95: 0 }),
                      hint: "Our turn detector deciding the caller has stopped",
                    },
                    {
                      label: "LLM first token",
                      ...(latencyData.data?.stages.llm_ttft_ms ?? { avg: 0, p50: 0, p95: 0 }),
                      hint: "Switch to a faster model here if this dominates",
                    },
                    {
                      label: "TTS first byte",
                      ...(latencyData.data?.stages.tts_ttfb_ms ?? { avg: 0, p50: 0, p95: 0 }),
                      hint: "Voice synthesis start",
                    },
                    {
                      label: "Total response",
                      ...(latencyData.data?.stages.response_ms ?? { avg: 0, p50: 0, p95: 0 }),
                      hint: "What the caller actually experiences",
                    },
                  ]}
                />
              )}
            </Card>

            <Card>
              <CardHeader title="Call outcomes" subtitle="What each conversation achieved" />
              <BarList
                items={(breakdown.data?.outcomes ?? []).map((o) => ({
                  label: titleCase(o.outcome),
                  value: o.count,
                }))}
              />
            </Card>

            <Card>
              <CardHeader title="Caller sentiment" subtitle="Assessed from the transcript after each call" />
              <StackedBar
                segments={(breakdown.data?.sentiment ?? []).map((s) => ({
                  label: titleCase(s.sentiment),
                  value: s.count,
                  colour: SENTIMENT_COLOUR[s.sentiment] ?? "var(--text-dim)",
                }))}
              />
            </Card>

            <Card>
              <CardHeader title="Languages" subtitle="Call volume and average duration by locale" />
              <BarList
                slot={2}
                items={(breakdown.data?.languages ?? []).map((l) => ({
                  label: l.language,
                  value: l.count,
                  sub: duration(l.avg_duration_s),
                }))}
              />
            </Card>

            <Card>
              <CardHeader title="Provider usage" subtitle="Which providers actually served traffic" />
              <div className="space-y-4">
                {(["stt", "tts", "llm"] as const).map((modality, index) => (
                  <div key={modality}>
                    <p className="mb-2 text-[11px] font-semibold uppercase tracking-[0.13em] text-[var(--text-dim)]">
                      {modality}
                    </p>
                    <BarList
                      slot={index}
                      items={(breakdown.data?.providers.usage[modality] ?? []).map((p) => ({
                        label: p.provider,
                        value: p.calls,
                      }))}
                    />
                  </div>
                ))}
              </div>
            </Card>

            <Card className="lg:col-span-2">
              <CardHeader title="Agent performance" subtitle="Ranked by call volume" />
              {!breakdown.data?.agents.length ? (
                <p className="py-8 text-center text-xs text-[var(--text-dim)]">No agent activity yet.</p>
              ) : (
                <div className="overflow-x-auto">
                  <table className="w-full whitespace-nowrap text-sm">
                    <thead>
                      <tr className="border-b text-left text-xs text-[var(--text-dim)]">
                        <th className="py-2 font-medium">Agent</th>
                        <th className="py-2 pl-5 text-right font-medium">Calls</th>
                        <th className="py-2 pl-5 text-right font-medium">Success</th>
                        <th className="py-2 pl-5 text-right font-medium">Avg duration</th>
                        <th className="py-2 pl-5 text-right font-medium">Avg latency</th>
                        <th className="py-2 pl-5 text-right font-medium">Cost</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y">
                      {breakdown.data.agents.map((agent, index) => (
                        <tr key={agent.agent_id}>
                          <td className="py-2.5">
                            <span className="flex items-center gap-2">
                              <span
                                className="h-2 w-2 shrink-0 rounded-full"
                                style={{ background: SERIES[index % SERIES.length] }}
                              />
                              <span className="truncate">{agent.agent_name}</span>
                            </span>
                          </td>
                          <td className="py-2.5 pl-5 text-right tabular-nums">{agent.calls}</td>
                          <td className="py-2.5 pl-5 text-right tabular-nums">
                            {percent(agent.success_rate, 1)}
                          </td>
                          <td className="py-2.5 pl-5 text-right tabular-nums">
                            {duration(agent.avg_duration_s)}
                          </td>
                          <td className="py-2.5 pl-5 text-right tabular-nums">
                            {latency(agent.avg_latency_ms)}
                          </td>
                          <td className="py-2.5 pl-5 text-right tabular-nums">{money(agent.cost)}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </Card>
          </div>
        </>
      )}
    </>
  );
}
