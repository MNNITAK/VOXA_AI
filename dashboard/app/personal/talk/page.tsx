"use client";

/**
 * Talk to your own assistant over the internet, without a phone call. A call
 * from the signed-in owner to their own assistant gets their personal tools and
 * needs no PIN (`services.calls.start_web_call`).
 */

import { useTranslations } from "next-intl";

import { CallPanel } from "@/components/voice/CallPanel";
import { ErrorState, Spinner } from "@/components/ui";
import { personal } from "@/features/p1.api";
import { useAsync } from "@/lib/hooks";

export default function TalkPage() {
  const t = useTranslations("app.talk");
  const { data: profile, error, reload } = useAsync(() => personal.profile(), []);

  return (
    <div className="mx-auto flex max-w-xl flex-col items-center pt-4 text-center">
      <title>{t("title")}</title>
      <h1 className="talk-title text-2xl font-bold tracking-tight">{t("title")}</h1>
      <p className="mt-2 text-sm leading-relaxed text-[var(--text-muted)]">{t("body")}</p>
      <div className="mt-10 w-full">
        {error ? (
          <ErrorState message={error} onRetry={reload} />
        ) : !profile ? (
          <Spinner className="mx-auto" />
        ) : profile.personal_agent_id ? (
          <CallPanel agentId={profile.personal_agent_id} agentName="Voxa" />
        ) : (
          <p className="text-[var(--text-muted)]">{t("noAssistant")}</p>
        )}
      </div>
    </div>
  );
}
