/**
 * Step 4 — Configure.
 *
 * Deliberately shallow. The full editor already exists at /agents/[id] and is
 * far too much to put in front of someone forty seconds into their first visit;
 * what this step has to prove is only that the agent *is* editable and that a
 * change takes effect immediately. Hence one field that visibly changes the
 * conversation, and a re-test button next to it.
 */

"use client";

import { useSearchParams } from "next/navigation";
import { Suspense, useEffect, useState } from "react";
import { ArrowRight, Check, Upload } from "lucide-react";

import { FunnelPage } from "@/components/funnel/Steps";
import { Button, ButtonLink, ErrorState, Field, Spinner, Textarea } from "@/components/ui";
import { api } from "@/lib/api";
import type { Agent, AgentConfig } from "@/lib/types";

function ConfigureInner() {
  const agentId = useSearchParams().get("agent");

  const [agent, setAgent] = useState<Agent | null>(null);
  const [greeting, setGreeting] = useState("");
  const [saved, setSaved] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!agentId) return;
    api.agents
      .get(agentId)
      .then((a) => {
        setAgent(a);
        setGreeting(a.config.first_message ?? "");
      })
      .catch((cause) => setError(cause instanceof Error ? cause.message : "Could not load."));
  }, [agentId]);

  const save = async () => {
    if (!agent || !agentId) return;
    setBusy(true);
    setError(null);
    try {
      const config: AgentConfig = { ...agent.config, first_message: greeting };
      const updated = await api.agents.update(agentId, { config });
      setAgent(updated);
      setSaved(true);
      setTimeout(() => setSaved(false), 2000);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Could not save.");
    } finally {
      setBusy(false);
    }
  };

  if (!agentId) {
    return (
      <FunnelPage step="configure" title="No agent yet">
        <ButtonLink href="/start/build">Build one first</ButtonLink>
      </FunnelPage>
    );
  }

  return (
    <FunnelPage
      step="configure"
      title="Make it yours"
      lede="Change how it opens a call, then hear the difference straight away. Everything else is in the full editor later."
    >
      {agent ? (
        <div className="space-y-6">
          <Field
            label="Opening line"
            hint="The first thing a caller hears. Keep it short — long greetings get talked over."
          >
            <Textarea
              value={greeting}
              onChange={setGreeting}
              rows={3}
            />
          </Field>

          {error && <p className="text-sm text-[var(--danger)]">{error}</p>}

          <div className="flex flex-wrap items-center gap-3">
            <Button onClick={save} disabled={busy}>
              {saved ? <Check className="h-4 w-4" /> : null}
              <span className={saved ? "ml-1.5" : ""}>{saved ? "Saved" : "Save"}</span>
            </Button>
            <ButtonLink href={`/start/demo?agent=${agentId}`} variant="ghost">Test now — free, in the browser</ButtonLink>
          </div>

          <div className="rounded-xl border border-[var(--border)] p-5">
            <div className="flex items-center gap-2">
              <Upload className="h-4 w-4" />
              <span className="text-sm font-medium">Price lists, FAQs, policies</span>
            </div>
            <p className="mt-2 text-sm text-[var(--text-muted)]">
              Upload them under Knowledge, and the agent answers from them on a call.
            </p>
            <ButtonLink href="/knowledge" size="sm" className="mt-3">Add documents</ButtonLink>
          </div>

          <div className="flex justify-end pt-4">
            <ButtonLink href={`/start/trial?agent=${agentId}`}>
              Let it call your phone
              <ArrowRight className="ml-1.5 h-4 w-4" />
            </ButtonLink>
          </div>
        </div>
      ) : error ? (
        <ErrorState message={error} onRetry={() => window.location.reload()} />
      ) : (
        <Spinner className="mx-auto" />
      )}
    </FunnelPage>
  );
}

export default function ConfigurePage() {
  return (
    <Suspense fallback={<Spinner className="mx-auto mt-32" />}>
      <ConfigureInner />
    </Suspense>
  );
}
