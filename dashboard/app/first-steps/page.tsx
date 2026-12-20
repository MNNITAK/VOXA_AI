"use client";

import { useTranslations } from "next-intl";

import { IndianNumberNotice } from "@/components/IndianNumberNotice";
import { PageHeader } from "@/components/layout/Shell";
import { Card, ErrorState, Skeleton } from "@/components/ui";
import { FirstSteps, useFirstSteps } from "@/features/first-steps";
import { useSession } from "@/lib/session";

export default function FirstStepsPage() {
  const t = useTranslations("home.start");
  const { me, settled, error, reload } = useSession();
  const steps = useFirstSteps(me);
  const failed = error ?? steps.error;

  return (
    <>
      <PageHeader title={t("title")} description={t("description")} />
      <div className="max-w-3xl space-y-5">
        {steps.data ? (
          <FirstSteps state={steps.data} />
        ) : settled && failed ? (
          <Card>
            <ErrorState
              message={failed}
              onRetry={() => {
                reload();
                steps.reload();
              }}
            />
          </Card>
        ) : (
          <Skeleton className="h-72" />
        )}
        <IndianNumberNotice />
      </div>
    </>
  );
}
