"use client";

/** Operational log: recent failures and provider incidents. */

import { AlertTriangle, RotateCcw, ScrollText } from "lucide-react";
import Link from "next/link";
import { useTranslations } from "next-intl";
import { useState } from "react";

import { PageHeader } from "@/components/layout/Shell";
import {
  Badge,
  Button,
  ButtonLink,
  Card,
  CardHeader,
  EmptyState,
  ErrorState,
  Skeleton,
  Tabs,
  useToast,
} from "@/components/ui";
import { api } from "@/lib/api";
import { dateTime, latency, percent, relativeTime } from "@/lib/format";
import { useAsync } from "@/lib/hooks";

export default function LogsPage() {
  const t = useTranslations("pages.logs");
  const toast = useToast();
  const [tab, setTab] = useState("failures");

  const failures = useAsync(() => api.analytics.failures(50), [], { pollMs: 20_000 });
  const health = useAsync(() => api.providers.health(), [], { pollMs: 15_000 });

  const retry = async (callId: string) => {
    try {
      await api.calls.retry(callId);
      toast("Retry dispatched.", "ok");
      failures.reload();
    } catch (err) {
      toast(err instanceof Error ? err.message : "Retry failed", "danger");
    }
  };

  const problematic = (health.data?.breakers ?? []).filter(
    (b) => b.total_failures > 0 || b.is_open,
  );

  return (
    <>
      <PageHeader
        title={t("title")}
        description={t("description")}
      />

      <Tabs
        active={tab}
        onChange={setTab}
        tabs={[
          {
            id: "failures",
            label: "Failed calls",
            badge:
              failures.data && failures.data.length > 0 ? (
                <Badge tone="danger">{failures.data.length}</Badge>
              ) : undefined,
          },
          {
            id: "providers",
            label: "Provider incidents",
            badge:
              problematic.length > 0 ? <Badge tone="warn">{problematic.length}</Badge> : undefined,
          },
        ]}
      />

      <div className="mt-4">
        {tab === "failures" && (
          <Card padded={false}>
            {failures.loading && !failures.data ? (
              <div className="space-y-px p-3">
                {Array.from({ length: 6 }).map((_, i) => (
                  <Skeleton key={i} className="h-12" />
                ))}
              </div>
            ) : failures.error && !failures.data ? (
              <ErrorState message={failures.error} onRetry={failures.reload} />
            ) : !failures.data?.length ? (
              <EmptyState
                icon={<ScrollText className="h-8 w-8" />}
                title="No failed calls"
                description="Calls that fail to connect, error out, or hit a busy signal appear here with the underlying cause."
              />
            ) : (
              <div className="divide-y">
                {failures.data.map((failure) => (
                  <div key={failure.call_id} className="flex items-start gap-3 px-4 py-3">
                    <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-[var(--danger)]" />
                    <div className="min-w-0 flex-1">
                      <div className="flex flex-wrap items-center gap-2">
                        <Link
                          href={`/calls/${failure.call_id}`}
                          className="font-mono text-xs hover:text-[var(--accent)]"
                        >
                          {failure.phone_number}
                        </Link>
                        {failure.attempt > 1 && <Badge>attempt {failure.attempt}</Badge>}
                        <span className="text-xs text-[var(--text-dim)]">
                          {dateTime(failure.created_at)}
                        </span>
                      </div>
                      <p className="mt-1 text-xs text-[var(--danger)] leading-relaxed">
                        {failure.error ?? "No error recorded."}
                      </p>
                    </div>
                    <Button size="sm" variant="ghost" onClick={() => retry(failure.call_id)}>
                      <RotateCcw className="h-3 w-3" /> Retry
                    </Button>
                  </div>
                ))}
              </div>
            )}
          </Card>
        )}

        {tab === "providers" && (
          <Card padded={false}>
            {health.error && !health.data ? (
              <ErrorState message={health.error} onRetry={health.reload} />
            ) : !problematic.length ? (
              <EmptyState
                icon={<ScrollText className="h-8 w-8" />}
                title="No provider incidents"
                description="Every provider that has served traffic is returning successfully. Failures and open circuit breakers show up here."
              />
            ) : (
              <div className="divide-y">
                {problematic.map((breaker) => (
                  <div key={breaker.key} className="flex items-start gap-3 px-4 py-3">
                    <AlertTriangle
                      className={
                        breaker.is_open
                          ? "mt-0.5 h-4 w-4 shrink-0 text-[var(--danger)]"
                          : "mt-0.5 h-4 w-4 shrink-0 text-[var(--warn)]"
                      }
                    />
                    <div className="min-w-0 flex-1">
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="font-mono text-xs">{breaker.key}</span>
                        <Badge tone={breaker.is_open ? "danger" : "warn"}>
                          {breaker.is_open ? "benched" : "degraded"}
                        </Badge>
                        <span className="text-xs text-[var(--text-dim)]">
                          {breaker.total_failures} of {breaker.total_calls} requests failed ·{" "}
                          {percent(breaker.success_rate, 1)} success · {latency(breaker.avg_latency_ms)} avg
                        </span>
                      </div>
                      {breaker.last_error && (
                        <p className="mt-1 text-xs text-[var(--text-muted)] leading-relaxed">
                          {breaker.last_error}
                        </p>
                      )}
                      {breaker.last_success_at && (
                        <p className="mt-0.5 text-[10px] text-[var(--text-dim)]">
                          last success{" "}
                          {relativeTime(new Date(breaker.last_success_at * 1000).toISOString())}
                        </p>
                      )}
                    </div>
                    <ButtonLink href="/providers" size="sm" variant="ghost">
                      Inspect
                    </ButtonLink>
                  </div>
                ))}
              </div>
            )}
          </Card>
        )}
      </div>

      <Card className="mt-4">
        <CardHeader
          title="Where to find more"
          subtitle="These views cover call-level and provider-level failures."
        />
        <ul className="space-y-1.5 text-xs text-[var(--text-muted)] leading-relaxed">
          <li>
            · Per-call event timelines live on each call&apos;s detail page — every provider switch,
            interruption and tool call, timestamped.
          </li>
          <li>
            · The worker and control-plane processes log to stdout. Set{" "}
            <code className="text-[var(--text)]">LOG_JSON=true</code> for structured lines suitable
            for shipping to a log aggregator.
          </li>
          <li>
            · Circuit-breaker state is live at{" "}
            <code className="text-[var(--text)]">GET /api/v1/providers/health</code>.
          </li>
        </ul>
      </Card>
    </>
  );
}
