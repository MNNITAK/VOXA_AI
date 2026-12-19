"use client";

import Link from "next/link";
import { useEffect, useRef, useState } from "react";

import { PageHeader } from "@/components/layout/Shell";
import { Card, Spinner } from "@/components/ui";
import { api } from "@/lib/api";

type Outcome =
  | { ok: true; back: string; connected: string[]; declined: string[] }
  | { ok: false; message: string };

/**
 * Where Google, Spotify and others send the browser after sign-in.
 *
 * The connection is finished by a request from this page, so that it happens in
 * the session and browser that started it.
 */
export default function ConnectorCallbackPage() {
  const [outcome, setOutcome] = useState<Outcome | null>(null);
  const started = useRef(false);

  useEffect(() => {
    // The state works once, and development renders run effects twice.
    if (started.current) return;
    started.current = true;

    const params = new URLSearchParams(window.location.search);
    const state = params.get("state");
    // The code is a credential: keep it out of the history and of Referer headers.
    window.history.replaceState(null, "", window.location.pathname);

    const finish = state
      ? api.connectors.completeOAuth(state, params.get("code"))
      : Promise.reject(new Error("This link is incomplete. Please connect again."));
    finish.then(
      (done) =>
        setOutcome({
          ok: true,
          back: done.redirect_to,
          connected: done.connected,
          declined: done.declined,
        }),
      (error: unknown) =>
        setOutcome({
          ok: false,
          message: error instanceof Error ? error.message : "Connecting failed. Please try again.",
        }),
    );
  }, []);

  return (
    <>
      <PageHeader title="Connect an account" />
      <Card className="p-5 text-sm">
        {outcome === null ? (
          <p role="status" className="flex items-center gap-2">
            <Spinner /> Finishing the connection…
          </p>
        ) : outcome.ok ? (
          <div role="status" className="space-y-2">
            <p>Connected: {outcome.connected.join(", ")}.</p>
            {outcome.declined.length > 0 && (
              <p>
                Not connected, because its permission was left unticked: {outcome.declined.join(", ")}.
                You can connect it later.
              </p>
            )}
            <Link href={outcome.back} className="underline">
              Continue
            </Link>
          </div>
        ) : (
          <p role="alert">{outcome.message}</p>
        )}
      </Card>
    </>
  );
}
