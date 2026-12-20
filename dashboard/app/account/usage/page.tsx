"use client";

/**
 * Usage and limits.
 *
 * `GET /usage` supplies the limits. Until it exists the page says so, and shows
 * the one thing that is known: recorded calls, from analytics.
 */

import { useTranslations } from "next-intl";

import { PageHeader } from "@/components/layout/Shell";
import { Badge, Card, CardHeader, ErrorState, Skeleton, cx } from "@/components/ui";
import { api } from "@/lib/api";
import { compact, money } from "@/lib/format";
import { useAsync } from "@/lib/hooks";
import { useTimeZone, zoneLabel } from "@/lib/timezone";
import type { Usage, UsageMeter } from "@/lib/types";

export default function UsagePage() {
  const t = useTranslations("usage");
  const title = useTranslations("nav.items")("usage");
  const times = useTranslations("time");
  const zone = useTimeZone();
  const usage = useAsync(() => api.usage.get(), []);
  const activity = useAsync(() => api.analytics.overview(7), []);

  return (
    <>
      <PageHeader title={title} description={t("description")} />

      <div className="max-w-4xl space-y-4">
        {usage.loading && !usage.data ? (
          <Skeleton className="h-28" />
        ) : usage.data ? (
          <Limits usage={usage.data} />
        ) : usage.notBuilt ? (
          <Card>
            <h2 className="text-sm font-semibold">{t("notBuiltTitle")}</h2>
            <p className="mt-1 max-w-2xl text-sm leading-relaxed text-[var(--text-muted)]">
              {t("notBuiltBody")}
            </p>
          </Card>
        ) : (
          <Card>
            <ErrorState message={usage.error ?? ""} onRetry={usage.reload} />
          </Card>
        )}

        <Card>
          <CardHeader title={t("activityTitle")} subtitle={t("costNote")} />
          {activity.loading && !activity.data ? (
            <Skeleton className="h-16" />
          ) : !activity.data ? (
            <ErrorState message={activity.error ?? ""} onRetry={activity.reload} />
          ) : (
            <>
              <dl className="grid grid-cols-2 gap-4 sm:grid-cols-4">
                <Figure label={t("callsToday")} value={compact(activity.data.calls_today)} />
                <Figure label={t("calls7")} value={compact(activity.data.calls_total)} />
                <Figure label={t("minutes7")} value={compact(activity.data.total_minutes)} />
                <Figure label={t("cost7")} value={money(activity.data.total_cost)} />
              </dl>
              {activity.data.calls_total === 0 && (
                <p className="mt-4 border-t pt-4 text-xs text-[var(--text-muted)]">{t("noCalls")}</p>
              )}
            </>
          )}
        </Card>

        {zone && (
          <p className="text-xs text-[var(--text-dim)]">
            {times("shownIn", { zone: zoneLabel(zone) })}
          </p>
        )}
      </div>
    </>
  );
}

function Limits({ usage }: { usage: Usage }) {
  const t = useTranslations("usage");
  const resets = new Date(usage.resets_at).toLocaleTimeString(undefined, {
    hour: "2-digit",
    minute: "2-digit",
  });

  return (
    <>
      {usage.dialing_paused && (
        <Card className="border-[rgba(251,191,36,0.3)] bg-[var(--warn-soft)]">
          <p className="text-sm text-[var(--warn)]">{t("paused")}</p>
        </Card>
      )}
      <div className="flex flex-wrap items-center gap-3 text-xs text-[var(--text-muted)]">
        <Badge tone={usage.trust_level === "suspended" ? "danger" : "accent"}>
          {t(`trust.${usage.trust_level}`)}
        </Badge>
        {t("resets", { time: resets })}
      </div>
      <div className="grid gap-4 md:grid-cols-3">
        {usage.classes.map((entry) => (
          <Card key={entry.id}>
            <CardHeader title={t(`classes.${entry.id}`)} subtitle={t(`classes.${entry.id}Hint`)} />
            <div className="space-y-4">
              {(["calls", "minutes", "usd"] as const).map((kind) => (
                <Meter
                  key={kind}
                  label={t(`meters.${kind}`)}
                  meter={entry[kind]}
                  format={kind === "usd" ? (v) => money(v) : (v) => String(Math.round(v * 10) / 10)}
                />
              ))}
            </div>
          </Card>
        ))}
      </div>
    </>
  );
}

function Meter({
  label,
  meter,
  format,
}: {
  label: string;
  meter: UsageMeter;
  format: (value: number) => string;
}) {
  const t = useTranslations("usage");
  const { used, limit } = meter;
  // A limit of zero means "not allowed", not "used up": an empty bar.
  const share = limit ? Math.min(1, used / limit) : 0;

  return (
    <div>
      <div className="flex justify-between gap-3 text-xs">
        <span className="text-[var(--text-muted)]">{label}</span>
        <span className="tabular-nums">
          {limit === null
            ? t("noLimit", { used: format(used) })
            : t("of", { used: format(used), limit: format(limit) })}
        </span>
      </div>
      {limit !== null && (
        <div
          role="meter"
          aria-label={label}
          aria-valuemin={0}
          aria-valuemax={limit}
          aria-valuenow={Math.min(used, limit)}
          className="mt-1.5 h-1.5 overflow-hidden rounded-full bg-[var(--surface-3)]"
        >
          <div
            className={cx(
              "h-full rounded-full",
              share >= 1
                ? "bg-[var(--danger)]"
                : share >= 0.8
                  ? "bg-[var(--warn)]"
                  : "bg-[var(--series-1)]",
            )}
            style={{ width: `${share * 100}%` }}
          />
        </div>
      )}
    </div>
  );
}

function Figure({ label, value }: { label: string; value: string }) {
  return (
    <div>
      <dt className="text-xs text-[var(--text-muted)]">{label}</dt>
      <dd className="mt-1 text-xl font-semibold tabular-nums">{value}</dd>
    </div>
  );
}
