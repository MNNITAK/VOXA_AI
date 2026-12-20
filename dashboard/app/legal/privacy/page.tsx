/** Public. The text states what the code does: change it together with the code. */

import type { Metadata } from "next";
import { getTranslations } from "next-intl/server";

import { LegalText } from "@/components/legal/LegalPage";

export async function generateMetadata(): Promise<Metadata> {
  const t = await getTranslations("legal");
  return { title: `${t("privacy.title")} · Voxa AI` };
}

export default function Page() {
  return <LegalText doc="privacy" />;
}
