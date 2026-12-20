/** Public. The short version, and the way to the two full texts. */

import type { Metadata } from "next";
import { getTranslations } from "next-intl/server";

import { LegalPage, Points } from "@/components/legal/LegalPage";

export async function generateMetadata(): Promise<Metadata> {
  const t = await getTranslations("legal");
  return { title: `${t("title")} · Voxa AI` };
}

export default async function Page() {
  const t = await getTranslations("legal");
  return (
    <LegalPage title={t("title")} intro={t("intro")}>
      <h2 className="mt-8 text-sm font-semibold">{t("inShort")}</h2>
      <Points points={(["a", "b", "c", "d", "e"] as const).map((point) => t(`points.${point}`))} />
    </LegalPage>
  );
}
