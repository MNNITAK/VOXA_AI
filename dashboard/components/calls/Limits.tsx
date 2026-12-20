"use client";

/** Why a call is not made, and how much of today's limits is used. */

import { Gauge, TriangleAlert } from "lucide-react";
import Link from "next/link";
import { useFormatter, useTranslations } from "next-intl";

import { cx } from "@/components/ui";
import { api } from "@/lib/api";
import { money } from "@/lib/format";
import { useAsync } from "@/lib/hooks";
import type { LimitReached, Usage, Why } from "@/lib/types";

const METERS = ["calls", "minutes", "usd"] as const;

const amount = (meter: LimitReached["meter"], value: number) =>
  meter === "usd" ? money(value) : String(Math.round(value * 10) / 10);

/** The sentences for a `Why`: each reason, then the limits behind it. */
export function useWhyLines() {
  const t = useTranslations("b6");
  const l = useTranslations("b8.limits");
  const format = useFormatter();
  const at = (iso: string) => format.dateTime(new Date(iso), { dateStyle: "medium", timeStyle: "short" });
  return (why: Why) => {
    // A code without words here still gets a sentence, and shows itself.
    const known = why.codes.filter((code) => t.has(`reasons.${code}` as "reasons.BUSY"));
    return {
      reasons: known.length
        ? known.map((code) => t(`reasons.${code}` as "reasons.BUSY"))
        : [t("reasons.other", { code: why.codes.join(", ") })],
      limits: why.limits.map((x) =>
        l("used", {
          meter: l(`meters.${x.meter}`), used: amount(x.meter, x.used), limit: amount(x.meter, x.limit),
          time: at(x.resets_at),
        }),
      ),
      retry: why.retry_at && t("why.retryAt", { time: at(why.retry_at) }),
    };
  };
}

export function WhyLines({ why }: { why: Why }) {
  const t = useTranslations("b6");
  const { reasons, limits, retry } = useWhyLines()(why);
  return (
    <div className="space-y-0.5 text-xs leading-relaxed">
      <p className={why.kind === "refused" || why.kind === "failed" ? "text-[var(--danger)]" : "text-[var(--warn)]"}>
        {t(`why.${why.kind}`)}
      </p>
      {[...reasons, ...limits].map((line) => (
        <p key={line} className="text-[var(--text-muted)]">{line}</p>
      ))}
      {retry && <p className="text-[var(--text-dim)]">{retry}</p>}
    </div>
  );
}

/** A call that was or will be stopped, as a box. */
export function WhyBox({ why, className }: { why: Why; className?: string }) {
  return (
    <div
      role="status"
      className={cx("rounded-lg border border-[rgba(251,191,36,0.3)] bg-[var(--warn-soft)] px-3 py-2", className)}
    >
      <WhyLines why={why} />
    </div>
  );
}

/** Calls to one's own phone, and to others if the workspace may make them. */
const phoneClasses = (usage: Usage) => usage.classes.filter((c) => c.id !== "sandbox");

/** "Used today / limit", for next to the buttons that start a call. */
export function UsageToday({ className, refresh }: { className?: string; refresh?: unknown }) {
  const t = useTranslations("b8.limits");
  const classes = useTranslations("usage.classes");
  const { data } = useAsync(() => api.usage.get(), [refresh], { pollMs: 60_000 });
  if (!data) return null;
  return (
    <div className={cx("space-y-1 text-xs text-[var(--text-muted)]", className)}>
      {phoneClasses(data).map((entry) => (
        <p key={entry.id} className="flex flex-wrap items-center gap-x-3 gap-y-0.5">
          <span className="inline-flex items-center gap-1.5">
            <Gauge aria-hidden className="h-3.5 w-3.5" /> {t("today", { what: classes(entry.id) })}
          </span>
          {METERS.map((meter) => {
            const { used, limit } = entry[meter];
            if (limit === null) return null;
            return (
              <span key={meter} className={entry.reached.includes(meter) ? "font-medium text-[var(--danger)]" : undefined}>
                {t(`meters.${meter}`)} {amount(meter, used)} / {amount(meter, limit)}
              </span>
            );
          })}
        </p>
      ))}
    </div>
  );
}

/** On the dashboard, once a limit leaves no room for another call. */
export function LimitNotice({ className }: { className?: string }) {
  const t = useTranslations("b8.limits");
  const classes = useTranslations("usage.classes");
  const format = useFormatter();
  const { data } = useAsync(() => api.usage.get(), [], { pollMs: 60_000 });
  const full = data ? phoneClasses(data).filter((c) => c.reached.length > 0) : [];
  if (!data || !full.length) return null;
  return (
    <div
      role="status"
      className={cx(
        "flex items-start gap-2 rounded-lg border border-[rgba(251,191,36,0.3)] bg-[var(--warn-soft)] px-3 py-2 text-sm",
        className,
      )}
    >
      <TriangleAlert aria-hidden className="mt-0.5 h-4 w-4 shrink-0 text-[var(--warn)]" />
      <div className="space-y-0.5">
        {full.map((entry) => (
          <p key={entry.id}>
            {t("reached", {
              what: classes(entry.id),
              meters: entry.reached
                .map((m) => `${t(`meters.${m}`)} ${amount(m, entry[m].used)} / ${amount(m, entry[m].limit ?? 0)}`)
                .join(", "),
              time: format.dateTime(new Date(data.resets_at), { dateStyle: "medium", timeStyle: "short" }),
            })}
          </p>
        ))}
        <Link href="/account/usage" className="text-xs underline">
          {t("details")}
        </Link>
      </div>
    </div>
  );
}
