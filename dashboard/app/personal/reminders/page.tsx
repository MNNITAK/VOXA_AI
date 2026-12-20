"use client";

import { AlarmClock, BellRing, Plus, X } from "lucide-react";
import { useLocale, useTranslations } from "next-intl";
import { useState } from "react";

import { PageHeader } from "@/components/layout/Shell";
import {
  Badge,
  Button,
  ButtonLink,
  Card,
  EmptyState,
  ErrorState,
  Field,
  Input,
  Modal,
  Select,
  Skeleton,
  Tabs,
  useToast,
  type Tone,
} from "@/components/ui";
import { personal, toIso, when } from "@/features/p1.api";
import { REPEATS, reminders, repeatOf, type Reminder, type Repeat } from "@/features/p3.api";
import { useAsync } from "@/lib/hooks";

const TONE: Record<Reminder["status"], Tone> = {
  scheduled: "neutral",
  dialing: "info",
  in_progress: "info",
  done: "ok",
  failed: "danger",
  cancelled: "neutral",
};

interface Draft {
  kind: Reminder["kind"];
  text: string;
  at: string;
  repeat: Repeat | "";
  phone: string;
}

const EMPTY: Draft = { kind: "reminder", text: "", at: "", repeat: "", phone: "" };

export default function RemindersPage() {
  const t = useTranslations("p3");
  const locale = useLocale();
  const toast = useToast();
  const [tab, setTab] = useState<"upcoming" | "past">("upcoming");
  const { data, loading, error, reload } = useAsync(() => reminders.list(tab === "past"), [tab]);
  const { data: phones } = useAsync(() => personal.phones.list(), []);
  const [draft, setDraft] = useState<Draft | null>(null);
  const [busy, setBusy] = useState(false);

  /** The ones that may be rung. */
  const verified = phones?.filter((p) => p.status === "verified" || p.status === "contested");
  const noPhone = verified?.length === 0;

  const attempt = async (work: () => Promise<unknown>, done: string) => {
    setBusy(true);
    try {
      await work();
      toast(done, "ok");
      setDraft(null);
      reload();
    } catch (err) {
      toast(err instanceof Error ? err.message : t("failed"), "danger");
    } finally {
      setBusy(false);
    }
  };

  const save = () => {
    const runAt = draft && toIso(draft.at);
    if (!draft || !runAt) return;
    void attempt(
      () =>
        reminders.add({
          kind: draft.kind,
          text: draft.text.trim(),
          run_at: runAt,
          recurrence: draft.repeat ? REPEATS[draft.repeat] : null,
          phone_id: draft.phone || null,
        }),
      t("added"),
    );
  };

  const cancel = (reminder: Reminder) => {
    if (confirm(t(reminder.recurrence ? "confirmCancelAll" : "confirmCancel"))) {
      void attempt(() => reminders.cancel(reminder.id), t("cancelled"));
    }
  };

  const add = (
    <Button variant="primary" disabled={noPhone} onClick={() => setDraft(EMPTY)}>
      <Plus className="h-3.5 w-3.5" /> {t("add")}
    </Button>
  );

  return (
    <>
      <PageHeader title={t("title")} description={t("description")} actions={add} />

      {noPhone && (
        <Card className="mb-4">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <p className="text-sm">{t("needPhone")}</p>
            <ButtonLink href="/personal/settings" size="sm">
              {t("verifyPhone")}
            </ButtonLink>
          </div>
        </Card>
      )}

      <div className="mb-4">
        <Tabs
          active={tab}
          onChange={(id) => setTab(id as "upcoming" | "past")}
          tabs={[
            { id: "upcoming", label: t("upcoming") },
            { id: "past", label: t("past") },
          ]}
        />
      </div>

      {loading ? (
        <Skeleton className="h-40" />
      ) : error ? (
        <Card>
          <ErrorState message={error} onRetry={reload} />
        </Card>
      ) : !data?.length ? (
        <Card>
          <EmptyState
            icon={<AlarmClock className="h-8 w-8" />}
            title={t(tab === "past" ? "nonePast" : "empty")}
            description={t("emptyHint")}
          />
        </Card>
      ) : (
        <Card padded={false}>
          <ul className="divide-y divide-[var(--border)]">
            {data.map((reminder) => {
              const Icon = reminder.kind === "wakeup" ? AlarmClock : BellRing;
              const repeat = reminder.recurrence ? (repeatOf(reminder.recurrence) ?? "other") : null;
              return (
                <li key={reminder.id} className="flex flex-wrap items-center gap-3 px-4 py-3">
                  <Icon className="h-4 w-4 shrink-0 text-[var(--text-dim)]" />
                  <div className="min-w-0 flex-1">
                    <p className="break-words text-sm">{reminder.text || t(`kind.${reminder.kind}`)}</p>
                    <p className="text-xs text-[var(--text-muted)]">
                      {reminder.run_at && when(reminder.run_at, locale)} · {reminder.phone_label}
                    </p>
                  </div>
                  {repeat && <Badge tone="info">{t(`repeat.${repeat}`)}</Badge>}
                  {reminder.status !== "scheduled" && (
                    <Badge tone={TONE[reminder.status]}>{t(`status.${reminder.status}`)}</Badge>
                  )}
                  {tab === "upcoming" && (
                    <Button
                      size="sm"
                      variant="ghost"
                      disabled={busy}
                      title={t("cancelIt")}
                      onClick={() => cancel(reminder)}
                    >
                      <X className="h-3 w-3" />
                    </Button>
                  )}
                </li>
              );
            })}
          </ul>
        </Card>
      )}

      <Modal
        open={draft !== null}
        onClose={() => setDraft(null)}
        title={t("add")}
        footer={
          <>
            <Button onClick={() => setDraft(null)}>{t("close")}</Button>
            <Button
              variant="primary"
              loading={busy}
              disabled={!draft?.at || (draft.kind === "reminder" && !draft.text.trim())}
              onClick={save}
            >
              {t("save")}
            </Button>
          </>
        }
      >
        {draft && (
          <div className="space-y-4">
            <Field label={t("what")}>
              <Select
                value={draft.kind}
                onChange={(kind) => setDraft({ ...draft, kind: kind as Reminder["kind"] })}
                options={[
                  { value: "reminder", label: t("kind.reminder") },
                  { value: "wakeup", label: t("kind.wakeup") },
                ]}
              />
            </Field>
            <Field label={t(draft.kind === "wakeup" ? "textWakeup" : "text")} required={draft.kind === "reminder"}>
              <Input
                value={draft.text}
                onChange={(text) => setDraft({ ...draft, text })}
                placeholder={t(draft.kind === "wakeup" ? "exampleWakeup" : "example")}
              />
            </Field>
            <Field label={t("when")} hint={t("whenHint")} required>
              <Input type="datetime-local" value={draft.at} onChange={(at) => setDraft({ ...draft, at })} />
            </Field>
            <Field label={t("repeats")}>
              <Select
                value={draft.repeat}
                onChange={(repeat) => setDraft({ ...draft, repeat: repeat as Repeat | "" })}
                placeholder={t("repeat.never")}
                options={(Object.keys(REPEATS) as Repeat[]).map((key) => ({
                  value: key,
                  label: t(`repeat.${key}`),
                }))}
              />
            </Field>
            {(verified?.length ?? 0) > 1 && (
              <Field label={t("phone")}>
                <Select
                  value={draft.phone}
                  onChange={(phone) => setDraft({ ...draft, phone })}
                  placeholder={t("mainPhone")}
                  options={(verified ?? []).map((p) => ({
                    value: p.id,
                    label: p.label ? `${p.label} (${p.e164})` : p.e164,
                  }))}
                />
              </Field>
            )}
          </div>
        )}
      </Modal>
    </>
  );
}
