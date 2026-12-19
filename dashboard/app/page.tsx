"use client";

/**
 * Home: what Voxa is, what to do first, then the last week once there are calls.
 *
 * The steps are ticked from real data. A step that cannot be done yet is listed
 * apart and labelled, never offered as a button.
 */

import { AlarmClock, ArrowRight, Check, Headset, PhoneCall } from "lucide-react";
import { useTranslations } from "next-intl";
import type { ReactNode } from "react";

import { BetaNumberNotice } from "@/components/BetaNumberNotice";
import { Overview } from "@/components/home/Overview";
import { PageHeader } from "@/components/layout/Shell";
import {
  Badge,
  Button,
  ButtonLink,
  Card,
  ErrorState,
  Skeleton,
  cx,
} from "@/components/ui";
import { api } from "@/lib/api";
import { useAsync } from "@/lib/hooks";
import { useSession } from "@/lib/session";
import { useStored } from "@/lib/storage";
import type { Agent, Call } from "@/lib/types";

/** A browser call the agent joined. Phone calls do not count as trying it here. */
const isBrowserCall = (call: Call) =>
  call.direction === "web" && call.started_at !== null && call.status !== "failed";

export default function HomePage() {
  const t = useTranslations("home");
  const { me, settled, error: sessionError, reload: reloadSession } = useSession();
  const workspace = useAsync(async () => {
    const [agents, calls] = await Promise.all([api.agents.list(), api.calls.list({ limit: 50 })]);
    let talked = calls.items.some(isBrowserCall);
    if (!talked && calls.total > calls.items.length) {
      talked = (await api.calls.list({ limit: 500 })).items.some(isBrowserCall);
    }
    return { agents, calls: calls.total, talked };
  }, []);
  const [hidden, setHidden] = useStored("voxa:home:start-hidden");

  const firstName = me?.user?.name?.trim().split(/\s+/)[0];
  const data = me ? workspace.data : null;
  // Everyone starts with a personal assistant, which is not set up yet.
  const agents = (data?.agents ?? []).filter((agent) => agent.id !== me?.personal_agent_id);
  const started = Boolean(data?.talked && agents.length > 0);

  return (
    <>
      <PageHeader
        title={firstName ? t("titleNamed", { name: firstName }) : t("title")}
        description={t("description")}
      />

      <div className="space-y-5">
        {(workspace.loading && !workspace.data) || !settled ? (
          <Skeleton className="h-56" />
        ) : !data ? (
          <Card>
            <ErrorState
              message={sessionError ?? workspace.error ?? ""}
              onRetry={() => {
                reloadSession();
                workspace.reload();
              }}
            />
          </Card>
        ) : (
          !(started && hidden) && (
            <GettingStarted
              agents={agents}
              talked={data.talked}
              onHide={started ? () => setHidden("1") : undefined}
            />
          )
        )}

        {data && data.calls > 0 && <Overview />}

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
            status={<Badge tone="accent">{t("products.coming")}</Badge>}
            action={<ButtonLink href="/personal">{t("products.personalCta")}</ButtonLink>}
          />
        </div>

        <BetaNumberNotice />
      </div>
    </>
  );
}

function GettingStarted({
  agents,
  talked,
  onHide,
}: {
  agents: Agent[];
  talked: boolean;
  onHide?: () => void;
}) {
  const t = useTranslations("home.start");
  // An agent without provider keys connects to silence, so it is not offered.
  const agent = agents.find((a) => a.is_active && a.ready !== false);
  const created = agents.length > 0;
  const done = Number(created) + Number(talked);

  return (
    <Card padded={false} className="overflow-hidden">
      <div className="flex items-start justify-between gap-4 p-5">
        <div>
          <h2 className="text-base font-semibold tracking-tight">{t("title")}</h2>
          <p className="mt-0.5 text-sm text-[var(--text-muted)]">{t("subtitle")}</p>
        </div>
        <div className="flex shrink-0 items-center gap-2">
          <Badge tone={done === 2 ? "ok" : "neutral"}>{t("progress", { done, total: 2 })}</Badge>
          {onHide && (
            <Button size="sm" variant="ghost" onClick={onHide}>
              {t("hide")}
            </Button>
          )}
        </div>
      </div>

      <ol className="divide-y border-t">
        <Step
          n={1}
          done={created}
          title={t("agentTitle")}
          body={t("agentBody")}
          action={
            <ButtonLink href="/start/build" variant={created ? "secondary" : "primary"}>
              {t("agentCta")}
            </ButtonLink>
          }
        />
        <Step
          n={2}
          done={talked}
          title={t("talkTitle")}
          body={t("talkBody")}
          action={
            agent ? (
              <ButtonLink href={`/try/${agent.id}`} variant={talked ? "secondary" : "primary"}>
                {t("talkCta")} <ArrowRight aria-hidden className="h-3.5 w-3.5" />
              </ButtonLink>
            ) : (
              <span className="text-xs text-[var(--text-dim)]">{t(created ? "talkNotReady" : "talkWait")}</span>
            )
          }
        />
      </ol>

      <div className="border-t bg-[var(--surface-2)] px-5 py-4">
        <h3 className="text-xs font-medium text-[var(--text-muted)]">{t("soonTitle")}</h3>
        <ul className="mt-2 grid gap-x-8 gap-y-3 sm:grid-cols-2">
          <li className="text-sm">
            {t("phoneTitle")}
            <p className="mt-0.5 text-xs leading-relaxed text-[var(--text-muted)]">{t("phoneBody")}</p>
          </li>
          <li className="text-sm">
            {t("demoTitle")}
            <p className="mt-0.5 text-xs leading-relaxed text-[var(--text-muted)]">{t("demoBody")}</p>
          </li>
        </ul>
      </div>
    </Card>
  );
}

function Step({
  n,
  done,
  title,
  body,
  action,
}: {
  n: number;
  done: boolean;
  title: string;
  body: string;
  action: ReactNode;
}) {
  const t = useTranslations("home.start");
  return (
    <li className="flex flex-wrap items-center gap-x-4 gap-y-3 px-5 py-4">
      <span
        className={cx(
          "grid h-7 w-7 shrink-0 place-items-center rounded-full border text-xs font-medium tabular-nums",
          done
            ? "border-transparent bg-[var(--ok-soft)] text-[var(--ok)]"
            : "border-[var(--border-strong)] text-[var(--text-muted)]",
        )}
      >
        {done ? <Check aria-label={t("done")} className="h-3.5 w-3.5" /> : n}
      </span>
      <div className="min-w-48 flex-1">
        <p className="text-sm font-medium">{title}</p>
        <p className="mt-0.5 text-xs leading-relaxed text-[var(--text-muted)]">{body}</p>
      </div>
      {action}
    </li>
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
  action: ReactNode;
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
      <div className="mt-auto">{action}</div>
    </Card>
  );
}
