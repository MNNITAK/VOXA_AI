"use client";

/** Who answers the Voxa number: for the user's own calls, and for anybody's (admins). */

import { PhoneIncoming, Users } from "lucide-react";
import Link from "next/link";
import { useLocale, useTranslations } from "next-intl";
import { useState } from "react";

import { Badge, Button, Card, CardHeader, Field, Input, Select, useToast } from "@/components/ui";
import { inbound, type Inbound, type OpenLimits, type OpenLine } from "@/features/b8.api";
import { personal, when } from "@/features/p1.api";
import { api } from "@/lib/api";
import { useAsync } from "@/lib/hooks";
import { useSession } from "@/lib/session";

const SETTINGS = "/personal/settings";

/** Runs a request, says how it went, then loads again. */
function useRun(reload: () => void) {
  const t = useTranslations("b8");
  const toast = useToast();
  const [busy, setBusy] = useState(false);
  const run = async (work: () => Promise<unknown>, done: string) => {
    setBusy(true);
    try {
      await work();
      toast(done, "ok");
    } catch (err) {
      toast(err instanceof Error ? err.message : t("failed"), "danger");
    } finally {
      setBusy(false);
      reload();
    }
  };
  return { busy, run };
}

/** The number to call, what to expect, and what stands in the way. */
function HowToCall({ state, chosen }: { state: Inbound; chosen: boolean }) {
  const t = useTranslations("b8.mine");
  return (
    <div className="space-y-1.5 text-sm text-[var(--text-muted)]">
      <p>{state.number ? t("number", { number: state.number }) : t("noNumber")}</p>
      {!state.phone_verified && <p className="text-[var(--warn)]">{t("noPhone")}</p>}
      {chosen && state.unavailable && <p className="text-[var(--warn)]">{t("unavailable")}</p>}
      {chosen && (
        <>
          <p>{t("agentAnswers")}</p>
          <p>{t("star")}</p>
        </>
      )}
    </div>
  );
}

/** In the assistant settings. */
export function WhoAnswersMe({ assistantId }: { assistantId: string | null }) {
  const t = useTranslations("b8.mine");
  const { data: state, reload } = useAsync(() => inbound.get(), []);
  const { data: agents } = useAsync(() => api.agents.list(), []);
  const { busy, run } = useRun(reload);
  if (!state || !agents) return null;

  const options = agents
    .filter((a) => a.id !== assistantId && (a.is_active || a.id === state.agent_id))
    .map((a) => ({ value: a.id, label: a.name }));
  if (state.agent_id && !options.some((o) => o.value === state.agent_id)) {
    options.push({ value: state.agent_id, label: t("gone") });
  }
  return (
    <Card>
      <CardHeader icon={<PhoneIncoming className="h-4 w-4" />} title={t("title")} subtitle={t("subtitle")} />
      <div className="space-y-3">
        <Field label={t("who")}>
          <Select
            className="max-w-sm"
            value={state.agent_id ?? ""}
            disabled={busy}
            onChange={(id) => void run(() => inbound.choose(id || null), t("saved"))}
            options={[{ value: "", label: t("assistant") }, ...options]}
          />
        </Field>
        <HowToCall state={state} chosen={state.agent_id !== null} />
      </div>
    </Card>
  );
}

/** On an agent's page. Nothing for the personal assistant itself. */
export function AgentCalls({ agentId }: { agentId: string }) {
  const { isAdmin } = useSession();
  const { data: profile } = useAsync(() => personal.profile(), []);
  if (!profile || profile.personal_agent_id === agentId) return null;
  return (
    <div className="mb-4 space-y-4">
      <AnswersMe agentId={agentId} />
      {isAdmin && <AnswersAnyone agentId={agentId} />}
    </div>
  );
}

function AnswersMe({ agentId }: { agentId: string }) {
  const t = useTranslations("b8");
  const { data: state, reload } = useAsync(() => inbound.get(), []);
  const { busy, run } = useRun(reload);
  if (!state) return null;
  const chosen = state.agent_id === agentId;
  return (
    <Card>
      <CardHeader
        icon={<PhoneIncoming className="h-4 w-4" />}
        title={t(chosen ? "agent.on" : "agent.title")}
        subtitle={t("mine.subtitle")}
        action={
          <Button
            variant={chosen ? "secondary" : "primary"}
            loading={busy}
            onClick={() => void run(() => inbound.choose(chosen ? null : agentId), t("mine.saved"))}
          >
            {t(chosen ? "agent.back" : "agent.use")}
          </Button>
        }
      />
      <HowToCall state={state} chosen={chosen} />
      <p className="mt-1.5 text-sm text-[var(--text-muted)]">
        {chosen && `${t("agent.switchBack")} `}
        <Link href={SETTINGS} className="underline">
          {t("agent.settings")}
        </Link>
      </p>
    </Card>
  );
}

