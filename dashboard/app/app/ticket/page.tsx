"use client";

/**
 * Inside the Android app: turns the one-time ticket from Chrome into a session.
 * The ticket arrives in the fragment, which is never sent to a server or logged.
 * `NativeBridge` only sends the app here after checking the sign-in state.
 */

import { useAuth, useSignIn } from "@clerk/nextjs";
import { AudioLines } from "lucide-react";
import { useTranslations } from "next-intl";
import { useRouter } from "next/navigation";
import { useEffect, useRef, useState } from "react";

export default function AppTicketPage() {
  const t = useTranslations("app");
  const router = useRouter();
  const { isLoaded, isSignedIn } = useAuth();
  const { signIn } = useSignIn();
  const started = useRef(false);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    if (!isLoaded || started.current) return;
    started.current = true;
    const ticket = new URLSearchParams(window.location.hash.slice(1)).get("t");
    // Out of the address bar and the history at once.
    history.replaceState(null, "", "/app/ticket");
    if (isSignedIn) {
      router.replace("/personal");
      return;
    }
    (async () => {
      if (!ticket) throw new Error("no ticket");
      const { error } = await signIn.ticket({ ticket });
      if (error) throw error;
      const done = await signIn.finalize();
      if (done.error) throw done.error;
      router.replace("/personal");
    })().catch(() => setFailed(true));
  }, [isLoaded, isSignedIn, signIn, router]);

  return (
    <main className="night dawn flex min-h-dvh flex-col items-center justify-center gap-6 px-6 text-center">
      <span className="grid h-14 w-14 place-items-center rounded-2xl bg-[var(--sun)] text-[var(--sun-ink)]">
        <AudioLines aria-hidden className={failed ? "h-7 w-7" : "h-7 w-7 animate-pulse"} />
      </span>
      <p className="text-lg font-semibold">{failed ? t("ticketFailed") : t("signingIn")}</p>
      {failed && (
        <button
          type="button"
          onClick={() => router.replace("/app")}
          className="inline-flex min-h-12 items-center justify-center rounded-full bg-[var(--sun)] px-6 font-semibold text-[var(--sun-ink)]"
        >
          {t("retry")}
        </button>
      )}
    </main>
  );
}
