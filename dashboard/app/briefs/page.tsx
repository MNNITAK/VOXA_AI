"use client";

import { CalendarClock, Plus } from "lucide-react";
import Link from "next/link";
import { useFormatter, useTranslations } from "next-intl";
import { useState } from "react";

import { PageHeader } from "@/components/layout/Shell";
import { Badge, Button, ButtonLink, Card, EmptyState, ErrorState, Skeleton, type Tone } from "@/components/ui";
import { intents, type Counts } from "@/features/b6.api";
import { TestPhaseNotice } from "@/features/b6.parts";
import { useAsync } from "@/lib/hooks";

const PAGE = 25;
const COUNT_TONE: Array<[keyof Counts, Tone]> = [
  ["draft", "neutral"], ["scheduled", "info"], ["calling", "accent"], ["done", "ok"], ["failed", "danger"],
  ["cancelled", "neutral"],
];

export default function ScheduledCallsPage() {
  const t = useTranslations("b6");
  const format = useFormatter();
  const [offset, setOffset] = useState(0);
  const { data, loading, error, reload } = useAsync(() => intents.list(PAGE, offset), [offset], { pollMs: 15000 });
  const add = (
    <ButtonLink href="/briefs/new" variant="primary">
      <Plus className="h-3.5 w-3.5" /> {t("new")}
    </ButtonLink>
  );

  return (
    <>
      <PageHeader title={t("title")} description={t("description")} actions={add} />
      <TestPhaseNotice />
      {loading && !data ? (
        <div className="space-y-2">
          {Array.from({ length: 4 }).map((_, i) => (
            <Skeleton key={i} className="h-16" />
          ))}
        </div>
      ) : error ? (
        <Card>
          <ErrorState message={error} onRetry={reload} />
        </Card>
      ) : !data?.items.length ? (
        <Card>
          <EmptyState
            icon={<CalendarClock className="h-8 w-8" />}
            title={t("empty")}
            description={t("emptyHint")}
            action={add}
          />
        </Card>
      ) : (
        <Card padded={false} className="overflow-hidden">
          <ul>
            {data.items.map((batch) => (
              <li key={batch.id} className="border-b last:border-0">
                <Link
                  href={`/briefs/${batch.id}`}
                  className="flex flex-wrap items-center justify-between gap-3 px-4 py-3 hover:bg-[var(--surface-2)]"
                >
                  <span className="min-w-0">
                    <span className="block truncate text-sm font-medium">{batch.name}</span>
                    <span className="text-xs text-[var(--text-dim)]">
                      {format.dateTime(new Date(batch.created_at), { dateStyle: "medium", timeStyle: "short" })}
                    </span>
                  </span>
                  <span className="flex flex-wrap gap-1">
                    {COUNT_TONE.filter(([state]) => batch.counts[state] > 0).map(([state, tone]) => (
                      <Badge key={state} tone={tone}>{t(`counts.${state}`, { count: batch.counts[state] })}</Badge>
                    ))}
                  </span>
                </Link>
              </li>
            ))}
          </ul>
        </Card>
      )}
      {data && data.total > PAGE && (
        <div className="mt-3 flex justify-end gap-2">
          <Button size="sm" disabled={!offset} onClick={() => setOffset(Math.max(0, offset - PAGE))}>
            {t("previous")}
          </Button>
          <Button size="sm" disabled={offset + PAGE >= data.total} onClick={() => setOffset(offset + PAGE)}>
            {t("next")}
          </Button>
        </div>
      )}
    </>
  );
}
