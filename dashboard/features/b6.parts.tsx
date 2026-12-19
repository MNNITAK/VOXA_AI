"use client";

/** What the scheduled calls pages share: the form for one person, states and reasons. */

import { Info } from "lucide-react";
import { useFormatter, useTranslations } from "next-intl";
import { useId, useState } from "react";

import { Badge, Field, Input, Select, Textarea, Toggle, type Tone } from "@/components/ui";
import { api } from "@/lib/api";
import { useAsync } from "@/lib/hooks";

import { PRESETS, type Entry, type EntryOut, type PresetId, type Status } from "./b6.api";

export const STATUS_TONE: Record<Status, Tone> = {
  draft: "neutral", scheduled: "info", dialing: "accent", in_progress: "accent", paused: "neutral",
  done: "ok", failed: "danger", cancelled: "neutral", missed: "danger",
};

const LANGUAGES: Array<[string, string]> = [
  ["hi-IN", "हिन्दी"], ["en-IN", "English"], ["bn-IN", "বাংলা"], ["gu-IN", "ગુજરાતી"], ["kn-IN", "ಕನ್ನಡ"],
  ["ml-IN", "മലയാളം"], ["mr-IN", "मराठी"], ["pa-IN", "ਪੰਜਾਬੀ"], ["ta-IN", "தமிழ்"], ["te-IN", "తెలుగు"],
];
/** Where the price limit can be checked while the agent speaks. */
const PRICE_LANGUAGES = ["hi-IN", "en-IN"];

/** Times are typed and shown in Indian time, wherever the browser is. */
const INDIA_MS = 5.5 * 3600 * 1000;
export const toInput = (iso: string | null) =>
  iso ? new Date(Date.parse(iso) + INDIA_MS).toISOString().slice(0, 16) : "";
export const fromInput = (value: string) => (value ? `${value}:00+05:30` : null);

const toLines = (text: string) => text.split("\n").map((line) => line.trim()).filter(Boolean);
const toFacts = (text: string) =>
  Object.fromEntries(
    toLines(text).map((line) => {
      const at = line.indexOf(":");
      return at > 0 ? [line.slice(0, at).trim(), line.slice(at + 1).trim()] : [line, ""];
    }),
  );

/** One item per line. Keeps what is typed, as an unfinished line is not an item yet. */
function Lines({ value, onChange, rows = 2, placeholder }: {
  value: string; onChange: (text: string) => void; rows?: number; placeholder?: string;
}) {
  const [text, setText] = useState(value);
  return (
    <Textarea
      rows={rows}
      value={text}
      placeholder={placeholder}
      onChange={(next) => {
        setText(next);
        onChange(next);
      }}
    />
  );
}

