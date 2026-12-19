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

          {/* No working control until uploads exist: a file picker that
              silently discards the file would be worse. */}
          <div className="rounded-xl border border-dashed border-[var(--border-strong)] p-5">
            <div className="flex items-center gap-2 text-[var(--text-dim)]">
              <Upload className="h-4 w-4" />
              <span className="text-sm font-medium">Upload price lists, FAQs, policies</span>
            </div>
            <p className="mt-2 text-sm text-[var(--text-muted)]">
              Coming during the beta, so the agent can quote from them on a call.
              Until then, put prices and hours in the agent&apos;s context.
            </p>
          </div>

          <div className="flex justify-end pt-4">
            <ButtonLink href={`/start/trial?agent=${agentId}`}>
              Try it on a real phone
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
