/** Public. A placeholder until the owner supplies the text (docs/HUMAN_TODO.md). */

import type { Metadata } from "next";
import Link from "next/link";
import { getTranslations } from "next-intl/server";

import { LanguageSwitch } from "@/components/layout/LanguageSwitch";
import { Badge } from "@/components/ui";

export async function generateMetadata(): Promise<Metadata> {
  const t = await getTranslations("legal");
  return { title: `${t("title")} · Voxa AI` };
}

export default async function LegalPage() {
  const t = await getTranslations("legal");
  return (
    <main className="mx-auto min-h-dvh max-w-2xl px-5 py-12 sm:py-20">
      <div className="mb-10 flex flex-wrap items-center justify-between gap-4 text-sm">
        <Link href="/start" className="font-semibold">
          Voxa AI
        </Link>
        <LanguageSwitch />
      </div>
      <Badge tone="warn">{t("status")}</Badge>
      <h1 className="mt-3 text-2xl font-semibold tracking-tight">{t("title")}</h1>
      <p className="mt-4 leading-relaxed">{t("intro")}</p>
      <h2 className="mt-8 text-sm font-semibold">{t("meanwhile")}</h2>
      <ul className="mt-3 list-disc space-y-2 pl-5 text-sm leading-relaxed text-[var(--text-muted)]">
        {(["a", "b", "c", "d", "e"] as const).map((point) => (
          <li key={point}>{t(`points.${point}`)}</li>
        ))}
      </ul>
      <h2 className="mt-8 text-sm font-semibold">{t("contactTitle")}</h2>
      <p className="mt-3 text-sm leading-relaxed text-[var(--text-muted)]">{t("contactBody")}</p>
      <Link
        href="/start"
        className="mt-10 inline-block text-sm text-[var(--accent)] underline-offset-4 hover:underline"
      >
        {t("back")}
      </Link>
    </main>
  );
}
