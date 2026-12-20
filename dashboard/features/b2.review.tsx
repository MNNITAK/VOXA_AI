"use client";

/** B2: the parts of an agent worth reading before anybody calls it. The rest is in the full editor. */

import { useTranslations } from "next-intl";
import { useState } from "react";

import { Badge, Button, Field, Input, Textarea } from "@/components/ui";
import { ApiError } from "@/lib/api";
import type { AgentConfig } from "@/lib/types";

import { builder, type Draft, type WizardAnswers } from "./b2.api";

export function AgentReview({
  config,
  onChange,
}: {
  config: AgentConfig;
  onChange: (config: AgentConfig) => void;
}) {
  const t = useTranslations("b2");
  const set = (part: Partial<AgentConfig>) => onChange({ ...config, ...part });
  const setFact = (key: string, value: string) =>
    set({ variables: { ...config.variables, [key]: value } });

  return (
    <div className="space-y-4">
      <div className="grid gap-4 sm:grid-cols-2">
        <Field label={t("review.name")} required>
          <Input value={config.name} onChange={(name) => set({ name: name.slice(0, 120) })} />
        </Field>
        <Field label={t("review.business")} hint={t("review.businessHint")}>
          <Input
            value={config.variables.business_name ?? ""}
            onChange={(v) => setFact("business_name", v)}
          />
        </Field>
      </div>
      <Field label={t("review.greeting")} hint={t("review.greetingHint", { variable: "{{business_name}}" })}>
        <Textarea value={config.first_message} onChange={(first_message) => set({ first_message })} rows={2} />
      </Field>
      <Field label={t("review.facts")} hint={t("review.factsHint")}>
        <Textarea
          value={config.variables.business_description ?? ""}
          onChange={(v) => setFact("business_description", v)}
          rows={6}
        />
      </Field>
      <Field label={t("review.hours")}>
        <Input
          value={config.variables.opening_hours ?? ""}
          onChange={(v) => setFact("opening_hours", v)}
        />
      </Field>
      <Field label={t("review.goal")}>
        <Textarea value={config.goal} onChange={(goal) => set({ goal })} rows={2} />
      </Field>
      <Field label={t("review.steps")} hint={t("review.stepsHint")}>
        <Textarea
          value={config.conversation_instructions}
          onChange={(conversation_instructions) => set({ conversation_instructions })}
          rows={10}
        />
      </Field>
      <div>
        <p className="mb-1.5 text-xs font-medium text-[var(--text-muted)]">{t("review.captures")}</p>
        <div className="flex flex-wrap gap-1.5">
          {config.capture_fields.map((f) => {
            const known = `capture.${f.name}` as "capture.caller_name";
            return <Badge key={f.name}>{t.has(known) ? t(known) : f.label}</Badge>;
          })}
        </div>
      </div>
    </div>
  );
}

export function DraftNotes({ notes }: { notes: string[] }) {
  const t = useTranslations("b2");
  if (notes.length === 0) return null;
  return (
    <div className="rounded-xl border border-[rgba(251,191,36,0.3)] bg-[var(--warn-soft)] p-4">
      <p className="text-sm font-medium text-[var(--text)]">{t("review.notes")}</p>
      <ul className="mt-2 list-disc space-y-1 pl-5 text-sm text-[var(--text-muted)]">
        {notes.map((note) => (
          <li key={note}>{note}</li>
        ))}
      </ul>
    </div>
  );
}

/** The standard script instead of one written for the business: says so, and tries again. */
export function FallbackNotice({
  draft,
  answers,
  onDraft,
}: {
  draft: Draft;
  answers: WizardAnswers | null;
  onDraft: (draft: Draft) => void;
}) {
  const t = useTranslations("b2");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  if (!draft.fallback || !answers) return null;
  const again = async () => {
    setBusy(true);
    setError(null);
    try {
      const next = await builder.draft(answers);
      // Another standard script is no reason to lose what was edited.
      if (next.fallback) setError(t("fallback.still"));
      else onDraft(next);
    } catch (cause) {
      setError(cause instanceof ApiError && cause.status === 429 ? t("form.limit") : t("form.failed"));
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className="rounded-xl border border-[rgba(248,113,113,0.3)] bg-[var(--danger-soft)] p-4">
      <p className="text-sm font-medium">{t("fallback.title")}</p>
      <p className="mt-1 text-sm text-[var(--text-muted)]">{draft.notes[0]}</p>
      <div className="mt-3 flex flex-wrap items-center gap-3">
        <Button loading={busy} onClick={() => void again()}>
          {t("fallback.again")}
        </Button>
        <p className="text-xs text-[var(--text-dim)]">{t("fallback.replaces")}</p>
      </div>
      {error && <p role="alert" className="mt-2 text-sm text-[var(--danger)]">{error}</p>}
    </div>
  );
}