const DEFAULTS: OpenLimits = { calls_per_caller: 3, calls_per_day: 30, minutes_per_day: 60, usd_per_day: 2 };

function AnswersAnyone({ agentId }: { agentId: string }) {
  const t = useTranslations("b8.open");
  const { data: line, error, reload } = useAsync(() => inbound.line(), []);
  const { busy, run } = useRun(reload);
  const close = (
    <Button variant="danger" disabled={busy} onClick={() => void run(() => inbound.close(), t("stopped"))}>
      {t("stop")}
    </Button>
  );
  if (!line && !error) return null;
  const on = line?.agent_id === agentId;
  return (
    <Card>
      <CardHeader
        icon={<Users className="h-4 w-4" />}
        title={
          <span className="inline-flex items-center gap-2">
            {t("title")} <Badge tone={on ? "warn" : "neutral"}>{t(on ? "on" : "off")}</Badge>
          </span>
        }
        subtitle={t("subtitle")}
        action={(on || error) && close}
      />
      {error ? (
        <p className="text-sm text-[var(--danger)]">{error}</p>
      ) : (
        line && (
          <OpenForm
            key={line.until}
            line={line}
            on={on}
            busy={busy}
            onOpen={(body) =>
              (on || confirm(t("confirm"))) && void run(() => inbound.open({ ...body, agent_id: agentId }), t("started"))
            }
          />
        )
      )}
    </Card>
  );
}

function OpenForm({
  line,
  on,
  busy,
  onOpen,
}: {
  line: OpenLine;
  on: boolean;
  busy: boolean;
  onOpen: (body: OpenLimits & { hours: number }) => void;
}) {
  const t = useTranslations("b8.open");
  const locale = useLocale();
  const limits = line.limits ?? DEFAULTS;
  const [form, setForm] = useState({
    hours: "24",
    calls_per_caller: String(limits.calls_per_caller),
    calls_per_day: String(limits.calls_per_day),
    minutes_per_day: String(limits.minutes_per_day),
    usd_per_day: String(limits.usd_per_day),
  });
  const fields = [
    ["hours", t("hours")],
    ["calls_per_caller", t("callsPerCaller")],
    ["calls_per_day", t("callsPerDay")],
    ["minutes_per_day", t("minutesPerDay")],
    ["usd_per_day", t("usdPerDay")],
  ] as const;
  return (
    <form
      className="space-y-3"
      onSubmit={(event) => {
        event.preventDefault();
        onOpen({
          hours: Number(form.hours),
          calls_per_caller: Number(form.calls_per_caller),
          calls_per_day: Number(form.calls_per_day),
          minutes_per_day: Number(form.minutes_per_day),
          usd_per_day: Number(form.usd_per_day),
        });
      }}
    >
      <div className="space-y-1 text-sm text-[var(--text-muted)]">
        {line.number && <p>{t("number", { number: line.number })}</p>}
        {on && line.until && <p>{t("until", { time: when(line.until, locale) })}</p>}
        {!on && line.agent_id && <p className="text-[var(--warn)]">{t("other")}</p>}
        <p>
          {t("today", {
            calls: line.today.calls,
            maxCalls: limits.calls_per_day,
            minutes: Math.ceil(line.today.minutes),
            maxMinutes: limits.minutes_per_day,
            usd: line.today.usd.toFixed(2),
            maxUsd: limits.usd_per_day.toFixed(2),
          })}
        </p>
      </div>
      <div className="grid gap-3 sm:grid-cols-3 lg:grid-cols-5">
        {fields.map(([key, label]) => (
          <Field key={key} label={label}>
            <Input type="number" value={form[key]} onChange={(v) => setForm({ ...form, [key]: v })} />
          </Field>
        ))}
      </div>
      <Button type="submit" variant="primary" loading={busy} disabled={fields.some(([key]) => !(Number(form[key]) > 0))}>
        {t(on ? "save" : "start")}
      </Button>
    </form>
  );
}
