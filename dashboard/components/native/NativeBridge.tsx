"use client";

/**
 * Makes the website behave like an app inside the Android shell: status bar,
 * back button, vibration on taps, an offline screen and the return from sign-in
 * in Chrome. Renders nothing and does nothing in a browser.
 */

import { WifiOff } from "lucide-react";
import { useTranslations } from "next-intl";
import { useRouter } from "next/navigation";
import { useEffect, useState } from "react";

import { inApp, keepTicket, plugin, takeSignInState, tap } from "@/lib/native";

/** The launch link stays the same for the app's whole life; it is used once. */
const LAUNCH_SEEN = "voxa.launch.seen";

type Listener = { remove: () => void | Promise<void> };
type AppPlugin = {
  addListener: (event: string, handler: (data: never) => void) => Promise<Listener>;
  getLaunchUrl: () => Promise<{ url?: string } | undefined>;
  minimizeApp: () => Promise<void>;
};

export function NativeBridge() {
  const router = useRouter();
  const t = useTranslations("app");
  const [offline, setOffline] = useState(false);

  useEffect(() => {
    if (!inApp()) return;
    document.documentElement.classList.add("in-app");
    const cleanups: Array<() => void> = [];

    plugin<{ setStyle: (o: { style: string }) => Promise<void>; setBackgroundColor: (o: { color: string }) => Promise<void> }>(
      "StatusBar",
    )
      ?.setStyle({ style: "DARK" })
      .catch(() => {});
    plugin<{ setBackgroundColor: (o: { color: string }) => Promise<void> }>("StatusBar")
      ?.setBackgroundColor({ color: "#0d0f14" })
      .catch(() => {});
    plugin<{ hide: (o?: { fadeOutDuration?: number }) => Promise<void> }>("SplashScreen")
      ?.hide({ fadeOutDuration: 200 })
      .catch(() => {});

    const app = plugin<AppPlugin>("App");

    /** `voxa://signin?ticket=…&state=…`, from the sign-in tab in Chrome. */
    const openLink = (url?: string) => {
      if (!url?.startsWith("voxa://signin")) return;
      const params = new URL(url.replace("voxa://", "https://app.invalid/")).searchParams;
      const ticket = params.get("ticket");
      plugin<{ close: () => Promise<void> }>("Browser")?.close().catch(() => {});
      if (!ticket || !takeSignInState(params.get("state"))) {
        router.replace("/app");
        return;
      }
      keepTicket(ticket);
      router.replace("/app/ticket");
    };

    if (app) {
      app
        .getLaunchUrl()
        .then((launch) => {
          if (!launch?.url || sessionStorage.getItem(LAUNCH_SEEN) === launch.url) return;
          sessionStorage.setItem(LAUNCH_SEEN, launch.url);
          openLink(launch.url);
        })
        .catch(() => {});
      app
        .addListener("appUrlOpen", ((data: { url: string }) => openLink(data.url)) as (d: never) => void)
        .then((l) => cleanups.push(() => void l.remove()));
      app
        .addListener("backButton", ((data: { canGoBack: boolean }) => {
          // Open dialogs close on Escape; the back button should do the same.
          if (document.querySelector("[aria-modal='true']")) {
            document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
            return;
          }
          if (data.canGoBack && window.location.pathname !== "/personal") history.back();
          else app.minimizeApp().catch(() => {});
        }) as (d: never) => void)
        .then((l) => cleanups.push(() => void l.remove()));
    }

    // A light tap for every button and link, as apps do.
    const onTap = (event: Event) => {
      const target = (event.target as Element | null)?.closest("button, a, [role='button'], [role='tab']");
      if (target && !(target as HTMLButtonElement).disabled) tap("LIGHT");
    };
    document.addEventListener("click", onTap, { capture: true });
    cleanups.push(() => document.removeEventListener("click", onTap, { capture: true }));

    const update = () => setOffline(!navigator.onLine);
    update();
    window.addEventListener("online", update);
    window.addEventListener("offline", update);
    cleanups.push(() => {
      window.removeEventListener("online", update);
      window.removeEventListener("offline", update);
    });

    return () => cleanups.forEach((cleanup) => cleanup());
  }, [router]);

  if (!offline) return null;
  return (
    <div role="alert" className="fixed inset-0 z-[100] flex flex-col items-center justify-center gap-4 bg-[var(--bg)] px-8 text-center">
      <span className="grid h-16 w-16 place-items-center rounded-2xl bg-[var(--surface-2)]">
        <WifiOff aria-hidden className="h-7 w-7 text-[var(--text-muted)]" />
      </span>
      <p className="text-xl font-semibold">{t("offlineTitle")}</p>
      <p className="max-w-xs text-sm leading-relaxed text-[var(--text-muted)]">{t("offlineBody")}</p>
      <button
        type="button"
        onClick={() => navigator.onLine && window.location.reload()}
        className="mt-2 inline-flex min-h-12 items-center justify-center rounded-full bg-[var(--accent)] px-6 font-semibold text-white"
      >
        {t("retry")}
      </button>
    </div>
  );
}
