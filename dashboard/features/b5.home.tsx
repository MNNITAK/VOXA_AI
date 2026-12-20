"use client";

/** The business at a glance, on the home page: today, and whom to get back to. */

import { ArrowRight, BarChart3, CalendarCheck, Check, Flame, PhoneCall, PhoneMissed, Radio } from "lucide-react";
import Link from "next/link";
import { useFormatter, useLocale, useTranslations } from "next-intl";
import { useState, type ReactNode } from "react";

import { StatTile } from "@/components/charts";
import {
  Badge, Button, ButtonLink, Card, CardHeader, Dot, ErrorState, Select, Skeleton, Toggle, useToast,
} from "@/components/ui";
import { LOCALE_NAMES } from "@/i18n/locales";
import { api } from "@/lib/api";
import { useAsync } from "@/lib/hooks";

import { business, type Booking, type DigestLanguage, type Home, type Missed } from "./b5.api";

export function BusinessHome() {
  const t = useTranslations("b5");
  const { data, error, reload } = useAsync(business.home, [], { pollMs: 30_000 });

  return (
    <section className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex items-center gap-2">
          <h2 className="text-base font-semibold tracking-tight">{t("home.title")}</h2>
          {data?.demo && <Badge tone="accent">{t("demo")}</Badge>}
        </div>
        {data?.started && (
          <div className="flex flex-wrap gap-2">
            <ButtonLink href="/calls" size="sm">
              <PhoneCall className="h-3.5 w-3.5" /> {t("home.allCalls")}
            </ButtonLink>
            <ButtonLink href="/analytics" size="sm">
              <BarChart3 className="h-3.5 w-3.5" /> {t("home.analytics")}
            </ButtonLink>
          </div>
        )}
      </div>

      <LiveNow />

      {!data ? (
        error ? (
          <Card>
            <ErrorState message={error} onRetry={reload} />
          </Card>
        ) : (
          <Skeleton className="h-64" />
        )
      ) : data.started ? (
        <Glance home={data} onChanged={reload} />
      ) : (
        <NotStarted />
      )}

      {data?.started && <DailySummary />}
    </section>
  );
}

/** A call in progress is the one thing that cannot wait. */
function LiveNow() {
  const t = useTranslations("b5");
  const live = useAsync(() => api.monitor.active(), [], { pollMs: 10_000 });
  if (!live.data?.count) return null;
  return (
    <Card className="border-[rgba(52,211,153,0.28)] bg-[var(--ok-soft)]">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <p className="flex items-center gap-3 text-sm font-medium">
          <Dot tone="ok" pulse /> {t("home.live", { count: live.data.count })}
        </p>
        <ButtonLink href="/monitor" variant="success" size="sm">
          <Radio className="h-3.5 w-3.5" /> {t("home.openMonitor")}
        </ButtonLink>
      </div>
    </Card>
  );
}

function NotStarted() {
  const t = useTranslations("b5.notStarted");
  const steps = [
    { key: "knowledge", href: "/knowledge" },
    { key: "leads", href: "/leads" },
    { key: "numbers", href: "/numbers" },
  ] as const;
  return (
    <Card padded={false}>
      <div className="p-5">
        <h3 className="text-sm font-semibold tracking-tight">{t("title")}</h3>
        <p className="mt-1 max-w-2xl text-sm leading-relaxed text-[var(--text-muted)]">{t("body")}</p>
      </div>
      <ul className="divide-y border-t">
        {steps.map(({ key, href }) => (
          <li key={key} className="flex flex-wrap items-center gap-x-4 gap-y-3 px-5 py-4">
            <div className="min-w-48 flex-1">
              <p className="text-sm font-medium">{t(`${key}.title`)}</p>
              <p className="mt-0.5 text-xs leading-relaxed text-[var(--text-muted)]">{t(`${key}.body`)}</p>
            </div>
            <ButtonLink href={href} size="sm">
              {t(`${key}.action`)}
            </ButtonLink>
          </li>
        ))}
      </ul>
    </Card>
  );
}

