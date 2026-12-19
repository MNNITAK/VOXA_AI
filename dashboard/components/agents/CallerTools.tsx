"use client";

/**
 * B7: which connector tools an agent may use with callers, and within which
 * limits. The server enforces all of it again on every use.
 */

import Link from "next/link";
import { useTranslations } from "next-intl";
import type { ReactNode } from "react";

import { Card, CardHeader, ErrorState, Field, Input, Select, Skeleton, Toggle, cx } from "@/components/ui";
import { connectors, type Connector } from "@/features/p2.api";
import { useAsync } from "@/lib/hooks";
import type { CallerActions } from "@/lib/types";

/** In the order shown. Google Sheets comes later. */
const ACTIONS = [
  { id: "booking", connector: "gcal", tools: ["appointment.find_times", "appointment.book"] },
  { id: "payment", connector: "razorpay_links", tools: ["payment_link.create"] },
  { id: "weather", connector: "weather", tools: ["weather.forecast"] },
  { id: "flight", connector: "flight", tools: ["flight.status"] },
] as const;

const LENGTHS = [10, 15, 20, 30, 45, 60, 90, 120];
const MAX_RUPEES = 100_000;

const DEFAULTS: CallerActions = {
  booking_days: [0, 1, 2, 3, 4, 5],
  booking_opens: "10:00",
  booking_closes: "18:00",
  booking_minutes: 30,
  bookings_per_day: 20,
  payment_description: "",
  payment_limit_rupees: null,
};

export function CallerTools({
  allowed,
  actions: stored,
  onAllowed,
  onActions,
}: {
  allowed: string[];
  /** Missing in agents saved before there were any. */
  actions: CallerActions | undefined;
  onAllowed: (tools: string[]) => void;
  onActions: (actions: CallerActions) => void;
}) {
  const t = useTranslations("b7");
  const { data, loading, error, reload } = useAsync(() => connectors.list(), []);
  const actions = stored ?? DEFAULTS;
  const set = (change: Partial<CallerActions>) => onActions({ ...actions, ...change });

  const webhooks = (data?.find((c) => c.id === "webhook")?.accounts ?? []).flatMap((a) =>
    a.tools.filter((tool) => !tool.personal && tool.tier !== "money").map(() => a.label),
  );

  return (
    <Card className="mb-4">
      <CardHeader title={t("title")} subtitle={t("subtitle")} />
      {!data ? (
        loading ? (
          <Skeleton className="h-40" />
        ) : (
          <ErrorState message={error ?? ""} onRetry={reload} />
        )
      ) : (
        <ul className="divide-y">
          {ACTIONS.map(({ id, connector: connectorId, tools }) => {
            const connector = data.find((c) => c.id === connectorId);
            const on = tools.every((name) => allowed.includes(name));
            // Not offered on this platform, and nothing to switch off.
            if (!connector && !on) return null;
            const rest = allowed.filter((name) => !(tools as readonly string[]).includes(name));
            return (
              <li key={id} className="space-y-3 py-4 first:pt-0 last:pb-0">
                <Toggle
                  label={t(`${id}.title`)}
                  hint={t(`${id}.hint`)}
                  checked={on}
                  onChange={(wanted) => onAllowed(wanted ? [...rest, ...tools] : rest)}
                />
                {on && <Missing connector={connector} tools={tools} />}
                {on && id === "booking" && <Booking actions={actions} onChange={set} />}
                {on && id === "payment" && <Limit actions={actions} onChange={set} />}
              </li>
            );
          })}
          <li className="pt-4 text-xs leading-relaxed text-[var(--text-muted)]">{t("always")}</li>
          {webhooks.length > 0 && (
            <li className="pt-4 text-xs leading-relaxed text-[var(--text-dim)]">
              {t("webhooks", { names: webhooks.join(", ") })}
            </li>
          )}
        </ul>
      )}
    </Card>
  );
}

