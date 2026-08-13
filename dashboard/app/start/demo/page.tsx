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
import { Suspense, useEffect, useState } from "react";
import { ArrowRight } from "lucide-react";

import { FunnelPage } from "@/components/funnel/Steps";
import { CallPanel } from "@/components/voice/CallPanel";
import { Button, Spinner } from "@/components/ui";
import { api } from "@/lib/api";
import type { Agent } from "@/lib/types";

function DemoInner() {
  const agentId = useSearchParams().get("agent");
  const [agent, setAgent] = useState<Agent | null>(null);
  const [hasCalled, setHasCalled] = useState(false);

  useEffect(() => {
    if (agentId) api.agents.get(agentId).then(setAgent).catch(() => {});
  }, [agentId]);

  if (!agentId) {
    return (
      <FunnelPage step="demo" title="No agent yet">
        <Link href="/start/build">
          <Button>Build one first</Button>
        </Link>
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
          <Link href={`/start/configure?agent=${agentId}`}>
            <Button>
              Tune it
              <ArrowRight className="ml-1.5 h-4 w-4" />
            </Button>
          </Link>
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