export function EntryForm({ value, onChange }: { value: Entry; onChange: (entry: Entry) => void }) {
  const t = useTranslations("b6");
  const timeId = useId();
  const set = (changes: Partial<Entry>) => onChange({ ...value, ...changes });
  const bargain = value.preset === "bargain";
  const price = value.price ?? { side: "buyer" as const, target: "", limit: "" };

  const choosePreset = (preset: PresetId) =>
    set(
      preset === "bargain"
        ? {
            preset,
            price,
            language: PRICE_LANGUAGES.includes(value.language ?? "") ? value.language : "hi-IN",
          }
        : { preset, price: null, may_agree: false },
    );

  return (
    <div className="space-y-3">
      <div className="grid gap-3 sm:grid-cols-2">
        <Field label={t("form.phone")} required>
          <Input type="tel" value={value.phone} placeholder="98765 43210" onChange={(phone) => set({ phone })} />
        </Field>
        <Field label={t("form.name")}>
          <Input value={value.name ?? ""} onChange={(name) => set({ name: name || null })} />
        </Field>
        <Field label={t("form.preset")} hint={t(`presetHints.${value.preset}`)}>
          <Select
            value={value.preset}
            onChange={(preset) => choosePreset(preset as PresetId)}
            options={PRESETS.map((id) => ({ value: id, label: t(`presets.${id}`) }))}
          />
        </Field>
        <Field label={t("form.language")} hint={bargain ? t("form.priceLanguages") : undefined}>
          <Select
            value={value.language ?? ""}
            onChange={(language) => set({ language: language || null })}
            placeholder={bargain ? undefined : t("form.agentLanguage")}
            options={LANGUAGES.filter(([code]) => !bargain || PRICE_LANGUAGES.includes(code)).map(
              ([code, label]) => ({ value: code, label }),
            )}
          />
        </Field>
      </div>

      {bargain && (
        <div className="space-y-3 rounded-lg border p-3">
          <div className="grid gap-3 sm:grid-cols-3">
            <Field label={t("form.side")}>
              <Select
                value={price.side}
                onChange={(side) => set({ price: { ...price, side: side as "buyer" | "seller" } })}
                options={(["buyer", "seller"] as const).map((side) => ({ value: side, label: t(`sides.${side}`) }))}
              />
            </Field>
            <Field label={t("form.target")} required>
              <Input type="number" value={price.target} onChange={(target) => set({ price: { ...price, target } })} />
            </Field>
            <Field label={t(`form.limit.${price.side}`)} required>
              <Input type="number" value={price.limit} onChange={(limit) => set({ price: { ...price, limit } })} />
            </Field>
          </div>
          <p className="text-xs leading-relaxed text-[var(--text-dim)]">{t("form.limitHint")}</p>
          <Toggle
            checked={value.may_agree}
            onChange={(may_agree) => set({ may_agree })}
            label={t("form.mayAgree")}
            hint={t("form.mayAgreeHint")}
          />
        </div>
      )}

      <Field label={t("form.objective")} required={value.preset === "custom"}
        hint={value.preset === "custom" ? undefined : t("form.objectiveHint")}>
        <Textarea rows={2} value={value.objective ?? ""} onChange={(text) => set({ objective: text || null })} />
      </Field>
      <Field label={t("form.details")} hint={t("form.detailsHint")}>
        <Textarea rows={2} value={value.details ?? ""} onChange={(text) => set({ details: text || null })} />
      </Field>
      <div className="grid gap-3 sm:grid-cols-2">
        <div className="space-y-1.5">
          <label htmlFor={timeId} className="block text-xs font-medium text-[var(--text-muted)]">
            {t("form.when")}
          </label>
          <input
            id={timeId}
            type="datetime-local"
            value={toInput(value.run_at)}
            onChange={(e) => set({ run_at: fromInput(e.target.value) })}
            className="w-full rounded-lg border bg-[var(--surface-2)] px-3 py-2 text-sm focus:border-[var(--accent)] focus:outline-none"
          />
          <p className="text-xs text-[var(--text-dim)]">{t("form.whenHint")}</p>
        </div>
        <Field label={t("form.minutes")}>
          <Select
            value={String(value.max_duration_s)}
            onChange={(seconds) => set({ max_duration_s: Number(seconds) })}
            options={[...new Set([60, 120, 180, 300, value.max_duration_s])]
              .sort((a, b) => a - b)
              .map((s) => ({ value: String(s), label: t("form.minutesValue", { count: Math.round(s / 6) / 10 }) }))}
          />
        </Field>
      </div>

      <details className="rounded-lg border px-3 py-2">
        <summary className="cursor-pointer text-xs font-medium text-[var(--text-muted)]">{t("form.more")}</summary>
        <div className="mt-3 space-y-3">
          <Field label={t("form.questions")} hint={t("form.questionsHint")}>
            <Lines value={value.questions.join("\n")} onChange={(text) => set({ questions: toLines(text) })} />
          </Field>
          <Field label={t("form.facts")} hint={t("form.factsHint")}>
            <Lines
              value={Object.entries(value.facts).map(([k, v]) => `${k}: ${v}`).join("\n")}
              onChange={(text) => set({ facts: toFacts(text) })}
            />
          </Field>
          <Field label={t("form.mayPromise")} hint={t("form.mayPromiseHint")}>
            <Lines value={value.may_promise.join("\n")} onChange={(text) => set({ may_promise: toLines(text) })} />
          </Field>
          <Field label={t("form.neverSay")} hint={t("form.neverSayHint")}>
            <Lines value={value.never_say.join("\n")} onChange={(text) => set({ never_say: toLines(text) })} />
          </Field>
        </div>
      </details>
    </div>
  );
}

/** Why somebody was not called, in the reader's words. */
export function WhyNot({ entry }: { entry: EntryOut }) {
  const t = useTranslations("b6");
  const format = useFormatter();
  const { why } = entry;
  if (!why) return null;
  // A code without words here still gets a sentence, and shows itself.
  const known = why.codes.filter((code) => t.has(`reasons.${code}` as "reasons.BUSY"));
  return (
    <div className="space-y-0.5 text-xs leading-relaxed">
      <p className={why.kind === "refused" || why.kind === "failed" ? "text-[var(--danger)]" : "text-[var(--warn)]"}>
        {t(`why.${why.kind}`)}
      </p>
      {known.map((code) => (
        <p key={code} className="text-[var(--text-muted)]">{t(`reasons.${code}` as "reasons.BUSY")}</p>
      ))}
      {!known.length && <p className="text-[var(--text-muted)]">{t("reasons.other", { code: why.codes.join(", ") })}</p>}
      {why.retry_at && (
        <p className="text-[var(--text-dim)]">
          {t("why.retryAt", { time: format.dateTime(new Date(why.retry_at), { dateStyle: "medium", timeStyle: "short" }) })}
        </p>
      )}
    </div>
  );
}

export function StatusBadge({ status }: { status: Status }) {
  const t = useTranslations("b6");
  return <Badge tone={STATUS_TONE[status]}>{t(`statuses.${status}`)}</Badge>;
}

/** What the test phase allows, before anybody wonders why a phone did not ring. */
export function TestPhaseNotice() {
  const t = useTranslations("b6");
  const { data } = useAsync(() => api.usage.get(), []);
  if (!data) return null;
  const state = data.dialing_paused ? "paused" : data.trust_level;
  return (
    <p className="mb-4 flex items-start gap-2 rounded-lg border border-[rgba(251,191,36,0.26)] bg-[var(--warn-soft)] px-3 py-2 text-xs leading-relaxed text-[var(--text-muted)]">
      <Info aria-hidden className="mt-0.5 h-3.5 w-3.5 shrink-0 text-[var(--warn)]" />
      <span>
        {t(`phase.${state}`)} {t("phase.always")}
      </span>
    </p>
  );
}
