"use client";

/** B2: the questions, from a description in plain words or a template to a draft. */

import { Sparkles } from "lucide-react";
import { useLocale, useTranslations } from "next-intl";
import { useState } from "react";

import { Button, Field, Input, Select, Textarea, cx } from "@/components/ui";
import {
  builder,
  type BuilderTemplate,
  type Draft,
  type Purpose,
  type WizardAnswers,
} from "@/features/b2.api";
import { ApiError } from "@/lib/api";

/** Languages the agent has a voice for, each in its own script. */
const LANGUAGES: Array<[string, string]> = [
  ["hi-IN", "हिन्दी"],
  ["en-IN", "English"],
  ["bn-IN", "বাংলা"],
  ["ta-IN", "தமிழ்"],
  ["te-IN", "తెలుగు"],
  ["mr-IN", "मराठी"],
  ["gu-IN", "ગુજરાતી"],
  ["kn-IN", "ಕನ್ನಡ"],
  ["ml-IN", "മലയാളം"],
  ["pa-IN", "ਪੰਜਾਬੀ"],
  ["or-IN", "ଓଡ଼ିଆ"],
];
const MAX_LANGUAGES = 5;

const chip = (chosen: boolean) =>
  cx(
    "rounded-lg border px-3 py-2 text-sm transition-colors",
    chosen
      ? "border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--text)]"
      : "border-[var(--border)] bg-[var(--surface-1)] text-[var(--text-muted)] hover:text-[var(--text)]",
  );

export function useOwnerLanguage(): "en" | "hi" {
  return useLocale() === "hi" ? "hi" : "en";
}

export function BuilderForm({
  templates,
  onDraft,
}: {
  templates: BuilderTemplate[];
  onDraft: (draft: Draft, answers: WizardAnswers) => void;
}) {
  const t = useTranslations("b2");
  const ownerLanguage = useOwnerLanguage();

  const [template, setTemplate] = useState<BuilderTemplate | null>(null);
  const [purpose, setPurpose] = useState("");
  const [name, setName] = useState("");
  const [about, setAbout] = useState("");
  const [hours, setHours] = useState("");
  const [escalate, setEscalate] = useState("");
  const [spoken, setSpoken] = useState<string[]>(["hi-IN", "en-IN"]);
  const [writing, setWriting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const ready = about.trim() !== "" || (template !== null && name.trim() !== "");
  const purposes = (template ?? templates.find((x) => x.id === "other"))?.purposes ?? [];

  const pick = (next: BuilderTemplate) => {
    const chosen = next.id === template?.id ? null : next;
    setTemplate(chosen);
    if (chosen && !chosen.purposes.includes(purpose as Purpose)) setPurpose("");
  };

  const toggle = (code: string) =>
    setSpoken((now) =>
      now.includes(code)
        ? now.length > 1
          ? now.filter((c) => c !== code)
          : now
        : now.length < MAX_LANGUAGES
          ? [...now, code]
          : now,
    );

  const write = async () => {
    setWriting(true);
    setError(null);
    const answers: WizardAnswers = {
      template_id: template?.id,
      industry: template?.industry,
      purpose: (purpose || undefined) as Purpose | undefined,
      business_name: name,
      about,
      escalate_when: escalate
        .split("\n")
        .map((line) => line.trim().slice(0, 200))
        .filter(Boolean)
        .slice(0, 10),
      working_hours: hours,
      languages: spoken,
      owner_language: ownerLanguage,
    };
    try {
      onDraft(await builder.draft(answers), answers);
    } catch (cause) {
      setError(
        cause instanceof ApiError && cause.status === 429
          ? t("form.limit")
          : cause instanceof Error
            ? cause.message
            : t("form.failed"),
      );
    } finally {
      setWriting(false);
    }
  };

  return (
    <div className="space-y-6">
      <Field label={t("form.about")} hint={t("form.aboutHint")}>
        <Textarea value={about} onChange={setAbout} placeholder={t("form.aboutPlaceholder")} rows={6} />
      </Field>

      <div>
        <p className="mb-2 text-xs font-medium text-[var(--text-muted)]">{t("form.templates")}</p>
        <div className="grid gap-2 sm:grid-cols-2">
          {templates.map((x) => (
            <button
              key={x.id}
              type="button"
              aria-pressed={x.id === template?.id}
              onClick={() => pick(x)}
              className={cx(chip(x.id === template?.id), "text-left")}
            >
              <span className="block font-medium text-[var(--text)]">{t(`templates.${x.id}.name`)}</span>
              <span className="mt-0.5 block text-xs leading-relaxed">{t(`templates.${x.id}.about`)}</span>
            </button>
          ))}
        </div>
      </div>

      <div className="grid gap-4 sm:grid-cols-2">
        <Field label={t("form.name")} required={about.trim() === ""}>
          <Input value={name} onChange={setName} placeholder={t("form.namePlaceholder")} />
        </Field>
        <Field label={t("form.hours")}>
          <Input value={hours} onChange={setHours} placeholder={t("form.hoursPlaceholder")} />
        </Field>
      </div>

      <Field label={t("form.purpose")}>
        <Select
          value={purpose}
          onChange={setPurpose}
          placeholder={t("form.purposeAuto")}
          options={purposes.map((p) => ({ value: p, label: t(`purposes.${p}`) }))}
        />
      </Field>

      <div>
        <p className="mb-2 text-xs font-medium text-[var(--text-muted)]">{t("form.languages")}</p>
        <div className="flex flex-wrap gap-2">
          {LANGUAGES.map(([code, label]) => (
            <button
              key={code}
              type="button"
              aria-pressed={spoken.includes(code)}
              onClick={() => toggle(code)}
              className={chip(spoken.includes(code))}
            >
              {label}
            </button>
          ))}
        </div>
        <p className="mt-1.5 text-xs text-[var(--text-dim)]">
          {t("form.languagesHint", { language: LANGUAGES.find(([c]) => c === spoken[0])?.[1] ?? "" })}
        </p>
      </div>

      <Field label={t("form.escalate")} hint={t("form.escalateHint")}>
        <Textarea value={escalate} onChange={setEscalate} placeholder={t("form.escalatePlaceholder")} rows={3} />
      </Field>

      {error && (
        <p role="alert" className="text-sm text-[var(--danger)]">
          {error}
        </p>
      )}

      <div className="flex items-center justify-between gap-4 border-t border-[var(--border)] pt-5">
        <p className="text-xs text-[var(--text-dim)]">
          {writing ? t("form.writing") : ready ? t("form.ready") : t("form.notReady")}
        </p>
        <Button variant="primary" loading={writing} disabled={!ready} onClick={write}>
          <Sparkles className="h-3.5 w-3.5" /> {t("form.write")}
        </Button>
      </div>
    </div>
  );
}
