"use client";

import { useTranslations } from "next-intl";

import { PageHeader } from "@/components/layout/Shell";
import { ButtonLink } from "@/components/ui";

export default function NotFound() {
  const t = useTranslations();
  return (
    <>
      <PageHeader title={t("errors.notFoundTitle")} description={t("errors.notFoundBody")} />
      <ButtonLink href="/">{t("common.backHome")}</ButtonLink>
    </>
  );
}
