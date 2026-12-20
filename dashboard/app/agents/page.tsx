"use client";

import { Bot, Copy, Mic, Plus, Trash2 } from "lucide-react";
import Link from "next/link";
import { useTranslations } from "next-intl";
import { useState } from "react";

import { PageHeader } from "@/components/layout/Shell";
import { Badge, Button, ButtonLink, Card, EmptyState, ErrorState, Skeleton, useToast } from "@/components/ui";
import { api } from "@/lib/api";
import { relativeTime, titleCase } from "@/lib/format";
import { useAsync } from "@/lib/hooks";
import { useSession } from "@/lib/session";
import { warningTexts } from "@/lib/warnings";

export default function AgentsPage() {
  const b8 = useTranslations("b8");
  const t = useTranslations("pages.agents");
  const warn = useTranslations("warnings");
  const toast = useToast();
  const { me, isAdmin } = useSession();
  const { data, loading, error, reload } = useAsync(() => api.agents.list(), []);
  const [busy, setBusy] = useState<string | null>(null);

  const duplicate = async (id: string) => {
    setBusy(id);
    try {
      const clone = await api.agents.duplicate(id);
      toast(`Duplicated as “${clone.name}”.`, "ok");
      reload();
    } catch (err) {
      toast(err instanceof Error ? err.message : "Duplicate failed", "danger");
    } finally {
      setBusy(null);
    }
  };

  const remove = async (id: string, name: string) => {
    if (id === me?.personal_agent_id) {
      toast(b8("assistant.noDelete"), "warn");
      return;
    }
    if (!confirm(`Delete “${name}”? Agents with call history are deactivated instead.`)) return;
    setBusy(id);
    try {
      await api.agents.remove(id);
      toast("Agent removed.", "ok");
      reload();
    } catch (err) {
      toast(err instanceof Error ? err.message : "Delete failed", "danger");
    } finally {
      setBusy(null);
    }
  };

  return (
    <>
      <PageHeader
        title={t("title")}
        description={t("description")}
        actions={
          <ButtonLink href="/agents/new/wizard" variant="primary">
            <Plus className="h-3.5 w-3.5" /> New agent
          </ButtonLink>
        }
      />

      {loading ? (
        <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-3">
          {Array.from({ length: 4 }).map((_, i) => (
            <Skeleton key={i} className="h-40" />
          ))}
        </div>
      ) : error && !data ? (
        <Card>
          <ErrorState message={error} onRetry={reload} />
        </Card>
      ) : !data?.length ? (
        <Card>
          <EmptyState
            icon={<Bot className="h-8 w-8" />}
            title="No agents yet"
            description="Pick what your business does and answer a few questions. Your agent will be ready in about ten minutes."
            action={
              <ButtonLink href="/agents/new/wizard" variant="primary">
                <Plus className="h-3.5 w-3.5" /> Create an agent
              </ButtonLink>
            }
          />
        </Card>
      ) : (
        <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-3">
          {data.map((agent) => {
            const config = agent.config;
            const language = config?.language?.output_language ?? "—";
            return (
              <Card key={agent.id} className="flex flex-col">
                <div className="flex items-start justify-between gap-2">
                  <Link href={`/agents/${agent.id}`} className="min-w-0 flex-1 group">
                    <h3 className="truncate text-sm font-semibold group-hover:text-[var(--accent)]">
                      {agent.name}
                    </h3>
                    <p className="mt-0.5 line-clamp-2 text-xs text-[var(--text-muted)] leading-relaxed">
                      {agent.description || config?.goal || "No description"}
                    </p>
                  </Link>
                  <div className="flex shrink-0 flex-col items-end gap-1">
                    {!agent.is_active && <Badge tone="warn">inactive</Badge>}
                    {agent.ready === false && <Badge tone="danger">{isAdmin ? "no credentials" : "not ready"}</Badge>}
                  </div>
                </div>

                <div className="mt-3 flex flex-wrap gap-1.5">
                  <Badge tone="accent">{titleCase(config?.role)}</Badge>
                  <Badge>{language}</Badge>
                  {config?.language?.auto_detect && <Badge tone="info">auto-detect</Badge>}
                  {config?.tools?.length > 0 && (
                    <Badge>
                      {config.tools.length} tool{config.tools.length === 1 ? "" : "s"}
                    </Badge>
                  )}
                </div>

                {/* Showing the provider ladder here is the fastest way to spot a
                    misconfigured agent without opening it. */}
                {agent.ready === false && (
                  <p className="mt-3 rounded-md border border-[rgba(248,113,113,0.3)] bg-[var(--danger-soft)] px-2 py-1.5 text-[11px] leading-relaxed text-[var(--danger)]">
                    {isAdmin
                      ? `Calls will connect to silence. No credential for ${Object.entries(
                          agent.missing_credentials,
                        )
                          .map(([m, p]) => `${m.toUpperCase()} (${p.join(" or ")})`)
                          .join(", ")}.`
                      : "This agent cannot talk yet: a voice service we run is not connected. You do not need to do anything."}
                  </p>
                )}

                {warningTexts(warn, agent.warnings).map((warning) => (
                  <p
                    key={warning}
                    className="mt-3 rounded-md border border-[rgba(251,191,36,0.3)] bg-[var(--warn-soft)] px-2 py-1.5 text-[11px] leading-relaxed text-[var(--warn)]"
                  >
                    {warning}
                  </p>
                ))}

                <dl className="mt-3 space-y-1 border-t pt-3 text-xs">
                  {(["stt", "tts", "llm"] as const).map((modality) => (
                    <div key={modality} className="flex justify-between gap-2">
                      <dt className="uppercase tracking-wide text-[var(--text-dim)]">{modality}</dt>
                      <dd className="truncate text-right text-[var(--text-muted)]">
                        {(config?.[modality]?.links ?? [])
                          .map((l) => l.provider)
                          .join(" → ") || "—"}
                      </dd>
                    </div>
                  ))}
                </dl>

                <div className="mt-3 flex items-center gap-1.5 border-t pt-3">
                  <ButtonLink href={`/agents/${agent.id}`} size="sm" className="flex-1">
                    Configure
                  </ButtonLink>
                  {agent.ready !== false && agent.is_active && (
                    <ButtonLink href={`/try/${agent.id}`} size="sm" className="flex-1">
                      <Mic className="h-3 w-3" /> Talk to it
                    </ButtonLink>
                  )}
                  <Button
                    size="sm"
                    variant="ghost"
                    title="Duplicate"
                    loading={busy === agent.id}
                    onClick={() => duplicate(agent.id)}
                  >
                    <Copy className="h-3 w-3" />
                  </Button>
                  <Button
                    size="sm"
                    variant="ghost"
                    title="Delete"
                    onClick={() => remove(agent.id, agent.name)}
                  >
                    <Trash2 className="h-3 w-3" />
                  </Button>
                </div>

                <p className="mt-2 text-[10px] text-[var(--text-dim)]">
                  v{agent.version} · updated {relativeTime(agent.updated_at)}
                </p>
              </Card>
            );
          })}
        </div>
      )}
    </>
  );
}
