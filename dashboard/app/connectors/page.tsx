"use client";

import { useTranslations } from "next-intl";
import { useState } from "react";

import { Activity } from "@/components/connectors/Activity";
import { Permissions } from "@/components/connectors/Permissions";
import { Services } from "@/components/connectors/Services";
import { PageHeader } from "@/components/layout/Shell";
import { Card, ErrorState, Skeleton, Tabs } from "@/components/ui";
import { connectors } from "@/features/p2.api";
import { useAsync } from "@/lib/hooks";

const TABS = ["services", "permissions", "activity"] as const;

export default function ConnectorsPage() {
  const t = useTranslations("p2");
  const title = useTranslations("nav.items")("connectors");
  const [tab, setTab] = useState<string>(TABS[0]);
  const { data, loading, error, reload } = useAsync(() => connectors.list(), []);

  return (
    <>
      <PageHeader title={title} description={t("description")} />
      <div className="max-w-4xl space-y-4">
        <Tabs
          tabs={TABS.map((id) => ({ id, label: t(`tabs.${id}`) }))}
          active={tab}
          onChange={setTab}
        />
        {!data ? (
          loading ? (
            <Skeleton className="h-48" />
          ) : (
            <Card>
              <ErrorState message={error ?? ""} onRetry={reload} />
            </Card>
          )
        ) : tab === "services" ? (
          <Services all={data} reload={reload} />
        ) : tab === "permissions" ? (
          <Permissions all={data} reload={reload} />
        ) : (
          <Activity all={data} />
        )}
      </div>
    </>
  );
}
