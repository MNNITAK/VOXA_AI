"use client";

/**
 * Home: what Voxa is, what to do first, then the business at a glance.
 *
 * The steps are ticked from real data (`features/first-steps.tsx`).
 */

import { AlarmClock, Headset, PhoneCall } from "lucide-react";
import { useTranslations } from "next-intl";
import type { ReactNode } from "react";

import { LimitNotice } from "@/components/calls/Limits";
import { IndianNumberNotice } from "@/components/IndianNumberNotice";
import { PageHeader } from "@/components/layout/Shell";
import { Badge, ButtonLink, Card, ErrorState, Skeleton } from "@/components/ui";
import { BusinessHome } from "@/features/b5.home";
import { FirstSteps, doneSteps, useFirstSteps } from "@/features/first-steps";
import { useSession } from "@/lib/session";
import { useStored } from "@/lib/storage";

export default function HomePage() {
  const t = useTranslations("home");
  const { me, settled, error: sessionError, reload: reloadSession } = useSession();
  const steps = useFirstSteps(me);
  const [hidden, setHidden] = useStored("voxa:home:start-hidden");

  const firstName = me?.user?.name?.trim().split(/\s+/)[0];
  const data = me ? steps.data : null;
  const finished = data !== null && doneSteps(data) === 4;

  return (
    <>
      <PageHeader
        title={firstName ? t("titleNamed", { name: firstName }) : t("title")}
        description={t("description")}
      />

      <div className="space-y-5">
        <LimitNotice />
        {(steps.loading && !steps.data) || !settled ? (
          <Skeleton className="h-56" />
        ) : !data ? (
          <Card>
            <ErrorState
              message={sessionError ?? steps.error ?? ""}
              onRetry={() => {
                reloadSession();
                steps.reload();
              }}
            />
          </Card>
        ) : finished && hidden ? (
          <ButtonLink href="/first-steps" size="sm" variant="ghost">
            {t("start.show")}
          </ButtonLink>
        ) : (
          <FirstSteps state={data} onHide={finished ? () => setHidden("1") : undefined} />
        )}

        {data && <BusinessHome />}

        <div className="grid gap-4 lg:grid-cols-2">
          <Product
            icon={<Headset aria-hidden className="h-5 w-5" />}
            title={t("products.businessTitle")}
            body={t("products.businessBody")}
            points={(["a", "b", "c"] as const).map((k) => t(`products.businessPoints.${k}`))}
            status={<Badge tone="ok">{t("products.ready")}</Badge>}
            action={<ButtonLink href="/agents">{t("products.businessCta")}</ButtonLink>}
          />
          <Product
            icon={<AlarmClock aria-hidden className="h-5 w-5" />}
            title={t("products.personalTitle")}
            body={t("products.personalBody")}
            points={(["a", "b", "c"] as const).map((k) => t(`products.personalPoints.${k}`))}
            status={<Badge tone="ok">{t("products.ready")}</Badge>}
            action={<ButtonLink href="/personal">{t("products.personalCta")}</ButtonLink>}
          />
        </div>

        <IndianNumberNotice />
      </div>
    </>
  );
}

function Product({
  icon,
  title,
  body,
  points,
  status,
  action,
}: {
  icon: ReactNode;
  title: string;
  body: string;
  points: string[];
  status: ReactNode;
  action?: ReactNode;
}) {
  return (
    <Card className="flex flex-col">
      <div className="flex items-center gap-2.5">
        <span className="text-[var(--accent)]">{icon}</span>
        <h2 className="text-base font-semibold tracking-tight">{title}</h2>
        <span className="ml-auto">{status}</span>
      </div>
      <p className="mt-2 text-sm leading-relaxed text-[var(--text-muted)]">{body}</p>
      <ul className="mb-5 mt-4 space-y-2 text-sm">
        {points.map((point) => (
          <li key={point} className="flex items-start gap-2.5">
            <PhoneCall aria-hidden className="mt-1 h-3 w-3 shrink-0 text-[var(--text-dim)]" />
            {point}
          </li>
        ))}
      </ul>
      {action && <div className="mt-auto">{action}</div>}
    </Card>
  );
}
