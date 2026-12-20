/** The frame of the public legal pages. Server only: it reads a setting. */

import Link from "next/link";
import { getTranslations } from "next-intl/server";
import type { ReactNode } from "react";

import { LanguageSwitch } from "@/components/layout/LanguageSwitch";

/** One of the two texts. They are kept in `messages/`, as lists. */
export type LegalDoc = "terms" | "privacy";

export async function LegalPage({ title, intro, children }: { title: string; intro: string; children: ReactNode }) {
  const t = await getTranslations("legal");
  const email = process.env.LEGAL_CONTACT_EMAIL?.trim();
  return (
    <main className="mx-auto min-h-dvh max-w-2xl px-5 py-12 sm:py-20">
      <div className="mb-10 flex flex-wrap items-center justify-between gap-4 text-sm">
        <Link href="/start" className="font-semibold">
          Voxa AI
        </Link>
        <LanguageSwitch />
      </div>
      <h1 className="text-2xl font-semibold tracking-tight">{title}</h1>
      <p className="mt-4 leading-relaxed">{intro}</p>
      {children}
      <h2 className="mt-8 text-sm font-semibold">{t("contactTitle")}</h2>
      <p className="mt-3 text-sm leading-relaxed text-[var(--text-muted)]">
        {email ? t("contactEmail", { email }) : t("contactNone")}
      </p>
      <nav className="mt-10 flex flex-wrap gap-x-5 gap-y-3 text-sm text-[var(--accent)]">
        <Link href="/legal/terms" className="underline-offset-4 hover:underline">{t("terms.title")}</Link>
        <Link href="/legal/privacy" className="underline-offset-4 hover:underline">{t("privacy.title")}</Link>
        <Link href="/start" className="underline-offset-4 hover:underline">{t("back")}</Link>
      </nav>
    </main>
  );
}

export async function LegalText({ doc }: { doc: LegalDoc }) {
  const t = await getTranslations("legal");
  const sections = t.raw(`${doc}.sections`) as Array<{ title: string; points: string[] }>;
  return (
    <LegalPage title={t(`${doc}.title`)} intro={t(`${doc}.intro`)}>
      {sections.map((section) => (
        <section key={section.title}>
          <h2 className="mt-8 text-sm font-semibold">{section.title}</h2>
          <Points points={section.points} />
        </section>
      ))}
    </LegalPage>
  );
}

export function Points({ points }: { points: string[] }) {
  return (
    <ul className="mt-3 list-disc space-y-2 pl-5 text-sm leading-relaxed text-[var(--text-muted)]">
      {points.map((point) => (
        <li key={point}>{point}</li>
      ))}
    </ul>
  );
}
