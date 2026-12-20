/**
 * Step 5 — A call to your own phone.
 *
 * The call is real: it goes through the same gate and dialer as any other and
 * rings an actual handset. Only a verified phone can be called by a new
 * workspace, so the page offers that one instead of asking for a number.
 */

"use client";

import { useSearchParams } from "next/navigation";
import { Suspense } from "react";
import { ArrowRight, PhoneCall } from "lucide-react";

import { IndianNumberNotice } from "@/components/IndianNumberNotice";
import { FunnelPage } from "@/components/funnel/Steps";
import { Button, ButtonLink, ErrorState, Spinner } from "@/components/ui";
import { myPhone, useCallMyPhone } from "@/features/first-steps";
import { api } from "@/lib/api";
import { useAsync } from "@/lib/hooks";

function TrialInner() {
  const agentId = useSearchParams().get("agent");
  const { data, error, reload } = useAsync(
    async () => (agentId ? { agent: await api.agents.get(agentId), phone: await myPhone() } : null),
    [agentId],
  );
  const call = useCallMyPhone("Could not place the call.");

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
      lede="A real call to your own phone, from our shared number. You play the customer."
    >
      <div className="space-y-6">
        <IndianNumberNotice />

        {!data ? (
          error ? <ErrorState message={error} onRetry={reload} /> : <Spinner className="mx-auto" />
        ) : !data.phone ? (
          <div className="rounded-xl border border-[var(--border)] p-5">
            <p className="text-sm text-[var(--text-muted)]">
              Verify your phone first. A short call reads you a code, and then your agent can ring it.
            </p>
            <ButtonLink href="/personal/settings" variant="primary" className="mt-4">
              Verify my phone
            </ButtonLink>
          </div>
        ) : call.calling ? (
          <div role="status" className="rounded-xl border border-[var(--accent)]/40 bg-[var(--accent-soft)] p-5">
            <p className="text-sm text-[var(--text)]">
              Calling {data.phone} now. {data.agent.name} should ring within a few seconds.
            </p>
          </div>
        ) : (
          <Button variant="primary" loading={call.busy} onClick={() => call.start(agentId, data.phone!)}>
            <PhoneCall aria-hidden className="h-4 w-4" /> Call {data.phone}
          </Button>
        )}

        {call.error && <p role="alert" className="text-sm text-[var(--danger)]">{call.error}</p>}

        <div className="flex justify-end pt-6">
          <ButtonLink href="/" variant={call.calling ? "primary" : "ghost"}>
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
