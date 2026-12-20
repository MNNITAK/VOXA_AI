"use client";

/** Calling a lead again: by the owner, or by itself (B4). */

import { CalendarClock, Pause, PhoneCall, Play, SlidersHorizontal } from "lucide-react";
import { useFormatter, useTranslations } from "next-intl";
import { useState } from "react";

import {
  Button, Card, CardHeader, ErrorState, Field, Input, Modal, Skeleton, Textarea, Toggle, useToast,
} from "@/components/ui";
import { useAsync } from "@/lib/hooks";

import { leads, type LeadDetail, type LeadPolicy } from "./b3.api";
import { leadCalls, type PlannedCall } from "./b4.api";

/** The reason of the gate or of the call, in words; its code if there are none. */
function useReason(): (code: string) => string {
  const t = useTranslations("b4");
  return (code) => {
    const key = `reasons.${code}` as "reasons.NOT_APPROVED";
    return t.has(key) ? t(key) : t("reasons.other", { code });
  };
}

export function FollowUp({ lead, onChanged }: { lead: LeadDetail; onChanged: () => void }) {
  const t = useTranslations("b4");
  const format = useFormatter();
  const because = useReason();
  const toast = useToast();
  const [busy, setBusy] = useState(false);
  const [planning, setPlanning] = useState<"now" | "later" | null>(null);
  const [settings, setSettings] = useState(false);

  const done = ["booked", "won", "lost"].includes(lead.stage);
  const active = lead.followup_state === "active";
  const last = lead.followup;

  const toggle = async () => {
    setBusy(true);
    try {
      await leads.update(lead.id, { followup_state: active ? "paused" : "active" });
      onChanged();
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "danger");
    } finally {
      setBusy(false);
    }
  };

  const state = () => {
    if (lead.do_not_call) return t("state.doNotCall");
    if (!lead.followup_enabled) return t("state.off");
    if (active && lead.next_followup_at) {
      const at = format.dateTime(new Date(lead.next_followup_at), { dateStyle: "medium", timeStyle: "short" });
      return t("state.next", { at });
    }
    return t(`state.${lead.followup_state}`);
  };

  return (
    <Card className="space-y-4">
      <CardHeader title={t("title")} />
      <div className="flex flex-wrap gap-2">
        <Button variant="primary" size="sm" disabled={lead.do_not_call} onClick={() => setPlanning("now")}>
          <PhoneCall className="h-3.5 w-3.5" /> {t("callNow")}
        </Button>
        <Button size="sm" disabled={lead.do_not_call} onClick={() => setPlanning("later")}>
          <CalendarClock className="h-3.5 w-3.5" /> {t("schedule")}
        </Button>
      </div>

      <div className="space-y-2">
        <p className="text-xs font-medium text-[var(--text-muted)]">{t("automatic")}</p>
        <p className="text-sm">{state()}</p>
        {last?.reason && last.status !== "scheduled" && last.status !== "superseded" && (
          <p className="text-xs text-[var(--text-muted)]">{t("last", { reason: because(last.reason) })}</p>
        )}
        {lead.auto_recalls_total > 0 && (
          <p className="text-xs text-[var(--text-muted)]">{t("made", { count: lead.auto_recalls_total })}</p>
        )}
        <div className="flex flex-wrap gap-2">
          {lead.followup_enabled && !lead.do_not_call && !done && (
            <Button size="sm" loading={busy} onClick={toggle}>
              {active ? <Pause className="h-3.5 w-3.5" /> : <Play className="h-3.5 w-3.5" />}
              {active ? t("pause") : t("resume")}
            </Button>
          )}
          <Button size="sm" variant="ghost" onClick={() => setSettings(true)}>
            <SlidersHorizontal className="h-3.5 w-3.5" /> {t("settings.open")}
          </Button>
        </div>
      </div>

      {planning && (
        <PlanCall
          lead={lead}
          later={planning === "later"}
          onClose={() => setPlanning(null)}
          onPlanned={() => {
            setPlanning(null);
            onChanged();
          }}
        />
      )}
      {settings && <FollowUpSettings onClose={() => setSettings(false)} onSaved={onChanged} />}
    </Card>
  );
}

