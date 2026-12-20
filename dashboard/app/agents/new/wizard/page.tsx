"use client";

/**
 * Describe the business or pick a template, read the draft, let simulated callers
 * try it, publish. Once saved, the agent is in the URL, so the page can be left
 * during a check and opened again.
 *
 * "Saved but not published" is an agent that is switched off: it takes no calls.
 */

import { ArrowLeft, Rocket } from "lucide-react";
import { useTranslations } from "next-intl";
import { useRouter, useSearchParams } from "next/navigation";
import { Suspense, useState } from "react";

import { PageHeader } from "@/components/layout/Shell";
import { Badge, Button, ButtonLink, Card, CardHeader, ErrorState, Skeleton, useToast } from "@/components/ui";
import { builder, useSaveDraft, type Draft, type WizardAnswers } from "@/features/b2.api";
import { QualityCheckPanel } from "@/features/b2.check";
import { BuilderForm } from "@/features/b2.form";
import { AgentReview, DraftNotes, FallbackNotice } from "@/features/b2.review";
import { api } from "@/lib/api";
import { useAsync } from "@/lib/hooks";
import type { Agent } from "@/lib/types";

export default function WizardPage() {
  return (
    <Suspense fallback={<Skeleton className="h-64" />}>
      <Wizard />
    </Suspense>
  );
}

function Wizard() {
  const agentId = useSearchParams().get("agent");
  return agentId ? <Saved key={agentId} agentId={agentId} /> : <NewAgent />;
}

function NewAgent() {
  const t = useTranslations("b2");
  const router = useRouter();
  const toast = useToast();
  const { data: templates, loading, error, reload } = useAsync(() => builder.templates(), []);
  const [draft, setDraft] = useState<Draft | null>(null);
  const [answers, setAnswers] = useState<WizardAnswers | null>(null);
  const [reviewing, setReviewing] = useState(false);
  const [saving, setSaving] = useState(false);
  const saveDraft = useSaveDraft(false);

  const save = async () => {
    if (!draft) return;
    setSaving(true);
    try {
      const agent = await saveDraft(draft.config);
      router.replace(`/agents/new/wizard?agent=${agent.id}`);
    } catch (cause) {
      toast(cause instanceof Error ? cause.message : t("page.saveFailed"), "danger");
      setSaving(false);
    }
  };

  if (loading && !templates) return <Skeleton className="h-64" />;

  return (
    <>
      <PageHeader
        title={t("page.title")}
        description={reviewing ? t("page.reviewLede") : t("page.lede")}
        actions={<ButtonLink href="/agents/new">{t("page.scratch")}</ButtonLink>}
      />
      {!templates ? (
        <Card>
          <ErrorState message={error ?? ""} onRetry={reload} />
        </Card>
      ) : (
        <div className="max-w-3xl">
          {/* Hidden, not removed: going back keeps the answers. */}
          <div hidden={reviewing}>
            <Card>
              <BuilderForm
                templates={templates}
                onDraft={(next, given) => {
                  setAnswers(given);
                  setDraft(next);
                  setReviewing(true);
                }}
              />
            </Card>
          </div>
          {reviewing && draft && (
            <div className="space-y-4">
              <button
                type="button"
                onClick={() => setReviewing(false)}
                className="inline-flex items-center gap-1.5 text-xs text-[var(--text-muted)] hover:text-[var(--text)]"
              >
                <ArrowLeft className="h-3 w-3" /> {t("page.back")}
              </button>
              <FallbackNotice draft={draft} answers={answers} onDraft={setDraft} />
              <DraftNotes notes={draft.fallback ? draft.notes.slice(1) : draft.notes} />
              <Card>
                <AgentReview config={draft.config} onChange={(config) => setDraft({ ...draft, config })} />
                <div className="mt-5 flex items-center justify-between gap-4 border-t border-[var(--border)] pt-4">
                  <p className="text-xs text-[var(--text-dim)]">
                    {t("page.draftsLeft", { count: draft.drafts_left_today })}
                  </p>
                  <Button
                    variant="primary"
                    loading={saving}
                    disabled={!draft.config.name.trim()}
                    onClick={save}
                  >
                    {t("page.saveAndTry")}
                  </Button>
                </div>
              </Card>
            </div>
          )}
        </div>
      )}
    </>
  );
}

