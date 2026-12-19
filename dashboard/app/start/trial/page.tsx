/**
 * Step 5 — Phone trial.
 *
 * The call placed here is real: it goes through the same launcher as any other
 * and rings an actual handset. Limits belong to the API, so none are shown here.
 */

"use client";

import { useSearchParams } from "next/navigation";
import { useTranslations } from "next-intl";
import { Suspense, useEffect, useState } from "react";
import { ArrowRight, PhoneCall } from "lucide-react";

import { BetaNumberNotice, isForeign } from "@/components/BetaNumberNotice";
import { FunnelPage } from "@/components/funnel/Steps";
import { Button, ButtonLink, Field, Input, Spinner } from "@/components/ui";
import { api } from "@/lib/api";
import type { Agent } from "@/lib/types";

function TrialInner() {
  const agentId = useSearchParams().get("agent");
  const beta = useTranslations("beta");

  const [agent, setAgent] = useState<Agent | null>(null);
  const [phone, setPhone] = useState("+91");
  const [placed, setPlaced] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (agentId) api.agents.get(agentId).then(setAgent).catch(() => {});
  }, [agentId]);

  const call = async () => {
    if (!agentId) return;
    setBusy(true);
    setError(null);
    try {
      await api.calls.create({ agent_id: agentId, phone_number: phone.trim() });
      setPlaced(true);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Could not place the call.");
    } finally {
      setBusy(false);
    }
  };

  if (!agentId) {
    return (
      <FunnelPage step="trial" title="No agent yet">
        <ButtonLink href="/start/build">Build one first</ButtonLink>
      </FunnelPage>
    );
  }

  return (
    <FunnelPage
      step="trial"
      title="Let it call your phone"
      lede="A real call to a real phone, from our shared number."
    >
      <div className="space-y-6">
        <BetaNumberNotice />

        <Field label="Your number" hint="Include the country code."
          error={isForeign(phone) ? beta("numberWarning") : undefined}>
          <Input
            value={phone}
            onChange={setPhone}
            placeholder="+91 98765 43210"
          />
        </Field>

        {error && <p className="text-sm text-[var(--danger)]">{error}</p>}

        {placed ? (
          <div className="rounded-xl border border-[var(--accent)]/40 bg-[var(--accent-soft)] p-5">
            <p className="text-sm text-[var(--text)]">
              Calling {phone} now — {agent?.name ?? "your agent"} should ring
              within a few seconds.
            </p>
          </div>
        ) : (
          <Button onClick={call} disabled={busy || phone.trim().length < 8}>
            {busy ? <Spinner /> : <PhoneCall className="h-4 w-4" />}
            <span className="ml-2">Call me now</span>
          </Button>
        )}

        <div className="flex justify-end pt-6">
          <ButtonLink href="/" variant={placed ? "primary" : "ghost"}>
            Open my dashboard
            <ArrowRight className="ml-1.5 h-4 w-4" />
          </ButtonLink>
        </div>
      </div>
    </FunnelPage>
  );
}

export default function TrialPage() {
  return (
    <Suspense fallback={<Spinner className="mx-auto mt-32" />}>
      <TrialInner />
    </Suspense>
  );
}
