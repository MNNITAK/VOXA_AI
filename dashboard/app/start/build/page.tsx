/**
 * Step 2 — Build. The first screen after the gate.
 *
 * Its only job is to hand a new person a working agent while they are still
 * interested: describe the business or pick a template, look the draft over, and
 * go on to talk to it. Simulated callers and the rest of the settings are under
 * Agents (/agents/new/wizard), not something to meet forty seconds in.
 *
 * Readiness is checked before handing off. An agent whose chains have no
 * credential connects a call and then sits in silence, and doing that to
 * someone in the first minute of their first visit is worse than telling them
 * plainly — the same rule the launcher and inbound resolution already hold.
 */

"use client";

import { useTranslations } from "next-intl";
import { useRouter } from "next/navigation";
import { useState } from "react";
import { ArrowRight, TriangleAlert } from "lucide-react";

import { SignupRefused, isSignupRefusal } from "@/components/auth/SignupRefused";
import { FunnelPage } from "@/components/funnel/Steps";
import { Button, ButtonLink, Spinner } from "@/components/ui";
import { builder, useSaveDraft, type Draft, type WizardAnswers } from "@/features/b2.api";
import { BuilderForm } from "@/features/b2.form";
import { AgentReview, DraftNotes, FallbackNotice } from "@/features/b2.review";
import { useAsync } from "@/lib/hooks";
import { SessionProvider, useSession } from "@/lib/session";
import type { Agent } from "@/lib/types";

export default function BuildPage() {
  const t = useTranslations("b2");
  const router = useRouter();
  const { data: templates, loading, error: loadError, code, reload } = useAsync(() => builder.templates(), []);

  const [draft, setDraft] = useState<Draft | null>(null);
  const [answers, setAnswers] = useState<WizardAnswers | null>(null);
  const [reviewing, setReviewing] = useState(false);
  const [building, setBuilding] = useState(false);
  const saveDraft = useSaveDraft(true);
  const [error, setError] = useState<string | null>(null);
  const [notReady, setNotReady] = useState<Agent | null>(null);

  const build = async () => {
    if (!draft) return;
    setBuilding(true);
    setError(null);
    try {
      const agent = await saveDraft(draft.config);
      // Refuse to walk someone into a demo that cannot speak.
      if (!agent.ready) {
        setNotReady(agent);
        return;
      }
      router.push(`/start/demo?agent=${agent.id}`);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : t("page.saveFailed"));
      setBuilding(false);
    }
  };

  if (loading && !templates) {
    return (
      <FunnelPage step="build" title={t("funnel.title")}>
        <Spinner className="mx-auto" />
      </FunnelPage>
    );
  }

  if (isSignupRefusal(code)) return <SignupRefused code={code} onRetry={reload} />;

  if (!templates) {
    return (
      <FunnelPage step="build" title={t("funnel.loadFailed")} lede={loadError ?? undefined}>
        <Button onClick={reload}>{t("funnel.retry")}</Button>
      </FunnelPage>
    );
  }

  if (notReady) {
    return (
      <SessionProvider>
        <NotReady agent={notReady} />
      </SessionProvider>
    );
  }

  return (
    <FunnelPage
      step="build"
      title={reviewing ? t("funnel.reviewTitle") : t("funnel.title")}
      lede={reviewing ? t("funnel.reviewLede") : t("funnel.lede")}
    >
      <div hidden={reviewing}>
        <BuilderForm
          templates={templates}
          onDraft={(next, given) => {
            setAnswers(given);
            setDraft(next);
            setReviewing(true);
          }}
        />
      </div>
      {reviewing && draft && (
        <div className="space-y-6">
          <FallbackNotice draft={draft} answers={answers} onDraft={setDraft} />
          <DraftNotes notes={draft.fallback ? draft.notes.slice(1) : draft.notes} />
          <AgentReview config={draft.config} onChange={(config) => setDraft({ ...draft, config })} />
          {error && (
            <p role="alert" className="text-sm text-[var(--danger)]">
              {error}
            </p>
          )}
          <div className="flex items-center justify-between border-t border-[var(--border)] pt-6">
            <Button variant="ghost" onClick={() => setReviewing(false)}>
              {t("page.back")}
            </Button>
            <Button variant="primary" loading={building} disabled={!draft.config.name.trim()} onClick={build}>
              {t("funnel.build")}
              <ArrowRight className="ml-1.5 h-4 w-4" />
            </Button>
          </div>
        </div>
      )}
    </FunnelPage>
  );
}

/**
 * The agent exists but has no credential for one of its chains, so the demo
 * would connect to silence. Admins see which key is missing; the platform
 * supplies the keys, so there is nothing for anyone else to fix.
 */
function NotReady({ agent }: { agent: Agent }) {
  const { isAdmin, settled } = useSession();

  if (!settled) {
    return (
      <FunnelPage step="build" title="Building your agent">
        <Spinner className="mx-auto" />
      </FunnelPage>
    );
  }

  if (!isAdmin) {
    return (
      <FunnelPage
        step="build"
        title={`${agent.name} is built, but cannot speak yet`}
        lede="It is saved in your workspace. A voice service we run is not connected, so a call would go quiet. This is on our side: you do not need to do anything, and you can try again later."
      >
        <ButtonLink href="/agents" variant="primary">
          See your agent
        </ButtonLink>
      </FunnelPage>
    );
  }

  return (
    <FunnelPage
      step="build"
      title={`${agent.name} is built, but cannot speak yet`}
      lede="It was created and saved. One part of the voice stack has no key configured, so a call would connect and then go quiet."
    >
      <div className="space-y-6">
        <div className="rounded-xl border border-[var(--warn)]/40 bg-[var(--warn-soft)] p-5">
          <div className="flex items-center gap-2">
            <TriangleAlert className="h-4 w-4 text-[var(--warn)]" />
            <p className="text-sm font-medium text-[var(--text)]">Missing credentials</p>
          </div>
          <ul className="mt-3 space-y-1.5">
            {Object.entries(agent.missing_credentials).map(([modality, providers]) => (
              <li key={modality} className="text-sm text-[var(--text-muted)]">
                <span className="uppercase tracking-wide text-[var(--text-dim)]">{modality}</span>
                {" — "}
                {providers.join(", ")}
              </li>
            ))}
          </ul>
        </div>

        <div className="flex items-center gap-3">
          <ButtonLink href="/credentials" variant="primary">Add a key</ButtonLink>
          <ButtonLink href={`/start/demo?agent=${agent.id}`} variant="ghost">
            Continue anyway
            <ArrowRight className="ml-1.5 h-4 w-4" />
          </ButtonLink>
        </div>
      </div>
    </FunnelPage>
  );
}
