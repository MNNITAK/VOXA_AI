"use client";

import { useTranslations } from "next-intl";
import { useEffect, useRef, useState } from "react";

import { PageHeader } from "@/components/layout/Shell";
import { ButtonLink, Card, Spinner } from "@/components/ui";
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
  const t = useTranslations("p2.callback");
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
      : Promise.reject(new Error(t("incomplete")));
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
          message: error instanceof Error ? error.message : t("failed"),
        }),
    );
  }, [t]);

  return (
    <>
      <PageHeader title={t("title")} />
      <Card className="p-5 text-sm">
        {outcome === null ? (
          <p role="status" className="flex items-center gap-2">
            <Spinner /> {t("finishing")}
          </p>
        ) : outcome.ok ? (
          <div role="status" className="space-y-2">
            <p>{t("connected", { names: outcome.connected.join(", ") })}</p>
            {outcome.declined.length > 0 && (
              <p>{t("declined", { names: outcome.declined.join(", ") })}</p>
            )}
            <ButtonLink href={outcome.back}>{t("continue")}</ButtonLink>
          </div>
        ) : (
          <div className="space-y-3">
            <p role="alert">{outcome.message}</p>
            <ButtonLink href="/connectors">{t("back")}</ButtonLink>
          </div>
        )}
      </Card>
    </>
  );
}
