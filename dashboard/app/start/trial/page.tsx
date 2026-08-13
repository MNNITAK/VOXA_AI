/**
 * Step 5 — Phone trial.
 *
 * The call placed here is real: it goes through the same launcher as production
 * traffic and rings an actual handset.
 *
 * The *meter* is not real. There is no credits or quota system yet (Milestone
 * B), so the balance below is presentational and nothing enforces it — a
 * visitor could place unlimited calls. That is fine for a demo and unacceptable
 * for a public URL, so the enforcement point is marked in the code rather than
 * left to be rediscovered:
 *
 *   1. grant minutes on first sign-in, expiring 24h after first use
 *   2. check the balance in `services.calls.launch`, beside `_require_ready` —
 *      the same "refuse before dialling" position, for the same reason
 *   3. debit `Call.duration_s` in `services.calls.finalise`
 *
 * Step 2 is the one that matters. Enforcing in the UI only means anyone who
 * finds the API dials for free.
 */

"use client";

import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { Suspense, useEffect, useState } from "react";
import { ArrowRight, PhoneCall } from "lucide-react";

import { FunnelPage } from "@/components/funnel/Steps";
import { Button, Field, Input, Spinner } from "@/components/ui";
import { api } from "@/lib/api";
import type { Agent } from "@/lib/types";

/** Presentational only — see the note at the top of this file. */
const TRIAL_MINUTES = 10;

function TrialInner() {
  const agentId = useSearchParams().get("agent");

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
        <Link href="/start/build">
          <Button>Build one first</Button>
        </Link>
      </FunnelPage>
    );
  }

  return (
    <FunnelPage
      step="trial"
      title="Let it call your phone"
      lede={`${TRIAL_MINUTES} minutes on us, from a shared number. Your own number comes next.`}
    >
      <div className="space-y-6">
        <div className="flex items-center justify-between rounded-xl border border-[var(--border)] bg-[var(--surface-1)] px-5 py-4">
          <span className="text-sm text-[var(--text-muted)]">Trial balance</span>
          <span className="font-mono text-sm text-[var(--text)]">
            {TRIAL_MINUTES}:00 remaining
          </span>
        </div>

        <Field label="Your number" hint="Include the country code.">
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
          <Link href={`/start/buy?agent=${agentId}`}>
            <Button variant={placed ? "primary" : "ghost"}>
              Get a number
              <ArrowRight className="ml-1.5 h-4 w-4" />
            </Button>
          </Link>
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
