"use client";

/**
 * From a new account to a ringing phone: verify it, set a PIN, make an agent, be
 * called by it. Every tick comes from real data.
 */

import { ArrowRight, Check, PhoneCall } from "lucide-react";
import { useTranslations } from "next-intl";
import { useCallback, useEffect, useState, type ReactNode } from "react";

import { Badge, Button, ButtonLink, Card, cx } from "@/components/ui";
import { api } from "@/lib/api";
import { useAsync } from "@/lib/hooks";
import type { Agent, Me } from "@/lib/types";

import { personal } from "./p1.api";

export interface FirstStepsState {
  /** The verified phone that is called. */
  phone: string | null;
  hasPin: boolean;
  hasAgent: boolean;
  /** One that can speak. An agent without a voice service would be silent. */
  agent: Agent | null;
  called: boolean;
  /** Voxa has not yet allowed this workspace to call other people. */
  ownPhoneOnly: boolean;
}

export const doneSteps = (s: FirstStepsState): number =>
  [s.phone, s.hasPin, s.hasAgent, s.called].filter(Boolean).length;

/** The verified phone that reminders and test calls ring. */
export async function myPhone(): Promise<string | null> {
  const mine = (await personal.phones.list()).filter((phone) => phone.verified_at !== null);
  return (mine.find((phone) => phone.is_primary) ?? mine[0])?.e164 ?? null;
}

export function useFirstSteps(me: Me | null) {
  const own = me?.personal_agent_id;
  return useAsync(async (): Promise<FirstStepsState | null> => {
    if (!me) return null;
    const [profile, phone, all, calls] = await Promise.all([
      // Without a signed-in user (local development) there is no profile and no phone.
      me.user ? personal.profile() : null,
      me.user ? myPhone() : null,
      api.agents.list(),
      api.calls.list({ limit: 100 }),
    ]);
    // Everyone starts with a personal assistant. It is not the agent they make.
    const agents = all.filter((agent) => agent.id !== own);
    return {
      phone,
      hasPin: profile?.has_pin ?? false,
      hasAgent: agents.length > 0,
      agent: agents.find((agent) => agent.is_active && agent.ready !== false) ?? null,
      called: calls.items.some(
        (call) =>
          call.direction === "outbound" && call.status === "completed" && call.phone_number === phone &&
          call.agent_id !== own,
      ),
      ownPhoneOnly: me.workspace.trust_level === "sandbox",
    };
  }, [me]);
}

/** Calls my own phone with an agent, and says so if the call was not made. */
export function useCallMyPhone(failed: string) {
  const [callId, setCallId] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const start = useCallback(async (agentId: string, phone: string) => {
    setBusy(true);
    setError(null);
    setCallId(null);
    try {
      setCallId((await api.calls.create({ agent_id: agentId, phone_number: phone })).id);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : failed);
    } finally {
      setBusy(false);
    }
  }, [failed]);

  // The call is only queued by then. A refusal follows within a second or two.
  useEffect(() => {
    if (!callId) return;
    const timer = setTimeout(async () => {
      const call = await api.calls.get(callId).catch(() => null);
      if (call?.status !== "failed") return;
      setCallId(null);
      setError(call.error ?? failed);
    }, 3_000);
    return () => clearTimeout(timer);
  }, [callId, failed]);

  return { start, busy, error, calling: callId !== null };
}

export function FirstSteps({ state, onHide }: { state: FirstStepsState; onHide?: () => void }) {
  const t = useTranslations("home.start");
  const { phone, hasPin, hasAgent, agent, called, ownPhoneOnly } = state;
  const call = useCallMyPhone(t("failed"));
  const done = doneSteps(state);
  // The next thing to do is the one that stands out.
  const next = !phone ? 1 : !hasPin ? 2 : !hasAgent ? 3 : 4;
  const look = (n: number) => (n === next ? "primary" : "secondary");
  const missing = !phone ? "callNeedsPhone" : !hasAgent ? "callNeedsAgent" : !agent ? "callNotReady" : null;

  return (
    <Card padded={false} className="overflow-hidden">
      <div className="flex items-start justify-between gap-4 p-5">
        <div>
          <h2 className="text-base font-semibold tracking-tight">{t("title")}</h2>
          <p className="mt-0.5 text-sm text-[var(--text-muted)]">{t("subtitle")}</p>
        </div>
        <div className="flex shrink-0 items-center gap-2">
          <Badge tone={done === 4 ? "ok" : "neutral"}>{t("progress", { done, total: 4 })}</Badge>
          {onHide && (
            <Button size="sm" variant="ghost" onClick={onHide}>
              {t("hide")}
            </Button>
          )}
        </div>
      </div>

      <ol className="divide-y border-t">
        <Step n={1} done={phone !== null} title={t("phoneTitle")} body={t("phoneBody")}>
          {!phone && <ButtonLink href="/personal/settings" variant={look(1)}>{t("phoneCta")}</ButtonLink>}
        </Step>
        <Step n={2} done={hasPin} title={t("pinTitle")} body={t("pinBody")}>
          {!hasPin && <ButtonLink href="/personal/settings" variant={look(2)}>{t("pinCta")}</ButtonLink>}
        </Step>
        <Step n={3} done={hasAgent} title={t("agentTitle")} body={t("agentBody")}>
          {!hasAgent ? (
            <ButtonLink href="/start/build" variant={look(3)}>{t("agentCta")}</ButtonLink>
          ) : (
            agent && (
              <ButtonLink href={`/try/${agent.id}`}>
                {t("talkCta")} <ArrowRight aria-hidden className="h-3.5 w-3.5" />
              </ButtonLink>
            )
          )}
        </Step>
        <Step n={4} done={called} title={t("callTitle")} body={t("callBody")}>
          {phone && agent ? (
            <div className="flex flex-wrap gap-2">
              <Button
                variant={look(4)}
                loading={call.busy}
                disabled={call.calling}
                onClick={() => call.start(agent.id, phone)}
              >
                <PhoneCall aria-hidden className="h-3.5 w-3.5" /> {t("callCta")}
              </Button>
              {/* The agent's page is where it is chosen to answer. */}
              <ButtonLink href={`/agents/${agent.id}`}>{t("callInCta")}</ButtonLink>
            </div>
          ) : (
            missing && <span className="text-xs text-[var(--text-dim)]">{t(missing)}</span>
          )}
          {(call.calling || call.error) && (
            <p
              role="status"
              className={cx("w-full text-xs", call.error ? "text-[var(--danger)]" : "text-[var(--text-muted)]")}
            >
              {call.error ?? t("calling", { number: phone ?? "" })}
            </p>
          )}
        </Step>
      </ol>

      {ownPhoneOnly && (
        <p className="border-t bg-[var(--surface-2)] px-5 py-4 text-xs leading-relaxed text-[var(--text-muted)]">
          {t("others")}
        </p>
      )}
    </Card>
  );
}

function Step({
  n, done, title, body, children,
}: {
  n: number; done: boolean; title: string; body: string; children?: ReactNode;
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
      {children}
    </li>
  );
}
