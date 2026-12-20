"use client";

/**
 * Provider health and capability catalogue.
 *
 * The circuit-breaker panel is the operational heart of this page: breakers are
 * shared process-wide, so a provider that failed on one call is already benched
 * for the next. Showing that state — and letting an operator close a breaker
 * after fixing the cause — is what turns failover from a black box into
 * something you can run in production.
 */

import { Activity, Cable, RefreshCw, Zap } from "lucide-react";
import { useTranslations } from "next-intl";
import { useState } from "react";

import { BarList } from "@/components/charts";
import { ProviderTabs } from "@/components/layout/ProviderTabs";
import { PageHeader } from "@/components/layout/Shell";
import {
  Badge,
  Button,
  Card,
  CardHeader,
  Dot,
  EmptyState,
  ErrorState,
  Select,
  Skeleton,
  Tabs,
  cx,
  useToast,
} from "@/components/ui";
import { api } from "@/lib/api";
import { latency, percent, relativeTime, titleCase } from "@/lib/format";
import { useAsync } from "@/lib/hooks";

const MODALITY_LABEL: Record<string, string> = {
  stt: "Speech-to-text",
  tts: "Text-to-speech",
  llm: "Language models",
};

export default function ProvidersPage() {
  const t = useTranslations("pages.providers");
  const toast = useToast();
  const [tab, setTab] = useState("health");
  const [modality, setModality] = useState("");

  const providers = useAsync(() => api.providers.list(modality || undefined), [modality]);
  const health = useAsync(() => api.providers.health(), [], { pollMs: 10_000 });
  const usage = useAsync(() => api.analytics.breakdown(30), []);

  const resetBreakers = async (key?: string) => {
    try {
      await api.providers.resetBreakers(key);
      toast(key ? `Breaker closed for ${key}.` : "All breakers closed.", "ok");
      health.reload();
    } catch (err) {
      toast(err instanceof Error ? err.message : "Reset failed", "danger");
    }
  };

  const breakers = health.data?.breakers ?? [];

  return (
    <>
      <PageHeader
        title={t("title")}
        description={t("description")}
        actions={
          <Button onClick={() => resetBreakers()}>
            <RefreshCw className="h-3.5 w-3.5" /> Reset all breakers
          </Button>
        }
      />

      <ProviderTabs />

      <Tabs
        active={tab}
        onChange={setTab}
        tabs={[
          {
            id: "health",
            label: "Health",
            badge:
              health.data && health.data.unhealthy.length > 0 ? (
                <Badge tone="danger">{health.data.unhealthy.length}</Badge>
              ) : undefined,
          },
          { id: "catalogue", label: "Catalogue" },
          { id: "usage", label: "Usage" },
        ]}
      />

      <div className="mt-4">
        {tab === "health" && (
          <>
            {health.loading && !health.data ? (
              <Skeleton className="h-64" />
            ) : health.error && !health.data ? (
              <Card>
                <ErrorState message={health.error} onRetry={health.reload} />
              </Card>
            ) : !breakers.length ? (
              <Card>
                <EmptyState
                  icon={<Activity className="h-8 w-8" />}
                  title="No provider activity yet"
                  description="Circuit breakers appear here once calls start flowing. They track consecutive failures per provider and bench one automatically when it starts erroring."
                />
              </Card>
            ) : (
              <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-3">
                {breakers.map((breaker) => {
                  const [modalityKey, provider, model] = breaker.key.split(":");
                  const tone = breaker.is_open
                    ? "danger"
                    : breaker.consecutive_failures > 0
                      ? "warn"
                      : "ok";

                  return (
                    <Card
                      key={breaker.key}
                      className={cx(
                        breaker.is_open && "border-[rgba(248,113,113,0.35)]",
                        !breaker.is_open &&
                          breaker.consecutive_failures > 0 &&
                          "border-[rgba(251,191,36,0.3)]",
                      )}
                    >
                      <div className="flex items-start justify-between gap-2">
                        <div className="min-w-0">
                          <div className="flex items-center gap-2">
                            <Dot tone={tone} pulse={breaker.is_open} />
                            <h3 className="truncate text-sm font-semibold">{provider}</h3>
                          </div>
                          <p className="mt-0.5 truncate text-xs text-[var(--text-dim)]">
                            {modalityKey.toUpperCase()} · {model}
                          </p>
                        </div>
                        <Badge tone={tone}>{breaker.is_open ? "benched" : titleCase(breaker.health)}</Badge>
                      </div>

                      <dl className="mt-3 space-y-1.5 border-t pt-3 text-xs">
                        <div className="flex justify-between">
                          <dt className="text-[var(--text-muted)]">Success rate</dt>
                          <dd className="tabular-nums">{percent(breaker.success_rate, 1)}</dd>
                        </div>
                        <div className="flex justify-between">
                          <dt className="text-[var(--text-muted)]">Avg latency</dt>
                          <dd className="tabular-nums">{latency(breaker.avg_latency_ms)}</dd>
                        </div>
                        <div className="flex justify-between">
                          <dt className="text-[var(--text-muted)]">Requests</dt>
                          <dd className="tabular-nums">
                            {breaker.total_calls}
                            {breaker.total_failures > 0 && (
                              <span className="text-[var(--danger)]">
                                {" "}
                                / {breaker.total_failures} failed
                              </span>
                            )}
                          </dd>
                        </div>
                        {breaker.last_success_at && (
                          <div className="flex justify-between">
                            <dt className="text-[var(--text-muted)]">Last success</dt>
                            <dd>
                              {relativeTime(new Date(breaker.last_success_at * 1000).toISOString())}
                            </dd>
                          </div>
                        )}
                      </dl>

                      {breaker.last_error && (
                        <p className="mt-2 line-clamp-2 rounded-md bg-[var(--danger-soft)] px-2 py-1.5 text-[10px] text-[var(--danger)]">
                          {breaker.last_error}
                        </p>
                      )}

                      {(breaker.is_open || breaker.consecutive_failures > 0) && (
                        <Button
                          size="sm"
                          className="mt-3 w-full"
                          onClick={() => resetBreakers(breaker.key)}
                        >
                          <Zap className="h-3 w-3" /> Close breaker
                        </Button>
                      )}
                    </Card>
                  );
                })}
              </div>
            )}
          </>
        )}

        {tab === "catalogue" && (
          <>
            <div className="mb-4 w-56">
              <Select
                label="Modality"
                value={modality}
                onChange={setModality}
                options={[
                  { value: "", label: "All modalities" },
                  { value: "stt", label: "Speech-to-text" },
                  { value: "tts", label: "Text-to-speech" },
                  { value: "llm", label: "Language models" },
                ]}
              />
            </div>

            {providers.loading ? (
              <Skeleton className="h-64" />
            ) : providers.error && !providers.data ? (
              <Card>
                <ErrorState message={providers.error} onRetry={providers.reload} />
              </Card>
            ) : (
              <div className="space-y-6">
                {(["stt", "tts", "llm"] as const)
                  .filter((m) => !modality || modality === m)
                  .map((m) => {
                    const items = (providers.data ?? []).filter((p) => p.modality === m);
                    if (!items.length) return null;

                    return (
                      <section key={m}>
                        <h2 className="mb-3 text-xs font-semibold uppercase tracking-[0.13em] text-[var(--text-dim)]">
                          {MODALITY_LABEL[m]} · {items.length}
                        </h2>
                        <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-3">
                          {items.map((provider) => (
                            <Card key={`${provider.modality}-${provider.id}`}>
                              <CardHeader
                                title={provider.name}
                                subtitle={`${provider.models.length} model${provider.models.length === 1 ? "" : "s"}`}
                                icon={<Cable className="h-4 w-4" />}
                              />
                              <div className="mb-3 flex flex-wrap gap-1">
                                {provider.supports_realtime && <Badge tone="ok">realtime</Badge>}
                                {provider.supports_streaming && !provider.supports_realtime && (
                                  <Badge tone="info">streaming</Badge>
                                )}
                                {provider.supports_language_detection && (
                                  <Badge tone="accent">language detect</Badge>
                                )}
                                {provider.supports_tools && <Badge tone="accent">tools</Badge>}
                                {provider.supports_voice_listing && <Badge>voice catalogue</Badge>}
                              </div>
                              <div className="space-y-0.5">
                                {provider.models.slice(0, 4).map((model) => (
                                  <p key={model} className="truncate font-mono text-[11px] text-[var(--text-dim)]">
                                    {model}
                                  </p>
                                ))}
                                {provider.models.length > 4 && (
                                  <p className="text-[11px] text-[var(--text-dim)]">
                                    +{provider.models.length - 4} more
                                  </p>
                                )}
                              </div>
                              {provider.docs_url && (
                                <a
                                  href={provider.docs_url}
                                  target="_blank"
                                  rel="noreferrer"
                                  className="mt-3 inline-block text-xs text-[var(--accent)] hover:underline"
                                >
                                  API documentation →
                                </a>
                              )}
                            </Card>
                          ))}
                        </div>
                      </section>
                    );
                  })}
              </div>
            )}
          </>
        )}

        {tab === "usage" && (
          <div className="grid gap-4 lg:grid-cols-3">
            {(["stt", "tts", "llm"] as const).map((m, index) => (
              <Card key={m}>
                <CardHeader title={MODALITY_LABEL[m]} subtitle="Calls served, last 30 days" />
                <BarList
                  slot={index}
                  items={(usage.data?.providers.usage[m] ?? []).map((p) => ({
                    label: p.provider,
                    value: p.calls,
                  }))}
                />
              </Card>
            ))}

            <Card className="lg:col-span-3">
              <CardHeader title="Spend by layer" subtitle="Last 30 days, in USD" />
              <BarList
                slot={3}
                format={(v) => `$${v.toFixed(2)}`}
                items={Object.entries(usage.data?.providers.spend ?? {}).map(([key, value]) => ({
                  label: titleCase(key),
                  value,
                }))}
              />
            </Card>
          </div>
        )}
      </div>
    </>
  );
}
