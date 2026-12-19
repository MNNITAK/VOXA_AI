"use client";

import { ArrowLeft, Pause, Play } from "lucide-react";
import Link from "next/link";
import { useParams } from "next/navigation";
import { useFormatter, useTranslations } from "next-intl";
import { useState } from "react";

import { PageHeader } from "@/components/layout/Shell";
import {
  Button,
  Card,
  CardHeader,
  EmptyState,
  ErrorState,
  Field,
  Input,
  Modal,
  Select,
  Skeleton,
  Textarea,
  useToast,
} from "@/components/ui";
import { STAGES, leads, type LeadDetail, type Stage, type TimelineItem } from "@/features/b3.api";
import { Score, Why, useNextAction } from "@/features/b3.parts";
import { useAsync } from "@/lib/hooks";

export default function LeadPage() {
  const { id } = useParams<{ id: string }>();
  const t = useTranslations("b3");
  const { data, loading, error, reload } = useAsync(() => leads.get(id), [id]);
  const timeline = useAsync(() => leads.timeline(id), [id]);

  if (loading && !data) return <Skeleton className="h-96" />;
  if (!data) {
    return (
      <Card>
        <ErrorState message={error ?? ""} onRetry={reload} />
      </Card>
    );
  }
  const refresh = () => {
    reload();
    timeline.reload();
  };

  return (
    <>
      <Link
        href="/leads"
        className="mb-3 inline-flex items-center gap-1 text-xs text-[var(--text-muted)] hover:text-[var(--text)]"
      >
        <ArrowLeft className="h-3.5 w-3.5" /> {t("back")}
      </Link>
      <PageHeader
        title={data.name || data.phone}
        description={data.name ? data.phone : undefined}
        actions={
          <Link href={`/contacts/${data.contact_id}`} className="text-xs text-[var(--accent)] hover:underline">
            {t("openContact")}
          </Link>
        }
      />
      <div className="grid gap-4 lg:grid-cols-[2fr_1fr]">
        <div className="min-w-0 space-y-4">
          <Reason lead={data} />
          <Card>
            <CardHeader title={t("timeline.title")} />
            {timeline.data ? (
              <Timeline items={timeline.data} />
            ) : timeline.error ? (
              <ErrorState message={timeline.error} onRetry={timeline.reload} />
            ) : (
              <Skeleton className="h-40" />
            )}
          </Card>
        </div>
        <Manage lead={data} onChanged={refresh} />
      </div>
    </>
  );
}

function Reason({ lead }: { lead: LeadDetail }) {
  const t = useTranslations("b3");
  const next = useNextAction()(lead);
  return (
    <Card>
      <CardHeader title={t("columns.score")} action={<Score lead={lead} />} />
      <p className="mb-1.5 text-xs font-medium text-[var(--text-muted)]">{t("columns.why")}</p>
      <Why lead={lead} />
      {next && (
        <>
          <p className="mb-1 mt-4 text-xs font-medium text-[var(--text-muted)]">{t("columns.next")}</p>
          <p className="text-sm">{next}</p>
        </>
      )}
    </Card>
  );
}

