"use client";

import { BarChart3, Coins, PhoneCall, PhoneOutgoing, TrendingUp } from "lucide-react";
import { useFormatter, useTranslations } from "next-intl";
import { useState } from "react";

import { BarList, LineChart, StatTile } from "@/components/charts";
import { PageHeader } from "@/components/layout/Shell";
import { ButtonLink, Card, CardHeader, EmptyState, ErrorState, Select, Skeleton } from "@/components/ui";
import { business, type Analytics } from "@/features/b5.api";
import { TechnicalDetails } from "@/features/b5.technical";
import { money, percent } from "@/lib/format";
import { useAsync } from "@/lib/hooks";

const PERIODS = [7, 14, 30, 90, 365];

export default function AnalyticsPage() {
  const page = useTranslations("pages.analytics");
  const t = useTranslations("b5.analytics");
  const [days, setDays] = useState(30);
  const [demo, setDemo] = useState(false);
  const [technical, setTechnical] = useState(false);
  const { data, loading, error, reload } = useAsync(() => business.analytics({ days, demo }), [days, demo]);

  return (
    <>
      <PageHeader
        title={page("title")}
        description={page("description")}
        actions={
          <>
            <label className="flex cursor-pointer items-center gap-2 text-xs text-[var(--text-muted)]">
              <input type="checkbox" checked={demo} onChange={(e) => setDemo(e.target.checked)} />
              {t("demo")}
            </label>
            <div className="w-44">
              <Select
                label={t("period")}
                value={String(days)}
                onChange={(value) => setDays(Number(value))}
                options={PERIODS.map((count) => ({ value: String(count), label: t("days", { count }) }))}
              />
            </div>
          </>
        }
      />

      {error && !loading ? (
        <Card>
          <ErrorState message={error} onRetry={reload} />
        </Card>
      ) : !data || loading ? (
        <Skeleton className="h-96" />
      ) : data.totals.calls || data.leads ? (
        <Figures data={data} />
      ) : (
        <Card>
          <EmptyState
            icon={<BarChart3 className="h-7 w-7" />}
            title={t("emptyTitle")}
            description={t(demo ? "emptyDemo" : "emptyBody")}
            action={<ButtonLink href="/agents">{t("emptyAction")}</ButtonLink>}
          />
        </Card>
      )}

      <details className="mt-6" onToggle={(e) => setTechnical(e.currentTarget.open)}>
        <summary className="cursor-pointer text-sm font-medium">
          {t("technical")}
          <span className="ml-2 text-xs font-normal text-[var(--text-muted)]">{t("technicalSub")}</span>
        </summary>
        {/* Only once it is open: these queries read far more. */}
        <div className="mt-4">{technical && <TechnicalDetails days={days} />}</div>
      </details>
    </>
  );
}

function Figures({ data }: { data: Analytics }) {
  const t = useTranslations("b5.analytics");
  const format = useFormatter();
  const { totals, leads } = data;
  // A calendar day, whatever the reader's zone.
  const day = (iso: string) =>
    format.dateTime(new Date(`${iso}T00:00:00Z`), { day: "numeric", month: "short", timeZone: "UTC" });
  const hour = (value: number) =>
    format.dateTime(new Date(Date.UTC(2024, 0, 1, value % 24)), { hour: "numeric", timeZone: "UTC" });
  const busiest = data.hours.reduce((best, h) => (h.calls > best.calls ? h : best));
  const rate = (value: number | null) => (value === null ? "—" : percent(value));

  return (
    <>
      <p className="mb-3 text-xs text-[var(--text-muted)]">
        {t("range", { from: day(data.first_day), to: day(data.last_day) })}
      </p>
      <div className="mb-5 grid grid-cols-2 gap-3 lg:grid-cols-4">
        <StatTile
          label={t("answerRate")}
          value={rate(data.answer_rate)}
          sub={totals.rang ? t("answerRateSub", { answered: totals.answered, rang: totals.rang }) : t("noneRang")}
          icon={<PhoneOutgoing className="h-4 w-4" />}
        />
        <StatTile
          label={t("conversion")}
          value={rate(data.conversion)}
          sub={leads ? t("conversionSub", { converted: data.converted, leads }) : t("noLeads")}
          icon={<TrendingUp className="h-4 w-4" />}
        />
        <StatTile
          label={t("costPerLead")}
          value={data.cost_per_lead_usd === null ? "—" : money(data.cost_per_lead_usd)}
          sub={leads ? t("costPerLeadSub", { cost: money(data.cost_usd), leads }) : t("noLeads")}
          icon={<Coins className="h-4 w-4" />}
        />
        <StatTile
          label={t("calls")}
          value={format.number(totals.calls)}
          sub={t("callsSub", { inbound: totals.inbound, minutes: format.number(Math.round(data.minutes)) })}
          icon={<PhoneCall className="h-4 w-4" />}
        />
      </div>

      <div className="grid gap-4 lg:grid-cols-2">
        <Card className="lg:col-span-2">
          <CardHeader title={t("perDay")} subtitle={t("perDaySub")} />
          <LineChart
            labels={data.days.map((d) => day(d.date))}
            series={[
              { label: t("all"), values: data.days.map((d) => d.calls), slot: 0 },
              { label: t("talked"), values: data.days.map((d) => d.answered), slot: 2 },
            ]}
            height={230}
          />
        </Card>
        <Card>
          <CardHeader
            title={t("hours")}
            subtitle={busiest.calls > 0 && t("hoursSub", { from: hour(busiest.hour), to: hour(busiest.hour + 1) })}
          />
          <LineChart
            labels={data.hours.map((h) => hour(h.hour))}
            series={[
              { label: t("all"), values: data.hours.map((h) => h.calls), slot: 0 },
              { label: t("talked"), values: data.hours.map((h) => h.answered), slot: 2 },
            ]}
            height={230}
          />
        </Card>
        <Card>
          <CardHeader title={t("languages")} subtitle={t("languagesSub")} />
          {data.languages.length ? (
            <BarList
              slot={2}
              items={data.languages.slice(0, 8).map((l) => ({
                label: format.displayName(l.language, { type: "language" }) ?? l.language,
                value: l.calls,
              }))}
            />
          ) : (
            <p className="py-4 text-sm text-[var(--text-muted)]">{t("noLanguages")}</p>
          )}
        </Card>
      </div>
    </>
  );
}
