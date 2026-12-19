"use client";

/** What the leads pages share: a score, its reason and the scoring settings. */

import { useTranslations } from "next-intl";
import { useState } from "react";

import { Badge, Button, ErrorState, Field, Input, Modal, Skeleton, useToast, type Tone } from "@/components/ui";
import { useAsync } from "@/lib/hooks";

import { SIGNALS, leads, type Lead, type LeadPolicy, type Stage, type Temperature, type Weights } from "./b3.api";

export const STAGE_TONE: Record<Stage, Tone> = {
  new: "neutral", contacted: "info", qualified: "accent", booked: "ok", won: "ok", lost: "warn",
};
const TEMPERATURE_TONE: Record<Temperature, Tone> = { hot: "danger", warm: "warn", cold: "info" };

export function Score({ lead }: { lead: Lead }) {
  const t = useTranslations("b3");
  if (lead.score === null || !lead.temperature) {
    return <span className="text-xs text-[var(--text-dim)]">{t("notScored")}</span>;
  }
  return (
    <span className="inline-flex items-center gap-2">
      <span className="min-w-[2ch] text-right font-semibold tabular-nums">{lead.score}</span>
      <Badge tone={TEMPERATURE_TONE[lead.temperature]}>{t(`temperatures.${lead.temperature}`)}</Badge>
    </span>
  );
}

/** The reason for a score, in the reader's language. `limit`: only what counted most. */
export function Why({ lead, limit }: { lead: Lead; limit?: number }) {
  const t = useTranslations("b3");
  const { points = {}, overrides = [], objections = [], no_answer_streak: missed = 0 } = lead.breakdown;
  const counted = (Object.entries(points) as Array<[keyof typeof points, number]>)
    .filter(([, value]) => value !== 0)
    .sort((a, b) => Math.abs(b[1]) - Math.abs(a[1]));
  if (!counted.length && !overrides.length && !missed) {
    return <span className="text-xs text-[var(--text-dim)]">{lead.score === null ? "—" : t("littleKnown")}</span>;
  }
  return (
    <div className="space-y-1.5">
      <div className="flex flex-wrap gap-1">
        {overrides.map((name) => (
          <Badge key={name} tone={name === "booked" ? "ok" : "danger"}>
            {t(`overrides.${name}`, { count: missed })}
          </Badge>
        ))}
        {missed > 0 && !overrides.includes("no_answer") && (
          <Badge tone="warn">{t("missed", { count: missed })}</Badge>
        )}
        {counted.slice(0, limit).map(([name, value]) => (
          <Badge key={name} tone={value < 0 ? "warn" : "neutral"}>
            {t(`signals.${name}`)} {value > 0 ? `+${value}` : value}
          </Badge>
        ))}
      </div>
      {limit === undefined && objections.length > 0 && (
        <p className="text-xs text-[var(--text-muted)]">{t("doubts", { list: objections.join(", ") })}</p>
      )}
    </div>
  );
}

/** The general next step in the reader's language, or what was agreed in the call. */
export function useNextAction(): (lead: Lead) => string {
  const t = useTranslations("b3");
  return (lead) => {
    const step = lead.breakdown.next;
    return step
      ? t(`next.${step}`, { objection: lead.breakdown.objections?.[0] ?? "" })
      : (lead.next_action ?? "");
  };
}

const WEIGHTS = [...SIGNALS, "objection", "objections_max"] as const;

export function ScoringSettings({ onClose }: { onClose: () => void }) {
  const t = useTranslations("b3");
  const policy = useAsync(() => leads.policy(), []);
  return (
    <Modal open onClose={onClose} title={t("settings.title")}>
      {policy.data ? (
        <ScoringForm policy={policy.data} onClose={onClose} />
      ) : policy.error ? (
        <ErrorState message={policy.error} onRetry={policy.reload} />
      ) : (
        <Skeleton className="h-64" />
      )}
    </Modal>
  );
}

function ScoringForm({ policy, onClose }: { policy: LeadPolicy; onClose: () => void }) {
  const t = useTranslations("b3");
  const toast = useToast();
  const { weights, hot_from, warm_from } = policy.scoring;
  const [draft, setDraft] = useState<Record<string, string>>(() =>
    Object.fromEntries(Object.entries({ ...weights, hot_from, warm_from }).map(([k, v]) => [k, String(v)])),
  );
  const [saving, setSaving] = useState(false);

  const field = (name: string, label: string) => (
    <Field key={name} label={label}>
      <Input type="number" value={draft[name]} onChange={(value) => setDraft({ ...draft, [name]: value })} />
    </Field>
  );

  const save = async () => {
    setSaving(true);
    try {
      await leads.setPolicy({
        ...policy,
        scoring: {
          weights: Object.fromEntries(WEIGHTS.map((name) => [name, Number(draft[name])])) as Weights,
          hot_from: Number(draft.hot_from),
          warm_from: Number(draft.warm_from),
        },
      });
      toast(t("settings.saved"), "ok");
      onClose();
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "danger");
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="space-y-4">
      <p className="text-xs leading-relaxed text-[var(--text-muted)]">{t("settings.hint")}</p>
      <div className="grid grid-cols-2 gap-3">
        {SIGNALS.map((name) => field(name, t(`signals.${name}`)))}
        {field("objection", t("settings.objection"))}
        {field("objections_max", t("settings.objectionsMax"))}
        {field("hot_from", t("settings.hotFrom"))}
        {field("warm_from", t("settings.warmFrom"))}
      </div>
      <div className="flex justify-end gap-2">
        <Button onClick={onClose}>{t("cancel")}</Button>
        <Button variant="primary" onClick={save} loading={saving}>{t("save")}</Button>
      </div>
    </div>
  );
}
