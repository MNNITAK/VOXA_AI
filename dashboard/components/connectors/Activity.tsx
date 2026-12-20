"use client";

/** What the assistant did, or was refused, from the audit log. */

import Link from "next/link";
import { useLocale, useTranslations } from "next-intl";
import { useState } from "react";

import { Badge, Button, Card, EmptyState, ErrorState, Select, Skeleton, useToast, type Tone } from "@/components/ui";
import { connectors as api, type AuditEntry, type Connector, type Decision } from "@/features/p2.api";
import { useAsync } from "@/lib/hooks";

import { useNames } from "./names";

const PAGE = 50;

const TONE: Record<Decision, Tone> = {
  executed: "ok",
  confirmed: "info",
  confirm_requested: "info",
  allowed: "neutral",
  denied: "warn",
  failed: "danger",
};

/** "Started" says nothing new once the same action's result follows it. */
function withoutStarts(entries: AuditEntry[]): AuditEntry[] {
  return entries.filter((entry, i) => {
    const next = entries[i - 1]; // newest first
    return !(
      entry.decision === "allowed" &&
      next?.call_id === entry.call_id &&
      next.tool_name === entry.tool_name &&
      (next.decision === "executed" || next.decision === "failed")
    );
  });
}

export function Activity({ all }: { all: Connector[] }) {
  const t = useTranslations("p2.activity");
  const [decision, setDecision] = useState("");

  return (
    <div className="space-y-4">
      <div className="max-w-56">
        <Select
          label={t("show")}
          value={decision}
          onChange={setDecision}
          options={[
            { value: "", label: t("all") },
            ...(["executed", "denied", "failed"] as const).map((v) => ({
              value: v,
              label: t(`decisions.${v}`),
            })),
          ]}
        />
      </div>
      {/* A new filter starts from the newest entry again. */}
      <Entries key={decision} all={all} decision={decision} />
    </div>
  );
}

function Entries({ all, decision }: { all: Connector[]; decision: string }) {
  const t = useTranslations("p2.activity");
  const locale = useLocale();
  const names = useNames();
  const toast = useToast();
  const first = useAsync(() => api.audit({ decision, limit: PAGE }), []);
  const [older, setOlder] = useState<AuditEntry[][]>([]);
  const [loading, setLoading] = useState(false);

  if (!first.data) {
    return first.loading ? (
      <Skeleton className="h-40" />
    ) : (
      <Card>
        <ErrorState message={first.error ?? ""} onRetry={first.reload} />
      </Card>
    );
  }

  const pages = [first.data, ...older];
  const entries = pages.flat();
  const more = pages[pages.length - 1].length === PAGE;

  const loadMore = async () => {
    setLoading(true);
    try {
      const next = await api.audit({
        decision,
        limit: PAGE,
        before_id: entries[entries.length - 1].id,
      });
      setOlder((pages) => [...pages, next]);
    } catch (error) {
      toast(error instanceof Error ? error.message : t("failed"), "danger");
    } finally {
      setLoading(false);
    }
  };

  if (entries.length === 0) {
    return (
      <Card>
        <EmptyState title={t("emptyTitle")} description={t("emptyBody")} />
      </Card>
    );
  }

  return (
    <Card>
      <ul className="divide-y">
        {withoutStarts(entries).map((entry) => {
          const reason = entry.reason && names.text(`reasons.${entry.reason}`, "");
          return (
            <li key={entry.id} className="space-y-1 py-3 text-sm first:pt-0 last:pb-0">
              <div className="flex flex-wrap items-center gap-2">
                <span className="font-medium">{names.tool(entry.tool_name)}</span>
                <span className="text-xs text-[var(--text-muted)]">
                  {names.service(entry.connector_id, all)}
                </span>
                <Badge tone={TONE[entry.decision]}>{t(`decisions.${entry.decision}`)}</Badge>
                <time dateTime={entry.occurred_at} className="ml-auto text-xs text-[var(--text-dim)]">
                  {new Date(entry.occurred_at).toLocaleString(locale, {
                    dateStyle: "medium",
                    timeStyle: "short",
                  })}
                </time>
              </div>
              {reason && (
                <p className="text-xs leading-relaxed text-[var(--text-muted)]">{reason}</p>
              )}
              {entry.call_id && (
                <Link href={`/calls/${entry.call_id}`} className="text-xs underline">
                  {t("openCall")}
                </Link>
              )}
            </li>
          );
        })}
      </ul>
      {more && (
        <Button className="mt-4" size="sm" loading={loading} onClick={loadMore}>
          {t("more")}
        </Button>
      )}
    </Card>
  );
}