function PlanCall({ lead, later, onClose, onPlanned }: {
  lead: LeadDetail; later: boolean; onClose: () => void; onPlanned: () => void;
}) {
  const t = useTranslations("b4");
  const because = useReason();
  const toast = useToast();
  const [at, setAt] = useState("");
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);

  const tell = (call: PlannedCall) => {
    if (call.status === "failed") {
      toast(t("refused", { reason: because(call.failure_reason ?? "") }), "danger");
    } else {
      toast(later || call.status === "scheduled" ? t("planned") : t("calling"), "ok");
    }
  };

  const submit = async () => {
    setBusy(true);
    try {
      tell(later ? await leadCalls.schedule(lead.id, new Date(at), note) : await leadCalls.now(lead.id, note));
      onPlanned();
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "danger");
      setBusy(false);
    }
  };

  return (
    <Modal
      open
      onClose={onClose}
      title={later ? t("scheduleTitle") : t("callTitle", { name: lead.name || lead.phone })}
      footer={
        <>
          <Button onClick={onClose}>{t("cancel")}</Button>
          <Button variant="primary" loading={busy} disabled={later && !at} onClick={submit}>
            {later ? t("schedule") : t("callNow")}
          </Button>
        </>
      }
    >
      <div className="space-y-4">
        {later && (
          <Field label={t("at")} hint={t("atHint")} required>
            <Input type="datetime-local" value={at} onChange={setAt} />
          </Field>
        )}
        <Field label={t("note")} hint={t("noteHint")}>
          <Textarea value={note} onChange={(value) => setNote(value.slice(0, 2_000))} rows={3} />
        </Field>
      </div>
    </Modal>
  );
}

function FollowUpSettings({ onClose, onSaved }: { onClose: () => void; onSaved: () => void }) {
  const t = useTranslations("b4");
  const policy = useAsync(() => leads.policy(), []);
  return (
    <Modal open onClose={onClose} title={t("settings.title")}>
      {policy.data ? (
        <SettingsForm policy={policy.data} onClose={onClose} onSaved={onSaved} />
      ) : policy.error ? (
        <ErrorState message={policy.error} onRetry={policy.reload} />
      ) : (
        <Skeleton className="h-64" />
      )}
    </Modal>
  );
}

function SettingsForm({ policy, onClose, onSaved }: {
  policy: LeadPolicy; onClose: () => void; onSaved: () => void;
}) {
  const t = useTranslations("b4");
  const toast = useToast();
  const { followup } = policy;
  const [enabled, setEnabled] = useState(followup.enabled);
  const [hours, setHours] = useState(String(followup.hot_recall_after_h));
  const [hotMax, setHotMax] = useState(String(followup.hot_recall_max));
  const [days, setDays] = useState(followup.warm_gap_days.slice(0, followup.warm_max).join(", "));
  const [saving, setSaving] = useState(false);

  const save = async () => {
    const gaps = days.split(",").map((day) => day.trim()).filter(Boolean).map(Number);
    setSaving(true);
    try {
      await leads.setPolicy({
        ...policy,
        followup: {
          ...followup,
          enabled,
          hot_recall_after_h: Number(hours),
          hot_recall_max: Number(hotMax),
          warm_gap_days: gaps,
          warm_max: gaps.length,
        },
      });
      toast(t("settings.saved"), "ok");
      onSaved();
      onClose();
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "danger");
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="space-y-4">
      <Toggle checked={enabled} onChange={setEnabled} label={t("settings.enabled")} hint={t("settings.enabledHint")} />
      <div className="grid grid-cols-2 gap-3">
        <Field label={t("settings.hours")} hint={t("settings.hoursHint")}>
          <Input type="number" value={hours} onChange={setHours} />
        </Field>
        <Field label={t("settings.hotMax")} hint={t("settings.hotMaxHint")}>
          <Input type="number" value={hotMax} onChange={setHotMax} />
        </Field>
      </div>
      <Field label={t("settings.days")} hint={t("settings.daysHint")}>
        <Input value={days} onChange={setDays} />
      </Field>
      <p className="text-xs leading-relaxed text-[var(--text-muted)]">
        {t("settings.limits", { total: followup.total_max })}
      </p>
      <div className="flex justify-end gap-2">
        <Button onClick={onClose}>{t("cancel")}</Button>
        <Button variant="primary" onClick={save} loading={saving}>{t("settings.save")}</Button>
      </div>
    </div>
  );
}
