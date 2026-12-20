"use client";

import { PhoneCall, RotateCcw, Search } from "lucide-react";
import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { useTranslations } from "next-intl";
import { Suspense, useEffect, useState } from "react";

import { CallLauncher } from "@/components/calls/CallLauncher";
import { LimitNotice, UsageToday } from "@/components/calls/Limits";
import { PageHeader } from "@/components/layout/Shell";
import {
  Badge,
  Button,
  ButtonLink,
  Card,
  EmptyState,
  ErrorState,
  Input,
  Select,
  Skeleton,
  useToast,
} from "@/components/ui";
import { api } from "@/lib/api";
import {
  dateTime,
  duration,
  latency,
  latencyTone,
  money,
  outcomeTone,
  statusTone,
  titleCase,
} from "@/lib/format";
import { useAsync, useDebounced } from "@/lib/hooks";
import type { Agent } from "@/lib/types";

const PAGE_SIZE = 25;

function CallsView() {
  const t = useTranslations("pages.calls");
  const params = useSearchParams();
  const toast = useToast();

  const [launcherOpen, setLauncherOpen] = useState(params.get("launch") === "1");
  const [agents, setAgents] = useState<Agent[]>([]);
  const [agentFilter, setAgentFilter] = useState(params.get("agent") ?? "");
  const [statusFilter, setStatusFilter] = useState("");
  const [search, setSearch] = useState("");
  const [page, setPage] = useState(0);

  const debouncedSearch = useDebounced(search, 350);

  useEffect(() => {
    api.agents.list().then(setAgents).catch(() => {});
  }, []);

  const calls = useAsync(
    () =>
      api.calls.list({
        agent_id: agentFilter || undefined,
        status: statusFilter || undefined,
        search: debouncedSearch || undefined,
        limit: PAGE_SIZE,
        offset: page * PAGE_SIZE,
      }),
    [agentFilter, statusFilter, debouncedSearch, page],
    { pollMs: 15_000 },
  );

  const retry = async (id: string) => {
    try {
      await api.calls.retry(id);
      toast("Retry dispatched.", "ok");
      calls.reload();
    } catch (err) {
      toast(err instanceof Error ? err.message : "Retry failed", "danger");
    }
  };

  const filtered = Boolean(agentFilter || statusFilter || debouncedSearch);
  const total = calls.data?.total ?? 0;
  const pageCount = Math.max(1, Math.ceil(total / PAGE_SIZE));

  return (
    <>
      <PageHeader
        title={t("title")}
        description={t("description")}
        actions={
          <Button variant="primary" onClick={() => setLauncherOpen(true)}>
            <PhoneCall className="h-3.5 w-3.5" /> Launch calls
          </Button>
        }
      />

      <LimitNotice className="mb-4" />
      <UsageToday className="mb-4" refresh={total} />

      {/* Filters sit in one row above the table, as a single control group. */}
      <Card className="mb-4" padded={false}>
        <div className="flex flex-wrap items-center gap-2 p-3">
          <div className="relative min-w-52 flex-1">
            <Search className="pointer-events-none absolute left-3 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-[var(--text-dim)]" />
            <Input
              value={search}
              onChange={(v) => {
                setSearch(v);
                setPage(0);
              }}
              placeholder="Search by phone number"
              className="pl-9"
            />
          </div>
          <div className="w-44">
            <Select
              label="Agent"
              value={agentFilter}
              onChange={(v) => {
                setAgentFilter(v);
                setPage(0);
              }}
              options={[
                { value: "", label: "All agents" },
                ...agents.map((a) => ({ value: a.id, label: a.name })),
              ]}
            />
          </div>
          <div className="w-40">
            <Select
              label="Status"
              value={statusFilter}
              onChange={(v) => {
                setStatusFilter(v);
                setPage(0);
              }}
              options={[
                { value: "", label: "All statuses" },
                { value: "completed", label: "Completed" },
                { value: "in_progress", label: "In progress" },
                { value: "failed", label: "Failed" },
                { value: "no_answer", label: "No answer" },
                { value: "busy", label: "Busy" },
                { value: "declined", label: "Declined" },
                { value: "scheduled", label: "Scheduled" },
              ]}
            />
          </div>
          <span className="ml-auto text-xs text-[var(--text-dim)] tabular-nums">
            {total} call{total === 1 ? "" : "s"}
          </span>
        </div>
      </Card>

      <Card padded={false}>
        {calls.loading && !calls.data ? (
          <div className="space-y-px p-3">
            {Array.from({ length: 8 }).map((_, i) => (
              <Skeleton key={i} className="h-12" />
            ))}
          </div>
        ) : calls.error && !calls.data ? (
          <ErrorState message={calls.error} onRetry={calls.reload} />
        ) : !calls.data?.items.length ? (
          <EmptyState
            icon={<PhoneCall className="h-8 w-8" />}
            title={filtered ? "No calls match these filters" : "No calls yet"}
            description={
              filtered
                ? "Change or clear the filters above."
                : "Talk to an agent in your browser, or launch a call to a phone. Each one is listed here with its transcript."
            }
            action={
              !filtered && (
                <ButtonLink href="/agents" variant="primary">
                  Open your agents
                </ButtonLink>
              )
            }
          />
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-sm">
              <thead>
                <tr className="border-b text-left text-xs text-[var(--text-dim)]">
                  <th className="px-4 py-2.5 font-medium">Status</th>
                  <th className="px-4 py-2.5 font-medium">Number</th>
                  <th className="px-4 py-2.5 font-medium">Outcome</th>
                  <th className="px-4 py-2.5 font-medium">Lang</th>
                  <th className="px-4 py-2.5 text-right font-medium">Duration</th>
                  <th className="px-4 py-2.5 text-right font-medium">Latency</th>
                  <th className="px-4 py-2.5 text-right font-medium">Cost</th>
                  <th className="px-4 py-2.5 font-medium">Started</th>
                  <th className="relative px-4 py-2.5">
                    <span className="sr-only">Actions</span>
                  </th>
                </tr>
              </thead>
              <tbody className="divide-y">
                {calls.data.items.map((call) => (
                  <tr key={call.id} className="transition-colors hover:bg-[var(--surface-2)]">
                    <td className="px-4 py-2.5">
                      <Badge tone={statusTone(call.status)}>{titleCase(call.status)}</Badge>
                    </td>
                    <td className="px-4 py-2.5">
                      <Link
                        href={`/calls/${call.id}`}
                        className="font-mono text-xs hover:text-[var(--accent)]"
                      >
                        {call.phone_number ?? "Browser call"}
                      </Link>
                      {call.attempt > 1 && (
                        <span className="ml-1.5 text-[10px] text-[var(--text-dim)]">
                          attempt {call.attempt}
                        </span>
                      )}
                    </td>
                    <td className="px-4 py-2.5">
                      <Badge tone={outcomeTone(call.outcome)}>{titleCase(call.outcome)}</Badge>
                    </td>
                    <td className="px-4 py-2.5 text-xs text-[var(--text-muted)]">
                      {call.language ?? "—"}
                    </td>
                    <td className="px-4 py-2.5 text-right text-xs tabular-nums">
                      {duration(call.duration_s)}
                    </td>
                    <td className="px-4 py-2.5 text-right text-xs tabular-nums">
                      <span
                        style={{
                          color:
                            latencyTone(call.avg_latency_ms) === "ok"
                              ? "var(--ok)"
                              : latencyTone(call.avg_latency_ms) === "warn"
                                ? "var(--warn)"
                                : latencyTone(call.avg_latency_ms) === "danger"
                                  ? "var(--danger)"
                                  : undefined,
                        }}
                      >
                        {latency(call.avg_latency_ms)}
                      </span>
                    </td>
                    <td className="px-4 py-2.5 text-right text-xs tabular-nums">
                      {money(call.cost_total, 3)}
                    </td>
                    <td className="px-4 py-2.5 text-xs text-[var(--text-dim)]">
                      {dateTime(call.started_at ?? call.created_at)}
                    </td>
                    <td className="px-4 py-2.5 text-right">
                      {["failed", "no_answer", "busy"].includes(call.status) && (
                        <button
                          onClick={() => retry(call.id)}
                          title="Retry this call"
                          aria-label="Retry this call"
                          className="rounded p-1 text-[var(--text-dim)] hover:bg-[var(--surface-3)] hover:text-[var(--text)]"
                        >
                          <RotateCcw className="h-3.5 w-3.5" />
                        </button>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}

        {pageCount > 1 && (
          <div className="flex items-center justify-between border-t px-4 py-2.5 text-xs">
            <span className="text-[var(--text-dim)]">
              Page {page + 1} of {pageCount}
            </span>
            <div className="flex gap-1.5">
              <Button size="sm" disabled={page === 0} onClick={() => setPage((p) => p - 1)}>
                Previous
              </Button>
              <Button
                size="sm"
                disabled={page >= pageCount - 1}
                onClick={() => setPage((p) => p + 1)}
              >
                Next
              </Button>
            </div>
          </div>
        )}
      </Card>

      <CallLauncher
        open={launcherOpen}
        onClose={() => setLauncherOpen(false)}
        onLaunched={calls.reload}
        defaultAgentId={agentFilter || undefined}
      />
    </>
  );
}

export default function CallsPage() {
  // useSearchParams needs a Suspense boundary in the app router.
  return (
    <Suspense fallback={<Skeleton className="h-96" />}>
      <CallsView />
    </Suspense>
  );
}
