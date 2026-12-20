import Link from "next/link";
import { useTranslations } from "next-intl";
import type { ReactNode } from "react";

import { LanguageSwitch } from "@/components/layout/LanguageSwitch";

/** Frame around Clerk's widget, so sign-in looks like part of the product. */
export function AuthPage({ children }: { children: ReactNode }) {
  const t = useTranslations("auth");
  return (
    <main className="night dawn flex min-h-dvh flex-col items-center justify-center gap-6 px-4 py-10">
      <title>{t("signInTitle")}</title>
      <div className="max-w-sm text-center">
        <h1 className="text-3xl font-bold tracking-tight">{t("signInTitle")}</h1>
        <p className="mt-2 text-sm leading-relaxed text-[var(--text-muted)]">{t("signInBody")}</p>
      </div>
      {/* Clerk follows the colour scheme around it, and its buttons are made for light. */}
      <div className="[color-scheme:light]">{children}</div>
      <div className="flex flex-wrap items-center justify-center gap-x-5 gap-y-3 text-sm text-[var(--text-muted)]">
        <Link href="/start" className="underline-offset-4 hover:text-[var(--text)] hover:underline">
          {t("about")}
        </Link>
        <Link href="/legal/terms" className="underline-offset-4 hover:text-[var(--text)] hover:underline">
          {t("legal")}
        </Link>
        <Link href="/legal/privacy" className="underline-offset-4 hover:text-[var(--text)] hover:underline">
          {t("privacy")}
        </Link>
        <LanguageSwitch />
      </div>
    </main>
  );
}