function Manage({ lead, onChanged }: { lead: LeadDetail; onChanged: () => void }) {
  const t = useTranslations("b3");
  const toast = useToast();
  const [notes, setNotes] = useState(lead.notes);
  const [tags, setTags] = useState(lead.tags.join(", "));
  const [busy, setBusy] = useState(false);
  const [losing, setLosing] = useState(false);
  const [reason, setReason] = useState("");

  const run = async (change: () => Promise<unknown>) => {
    setBusy(true);
    try {
      await change();
      toast(t("saved"), "ok");
      onChanged();
      return true;
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "danger");
      return false;
    } finally {
      setBusy(false);
    }
  };

  const closed = lead.stage === "won" || lead.stage === "lost";
  const active = lead.followup_state === "active";

  return (
    <Card className="h-fit space-y-4">
      <Field label={t("stage")}>
        <Select
          value={lead.stage}
          disabled={busy}
          onChange={(stage) =>
            stage === "lost" ? setLosing(true) : void run(() => leads.update(lead.id, { stage: stage as Stage }))
          }
          options={STAGES.map((value) => ({ value, label: t(`stages.${value}`) }))}
        />
      </Field>
      {lead.lost_reason && (
        <p className="text-xs text-[var(--text-muted)]">{t("lost.because", { reason: lead.lost_reason })}</p>
      )}

      <div className="space-y-1.5">
        <p className="text-xs font-medium text-[var(--text-muted)]">{t("followup.title")}</p>
        <div className="flex items-center justify-between gap-2">
          <span className="text-sm">{t(`followup.${lead.followup_state}`)}</span>
          {!closed && (
            <Button
              size="sm"
              disabled={busy}
              onClick={() => run(() => leads.update(lead.id, { followup_state: active ? "paused" : "active" }))}
            >
              {active ? <Pause className="h-3.5 w-3.5" /> : <Play className="h-3.5 w-3.5" />}
              {active ? t("followup.pause") : t("followup.resume")}
            </Button>
          )}
        </div>
      </div>

      <Field label={t("tags")} hint={t("tagsHint")}>
        <Input value={tags} onChange={setTags} />
      </Field>
      <Field label={t("notes")}>
        <Textarea value={notes} onChange={setNotes} rows={5} />
      </Field>
      <Button
        variant="primary"
        loading={busy}
        onClick={() => run(() => leads.update(lead.id, { notes, tags: tags.split(",") }))}
      >
        {t("save")}
      </Button>

      <Modal
        open={losing}
        onClose={() => setLosing(false)}
        title={t("lost.title")}
        footer={
          <>
            <Button onClick={() => setLosing(false)}>{t("cancel")}</Button>
            <Button
              variant="danger"
              loading={busy}
              onClick={async () => {
                if (await run(() => leads.markLost(lead.id, reason))) setLosing(false);
              }}
            >
              {t("lost.confirm")}
            </Button>
          </>
        }
      >
        <Field label={t("lost.reason")} hint={t("lost.hint")}>
          <Input value={reason} onChange={(value) => setReason(value.slice(0, 255))} />
        </Field>
      </Modal>
    </Card>
  );
}

function Timeline({ items }: { items: TimelineItem[] }) {
  const t = useTranslations("b3");
  const format = useFormatter();
  if (!items.length) return <EmptyState title={t("timeline.empty")} />;

  const title = (item: TimelineItem) => {
    switch (item.kind) {
      case "score":
        return t("timeline.score", { score: item.title });
      case "stage":
        return t("timeline.stage", { stage: t(`stages.${item.title as Stage}`) });
      case "note":
        return t("timeline.note");
      case "brief":
        return t("timeline.brief");
      default: {
        const key = `results.${item.title}` as "results.partial";
        return t("timeline.call", { result: t.has(key) ? t(key) : item.title.replaceAll("_", " ") });
      }
    }
  };

  return (
    <ol className="space-y-3">
      {items.map((item, index) => (
        <li key={index} className="border-l-2 border-[var(--border-strong)] pl-3">
          <div className="flex flex-wrap items-baseline justify-between gap-2">
            {item.kind === "call" && item.ref_id ? (
              <Link href={`/calls/${item.ref_id}`} className="text-sm font-medium hover:text-[var(--accent)]">
                {title(item)}
              </Link>
            ) : (
              <span className="text-sm font-medium">{title(item)}</span>
            )}
            <time dateTime={item.at} className="text-xs text-[var(--text-dim)]">
              {format.dateTime(new Date(item.at), { dateStyle: "medium", timeStyle: "short" })}
            </time>
          </div>
          {item.detail && <p className="mt-0.5 text-xs leading-relaxed text-[var(--text-muted)]">{item.detail}</p>}
        </li>
      ))}
    </ol>
  );
}
