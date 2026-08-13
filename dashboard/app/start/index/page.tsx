/**
 * Step 7 — Full index. Post-paywall.
 *
 * Nothing behind this yet: there is no crawler, chunker, embedding store or
 * retrieval path (Milestone C). The compose file already pulls
 * `pgvector/pgvector:pg16`, so the database half is ready and the application
 * half is not.
 *
 * Presented as work in progress rather than a finished feature, because this is
 * the screen a customer reaches immediately *after* paying — the one place in
 * the funnel where overstating what exists turns into a refund.
 */

"use client";

import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { Suspense } from "react";
import { FileSearch, Globe, Layers } from "lucide-react";

import { FunnelPage } from "@/components/funnel/Steps";
import { Button, Spinner } from "@/components/ui";

const STAGES = [
  {
    icon: Globe,
    title: "Crawl",
    body: "Every page on your site, followed and fetched.",
  },
  {
    icon: Layers,
    title: "Chunk and embed",
    body: "Split into passages and stored as vectors in pgvector.",
  },
  {
    icon: FileSearch,
    title: "Retrieve mid-call",
    body: "The agent quotes your actual prices and policies instead of improvising.",
  },
];

function IndexInner() {
  const agentId = useSearchParams().get("agent");

  return (
    <FunnelPage
      step="index"
      wide
      title="Index your whole site"
      lede="The deep crawl that turns a well-briefed agent into one that knows your business line by line."
    >
      <div className="grid gap-4 sm:grid-cols-3">
        {STAGES.map(({ icon: Icon, title, body }) => (
          <div
            key={title}
            className="rounded-xl border border-[var(--border)] bg-[var(--surface-1)] p-5"
          >
            <Icon className="h-5 w-5 text-[var(--text-dim)]" />
            <h2 className="mt-3 text-sm font-medium text-[var(--text)]">{title}</h2>
            <p className="mt-1.5 text-sm leading-relaxed text-[var(--text-muted)]">{body}</p>
          </div>
        ))}
      </div>

      <div className="mt-8 rounded-xl border border-dashed border-[var(--border-strong)] p-6 text-center">
        <p className="text-sm text-[var(--text-muted)]">
          Retrieval is not built yet. The database already carries the pgvector
          extension; the crawler, chunker and retrieval path are the remaining
          work.
        </p>
      </div>

      <div className="mt-12 flex items-center justify-center gap-3">
        {agentId && (
          <Link href={`/try/${agentId}`}>
            <Button variant="ghost">Talk to my agent again</Button>
          </Link>
        )}
        <Link href="/">
          <Button>Open the dashboard</Button>
        </Link>
      </div>
    </FunnelPage>
  );
}

export default function FullIndexPage() {
  return (
    <Suspense fallback={<Spinner className="mx-auto mt-32" />}>
      <IndexInner />
    </Suspense>
  );
}
