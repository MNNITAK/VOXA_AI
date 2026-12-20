/**
 * Talk to an agent from the browser, standalone.
 *
 * One orb, one transcript, no navigation — a prospect who has to read an
 * interface before speaking has already lost the thread. The call itself lives
 * in `CallPanel`, shared with the funnel's demo step so a fix to one is a fix
 * to both.
 */

"use client";

import Link from "next/link";
import { useTranslations } from "next-intl";
import { use, useEffect, useState } from "react";

import { ActivateButton } from "@/components/agents/ActivateButton";
import { CallPanel } from "@/components/voice/CallPanel";
import { Button, Spinner } from "@/components/ui";
import { api } from "@/lib/api";
import type { Agent } from "@/lib/types";

export default function TryAgentPage({
  params,
}: {
  params: Promise<{ agentId: string }>;
}) {
  const { agentId } = use(params);
  const t = useTranslations("common");
  const b8 = useTranslations("b8");
  const [agent, setAgent] = useState<Agent | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    api.agents
      .get(agentId)
      .then(setAgent)
      .catch((cause) =>
        // Never flatten this to "not found". The overwhelmingly common cause is
        // the control plane not running, and the proxy already says so
        // precisely — replacing that with a guess sends you hunting for a bad
        // agent id instead of starting the API.
        setLoadError(cause instanceof Error ? cause.message : "Could not load this agent."),
      );
  }, [agentId, attempt]);

  if (loadError) {
    return (
      <main className="grid min-h-dvh place-items-center bg-[var(--bg)] px-6">
        <div className="max-w-md space-y-4 text-center">
          <p className="text-sm text-[var(--danger)]">{loadError}</p>
          {/* Retry in place: a reload during a pitch reads as a crash. */}
          <Button
            variant="ghost"
            onClick={() => {
              setLoadError(null);
              setAttempt((n) => n + 1);
            }}
          >
            Try again
          </Button>
        </div>
      </main>
    );
  }

  return (
    <main className="flex min-h-dvh flex-col bg-[var(--bg)] px-6 py-10">
      <title>{`${agent?.name ?? "Agent"} · Voxa AI`}</title>
      <Link
        href="/"
        className="self-start text-sm text-[var(--text-muted)] underline-offset-4 hover:text-[var(--text)] hover:underline"
      >
        ← {t("home")}
      </Link>
      <header className="mx-auto w-full max-w-2xl text-center">
        {agent ? (
          <>
            <h1 className="text-lg font-medium text-[var(--text)]">{agent.name}</h1>
            {agent.description && (
              <p className="mt-1 text-sm text-[var(--text-dim)]">{agent.description}</p>
            )}
          </>
        ) : (
          <Spinner className="mx-auto" />
        )}
      </header>

      <section className="flex flex-1 items-center justify-center py-10">
        {agent && !agent.is_active ? (
          <div className="space-y-4 text-center">
            <p className="text-sm text-[var(--text-muted)]">{b8("off.noWeb")}</p>
            <ActivateButton agent={agent} onActivated={setAgent} />
          </div>
        ) : (
          <CallPanel agentId={agentId} agentName={agent?.name} />
        )}
      </section>
    </main>
  );
}
