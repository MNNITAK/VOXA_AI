/**
 * Step 3 — Browser demo.
 *
 * The agent built one screen ago, talking, before any card has been asked for.
 * "Continue" only appears once a call has actually happened: skipping straight
 * past the demo is the one path that makes the rest of the funnel pointless.
 */

"use client";

import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { Suspense, useState } from "react";
import { ArrowRight } from "lucide-react";

import { FunnelPage } from "@/components/funnel/Steps";
import { CallPanel } from "@/components/voice/CallPanel";
import { ButtonLink, ErrorState, Spinner } from "@/components/ui";
import { api } from "@/lib/api";
import { useAsync } from "@/lib/hooks";

function DemoInner() {
  const agentId = useSearchParams().get("agent");
  const { data: agent, error, reload } = useAsync(
    async () => (agentId ? api.agents.get(agentId) : null),
    [agentId],
  );
  const [hasCalled, setHasCalled] = useState(false);

  if (!agentId) {
    return (
      <FunnelPage step="demo" title="No agent yet">
        <ButtonLink href="/start/build">Build one first</ButtonLink>
      </FunnelPage>
    );
  }

  if (!agent && error) {
    return (
      <FunnelPage step="demo" title="Say hello">
        <ErrorState message={error} onRetry={reload} />
      </FunnelPage>
    );
  }

  return (
    <FunnelPage
      step="demo"
      wide
      title={agent ? `Say hello to ${agent.name}` : "Say hello"}
      lede="This is your agent, live. Talk over it mid-sentence — it will stop and listen, the same as it does on a real call."
    >
      {agent ? (
        <CallPanel
          agentId={agentId}
          agentName={agent.name}
          onEnded={() => setHasCalled(true)}
        />
      ) : (
        <Spinner className="mx-auto" />
      )}

      <div className="mt-12 flex justify-center">
        {hasCalled ? (
          <ButtonLink href={`/start/configure?agent=${agentId}`}>
            Tune it
            <ArrowRight className="ml-1.5 h-4 w-4" />
          </ButtonLink>
        ) : (
          <Link
            href={`/start/configure?agent=${agentId}`}
            className="text-sm text-[var(--text-dim)] underline-offset-4 hover:underline"
          >
            Skip for now
          </Link>
        )}
      </div>
    </FunnelPage>
  );
}

export default function DemoPage() {
  // useSearchParams needs a suspense boundary in the app router.
  return (
    <Suspense fallback={<Spinner className="mx-auto mt-32" />}>
      <DemoInner />
    </Suspense>
  );
}