function Glance({ home, onChanged }: { home: Home; onChanged: () => void }) {
  const t = useTranslations("b5.home");
  const format = useFormatter();
  const { today, hot_leads: hot, missed, followups, bookings, timezone } = home;
  const when = (iso: string) =>
    format.dateTime(new Date(iso), {
      weekday: "short", day: "numeric", month: "short", hour: "numeric", minute: "2-digit", timeZone: timezone,
    });

  return (
    <>
      <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
        <StatTile
          label={t("today")}
          value={format.number(today.calls)}
          sub={
            today.calls
              ? t("todaySub", { inbound: today.inbound, rang: today.rang, answered: today.answered })
              : t("todayNone")
          }
          icon={<PhoneCall className="h-4 w-4" />}
        />
        <StatTile
          label={t("missed")}
          value={format.number(missed.total)}
          sub={t("missedSub")}
          icon={<PhoneMissed className="h-4 w-4" />}
          tone={missed.total ? "var(--warn)" : undefined}
        />
        <StatTile
          label={t("hot")}
          value={format.number(hot.total)}
          sub={t("hotSub")}
          icon={<Flame className="h-4 w-4" />}
        />
        <StatTile
          label={t("bookings")}
          value={format.number(bookings.total)}
          sub={t("bookingsSub")}
          icon={<CalendarCheck className="h-4 w-4" />}
        />
      </div>

      <div className="grid gap-4 lg:grid-cols-2">
        <List title={t("missed")} subtitle={t("missedHint")} empty={t("missedEmpty")} href="/leads" list={missed}>
          {(item) => <MissedRow key={item.id} item={item} onDone={onChanged} />}
        </List>
        <List title={t("hot")} subtitle={t("hotHint")} empty={t("hotEmpty")} href="/leads" list={hot}>
          {(lead) => (
            <Row key={lead.id} href={`/leads/${lead.id}`} who={lead.name ?? lead.phone} detail={lead.name && lead.phone}>
              <span className="font-semibold tabular-nums">{lead.score}</span>
            </Row>
          )}
        </List>
        <List title={t("followups")} subtitle={t("followupsHint")} empty={t("followupsEmpty")} href="/leads" list={followups}>
          {(item) => (
            <Row
              key={`${item.phone}${item.at}`}
              href={item.lead_id && `/leads/${item.lead_id}`}
              who={item.name ?? item.phone}
              detail={item.name && item.phone}
            >
              {when(item.at)}
            </Row>
          )}
        </List>
        <List title={t("bookings")} subtitle={t("bookingsHint")} empty={t("bookingsEmpty")} href="/leads" list={bookings}>
          {(item) => (
            <Row
              key={`${item.phone}${item.at}${item.lead_id}`}
              href={bookingLink(item)}
              who={item.name ?? item.phone ?? t("someone")}
              detail={item.purpose ?? (item.name && item.phone)}
            >
              {item.at ? when(item.at) : t("noTime")}
            </Row>
          )}
        </List>
      </div>
    </>
  );
}

function bookingLink(item: Booking): string | null {
  if (item.lead_id) return `/leads/${item.lead_id}`;
  return item.call_id && `/calls/${item.call_id}`;
}

function List<T>({
  title, subtitle, empty, href, list, children,
}: {
  title: string;
  subtitle: string;
  empty: string;
  href: string;
  list: { total: number; items: T[] };
  children: (item: T) => ReactNode;
}) {
  const t = useTranslations("b5.home");
  return (
    <Card>
      <CardHeader
        title={title}
        subtitle={subtitle}
        action={
          list.total > list.items.length && (
            <ButtonLink href={href} size="sm" variant="ghost">
              {t("more", { count: list.total - list.items.length })} <ArrowRight aria-hidden className="h-3 w-3" />
            </ButtonLink>
          )
        }
      />
      {list.items.length ? (
        <ul className="-mx-2 divide-y">{list.items.map(children)}</ul>
      ) : (
        <p className="py-4 text-sm leading-relaxed text-[var(--text-muted)]">{empty}</p>
      )}
    </Card>
  );
}