/** Why a switched-on action would not work yet. */
function Missing({ connector, tools }: { connector: Connector | undefined; tools: readonly string[] }) {
  const t = useTranslations("b7");
  const account = connector?.accounts[0];
  const name = connector?.name ?? "";

  let reason: ReactNode = null;
  if (!account || account.status === "pending") reason = t("connectFirst", { name });
  else if (account.needs_reconnect) reason = t("reconnectFirst", { name });
  else if (account.tools.some((tool) => tools.includes(tool.name) && tool.mode === "never")) reason = t("never");
  if (!reason) return null;

  return (
    <p role="status" className="text-xs leading-relaxed text-[var(--warn)]">
      {reason}{" "}
      <Link href="/connectors" className="underline">
        {t("openConnectors")}
      </Link>
    </p>
  );
}

type Edit = { actions: CallerActions; onChange: (change: Partial<CallerActions>) => void };

const minutesOf = (time: string) => Number(time.slice(0, 2)) * 60 + Number(time.slice(3));

function Booking({ actions, onChange }: Edit) {
  const t = useTranslations("b7");
  const { booking_days: days, booking_opens: opens, booking_closes: closes, booking_minutes: length } = actions;
  const room = minutesOf(closes) - minutesOf(opens) >= length;
  const lengths = LENGTHS.includes(length) ? LENGTHS : [...LENGTHS, length];

  const toggle = (day: number) => {
    const next = days.includes(day) ? days.filter((d) => d !== day) : [...days, day].sort();
    if (next.length > 0) onChange({ booking_days: next });
  };

  return (
    <div className="space-y-3">
      <div role="group" aria-label={t("days")} className="flex flex-wrap gap-1.5">
        {([0, 1, 2, 3, 4, 5, 6] as const).map((day) => (
          <button
            key={day}
            type="button"
            aria-pressed={days.includes(day)}
            onClick={() => toggle(day)}
            className={cx(
              "rounded-lg border px-2.5 py-1.5 text-xs font-medium transition-colors",
              days.includes(day)
                ? "border-[rgba(99,102,241,0.4)] bg-[var(--accent-soft)]"
                : "text-[var(--text-dim)] hover:text-[var(--text)]",
            )}
          >
            {t(`day.${day}`)}
          </button>
        ))}
      </div>
      <div className="grid gap-3 sm:grid-cols-3">
        {/* A cleared time field is empty; the last good time stays. */}
        <Field label={t("opens")} error={room ? undefined : t("hoursWrong")}>
          <Input type="time" value={opens} onChange={(v) => v && onChange({ booking_opens: v })} />
        </Field>
        <Field label={t("closes")}>
          <Input type="time" value={closes} onChange={(v) => v && onChange({ booking_closes: v })} />
        </Field>
        <Field label={t("minutes")}>
          <Select
            value={String(length)}
            onChange={(v) => onChange({ booking_minutes: Number(v) })}
            options={lengths.map((n) => ({ value: String(n), label: t("minutesValue", { count: n }) }))}
          />
        </Field>
        <Field label={t("perDay")} hint={t("perDayHint")}>
          <Input
            type="number"
            value={String(actions.bookings_per_day)}
            onChange={(v) => onChange({ bookings_per_day: Math.min(200, Math.max(1, Math.floor(Number(v)))) })}
          />
        </Field>
      </div>
    </div>
  );
}

function Limit({ actions, onChange }: Edit) {
  const t = useTranslations("b7");
  return (
    <div className="grid gap-3 sm:grid-cols-2">
      <Field label={t("limit")} hint={t("limitHint")}>
        <Input
          type="number"
          value={actions.payment_limit_rupees === null ? "" : String(actions.payment_limit_rupees)}
          onChange={(v) => {
            const rupees = Math.min(MAX_RUPEES, Math.floor(Number(v)));
            onChange({ payment_limit_rupees: rupees >= 1 ? rupees : null });
          }}
        />
      </Field>
      <Field label={t("about")} hint={t("aboutHint")}>
        <Input
          value={actions.payment_description}
          onChange={(v) => onChange({ payment_description: v.slice(0, 100) })}
        />
      </Field>
    </div>
  );
}