function Saved({ agentId }: { agentId: string }) {
  const t = useTranslations("b2");
  const { data, error, reload } = useAsync(() => api.agents.get(agentId), [agentId]);

  if (data) return <Editor initial={data} />;
  return (
    <>
      <PageHeader title={t("page.title")} />
      {error ? (
        <Card>
          <ErrorState message={error} onRetry={reload} />
        </Card>
      ) : (
        <Skeleton className="h-64" />
      )}
    </>
  );
}

function Editor({ initial }: { initial: Agent }) {
  const t = useTranslations("b2");
  const toast = useToast();
  const [agent, setAgent] = useState(initial);
  const [config, setConfig] = useState(initial.config);
  const [busy, setBusy] = useState(false);
  const changed = JSON.stringify(config) !== JSON.stringify(agent.config);

  const update = async (extra: { is_active?: boolean } = {}): Promise<boolean> => {
    if (!changed && extra.is_active === undefined) return true;
    setBusy(true);
    try {
      const saved = await api.agents.update(agent.id, {
        ...extra,
        ...(changed ? { name: config.name, config } : {}),
      });
      setAgent(saved);
      setConfig(saved.config);
      return true;
    } catch (cause) {
      toast(cause instanceof Error ? cause.message : t("page.saveFailed"), "danger");
      return false;
    } finally {
      setBusy(false);
    }
  };

  const publish = async (on: boolean) => {
    if (await update({ is_active: on })) toast(on ? t("page.published") : t("page.unpublished"), "ok");
  };

  return (
    <>
      <PageHeader
        title={agent.name}
        description={agent.is_active ? t("page.liveLede") : t("page.tryLede")}
        actions={
          <>
            <ButtonLink href={`/agents/${agent.id}`}>{t("page.fullEditor")}</ButtonLink>
            {agent.is_active ? (
              <Button loading={busy} onClick={() => publish(false)}>
                {t("page.unpublish")}
              </Button>
            ) : (
              <Button
                variant="primary"
                loading={busy}
                disabled={!config.name.trim()}
                onClick={() => publish(true)}
              >
                <Rocket className="h-3.5 w-3.5" /> {t("page.publish")}
              </Button>
            )}
          </>
        }
      />
      <div className="grid items-start gap-4 lg:grid-cols-2">
        <div className="space-y-4">
          {agent.is_active && (
            <Card>
              <CardHeader title={t("page.next")} subtitle={t("page.nextHint")} />
              <div className="flex flex-wrap gap-2">
                <ButtonLink href={`/start/demo?agent=${agent.id}`}>{t("page.talk")}</ButtonLink>
                <ButtonLink href="/numbers">{t("page.numbers")}</ButtonLink>
              </div>
            </Card>
          )}
          <QualityCheckPanel agentId={agent.id} agentVersion={agent.version} prepare={() => update()} />
        </div>
        <Card>
          <CardHeader
            title={t("page.script")}
            action={
              <Badge tone={agent.is_active ? "ok" : "neutral"}>
                {agent.is_active ? t("page.live") : t("page.notLive")}
              </Badge>
            }
          />
          <AgentReview config={config} onChange={setConfig} />
          <div className="mt-5 flex justify-end border-t border-[var(--border)] pt-4">
            <Button
              variant={changed ? "primary" : "secondary"}
              loading={busy}
              disabled={!changed || !config.name.trim()}
              onClick={() => update()}
            >
              {t("page.save")}
            </Button>
          </div>
        </Card>
      </div>
    </>
  );
}
