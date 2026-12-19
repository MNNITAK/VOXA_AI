"use client";

import { SignOutButton } from "@clerk/nextjs";
import { useTranslations } from "next-intl";

import { LanguageSwitch } from "@/components/layout/LanguageSwitch";
import { Button } from "@/components/ui";

const REASONS = { signup_closed: "closed", signup_limit: "limit" } as const;

export type SignupRefusal = keyof typeof REASONS;

export const isSignupRefusal = (code: string | null): code is SignupRefusal =>
  code !== null && code in REASONS;

/** Signed in with Google, but the API did not make an account. */
export function SignupRefused({ code, onRetry }: { code: SignupRefusal; onRetry: () => void }) {
  const t = useTranslations("signupRefused");
  const reason = REASONS[code];
  return (
    <main className="flex min-h-dvh flex-col items-center justify-center gap-6 px-4 py-10">
      <title>{`${t(`${reason}.title`)} · Voxa AI`}</title>
      <div role="alert" className="max-w-md text-center">
        <h1 className="text-2xl font-semibold tracking-tight">{t(`${reason}.title`)}</h1>
        <p className="mt-3 text-sm leading-relaxed text-[var(--text-muted)]">{t(`${reason}.body`)}</p>
      </div>
      <div className="flex flex-wrap justify-center gap-3">
        <Button variant="primary" onClick={onRetry}>
          {t("retry")}
        </Button>
        <SignOutButton redirectUrl="/start">
          <Button>{t("signOut")}</Button>
        </SignOutButton>
      </div>
      <LanguageSwitch />
    </main>
  );
}