function Row({
  href, who, detail, children, action,
}: {
  href: string | null;
  who: string;
  detail?: ReactNode;
  children?: ReactNode;
  action?: ReactNode;
}) {
  const content = (
    <>
      <span className="min-w-0 flex-1">
        <span className="block truncate text-sm font-medium">{who}</span>
        {detail && <span className="block truncate text-xs text-[var(--text-muted)]">{detail}</span>}
      </span>
      <span className="shrink-0 text-right text-xs tabular-nums text-[var(--text-muted)]">{children}</span>
    </>
  );
  const shape = "flex min-w-0 flex-1 items-center gap-3 rounded-lg px-2 py-2.5";
  return (
    <li className="flex items-center gap-1">
      {href ? (
        <Link href={href} className={`${shape} transition-colors hover:bg-[var(--surface-2)]`}>
          {content}
        </Link>
      ) : (
        <div className={shape}>{content}</div>
      )}
      {action}
    </li>
  );
}

function MissedRow({ item, onDone }: { item: Missed; onDone: () => void }) {
  const t = useTranslations("b5.home");
  const toast = useToast();
  const [saving, setSaving] = useState(false);
  const promised = item.reason === "callback";

  const done = async () => {
    setSaving(true);
    try {
      await business.callbackDone(item.id);
      onDone();
    } catch (error) {
      toast(error instanceof Error ? error.message : String(error), "danger");
    } finally {
      setSaving(false);
    }
  };

  return (
    <Row
      href={promised ? item.call_id && `/calls/${item.call_id}` : `/leads/${item.id}`}
      who={item.name ?? item.phone ?? t("someone")}
      detail={item.question ?? (item.name && item.phone)}
      action={
        promised && (
          <Button size="sm" variant="ghost" loading={saving} onClick={done}>
            <Check aria-hidden className="h-3.5 w-3.5" /> {t("calledBack")}
          </Button>
        )
      }
    >
      <Badge tone={promised ? "warn" : "neutral"}>{t(`reasons.${item.reason}`)}</Badge>
    </Row>
  );
}

function DailySummary() {
  const t = useTranslations("b5.digest");
  const toast = useToast();
  const locale = useLocale() as DigestLanguage;
  const { data, reload } = useAsync(business.digest, []);
  if (!data) return null;

  const save = async (enabled: boolean, language: DigestLanguage) => {
    try {
      await business.setDigest({ enabled, language });
      toast(enabled ? t("on", { time: data.at }) : t("off"), "ok");
      reload();
    } catch (error) {
      toast(error instanceof Error ? error.message : String(error), "danger");
    }
  };
  const to = [t("dashboard"), data.telegram && "Telegram", data.email && t("email")].filter(Boolean).join(", ");

  return (
    <Card>
      <Toggle
        checked={data.enabled}
        // Switched on again, it is in the language the owner reads now.
        onChange={(on) => save(on, on ? locale : data.language)}
        label={t("title")}
        hint={t("hint", { time: data.at, timezone: data.timezone })}
      />
      {data.enabled && (
        <div className="mt-3 flex flex-wrap items-center gap-x-4 gap-y-2 border-t pt-3 text-xs text-[var(--text-muted)]">
          <span>{t("to", { list: to })}</span>
          <span className="ml-auto w-36">
            <Select
              label={t("language")}
              value={data.language}
              onChange={(language) => save(true, language as DigestLanguage)}
              options={Object.entries(LOCALE_NAMES).map(([value, label]) => ({ value, label }))}
            />
          </span>
        </div>
      )}
    </Card>
  );
}
