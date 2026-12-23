"use client";

/**
 * Opened by the Android app in a Chrome tab, because Google refuses sign-in
 * inside an app's WebView. Signs in here as usual, then hands a one-time ticket
 * to the Voxa app package and to no other.
 */

import { SignIn, useAuth } from "@clerk/nextjs";
import { useTranslations } from "next-intl";
import { useSearchParams } from "next/navigation";
import { Suspense, useEffect, useState } from "react";

import { AuthPage } from "@/components/auth/AuthPage";
import { Spinner } from "@/components/ui";
import { handOffUrl } from "@/lib/native";

const STATE = /^[0-9a-f]{48}$/;

function HandOff() {
  const t = useTranslations("app");
  const state = useSearchParams().get("state") ?? "";
  const { isLoaded, isSignedIn } = useAuth();
  const [link, setLink] = useState<string | null>(null);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    if (!isSignedIn || !STATE.test(state)) return;
    let gone = false;
    fetch("/api/app/handoff", { method: "POST", cache: "no-store" })
      .then(async (response) => {
        if (!response.ok) throw new Error(String(response.status));
        const { ticket } = (await response.json()) as { ticket: string };
        if (gone) return;
        const url = handOffUrl(ticket, state);
        setLink(url);
        window.location.href = url;
      })
      .catch(() => !gone && setFailed(true));
    return () => {
      gone = true;
    };
  }, [isSignedIn, state]);

  if (!STATE.test(state)) {
    return <Message title={t("startInApp")} />;
  }
  if (!isLoaded) return <Spinner className="mx-auto" />;
  if (!isSignedIn) {
    const back = `/app/sign-in?state=${state}`;
    return (
      <AuthPage>
        <SignIn routing="hash" forceRedirectUrl={back} signUpForceRedirectUrl={back} />
      </AuthPage>
    );
  }
  return (
    <Message title={failed ? t("handoffFailed") : t("returning")}>
      {link && (
        <a
          href={link}
          className="mt-6 inline-flex min-h-12 items-center justify-center rounded-full bg-[var(--sun)] px-6 font-semibold text-[var(--sun-ink)]"
        >
          {t("openApp")}
        </a>
      )}
      {failed && (
        <button
          type="button"
          onClick={() => window.location.reload()}
          className="mt-6 inline-flex min-h-12 items-center justify-center rounded-full border px-6 font-semibold"
        >
          {t("retry")}
        </button>
      )}
    </Message>
  );
}

function Message({ title, children }: { title: string; children?: React.ReactNode }) {
  return (
    <main className="night dawn flex min-h-dvh flex-col items-center justify-center px-6 text-center">
      <h1 className="text-2xl font-bold tracking-tight">{title}</h1>
      {children}
    </main>
  );
}

export default function AppSignInPage() {
  return (
    <Suspense fallback={<Spinner className="mx-auto mt-24" />}>
      <HandOff />
    </Suspense>
  );
}
