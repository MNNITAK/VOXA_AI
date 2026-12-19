"use client";

import { useTranslations } from "next-intl";
import { useEffect } from "react";

import { PageHeader } from "@/components/layout/Shell";
import { Button, ButtonLink } from "@/components/ui";

export default function PageError({ error, reset }: { error: Error; reset: () => void }) {
  const t = useTranslations();

  useEffect(() => {
    console.error(error);
  }, [error]);

  return (
    <div role="alert">
      <PageHeader title={t("errors.crashTitle")} description={t("errors.crashBody")} />
      <div className="flex gap-2">
        <Button variant="primary" onClick={reset}>
          {t("common.retry")}
        </Button>
        <ButtonLink href="/">{t("common.backHome")}</ButtonLink>
      </div>
    </div>
  );
}
